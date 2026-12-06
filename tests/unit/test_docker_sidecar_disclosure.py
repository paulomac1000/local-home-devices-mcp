"""C3 minimal-disclosure regressions for the Docker sidecar log projection.

The sidecar returns typed allowlisted event labels, never the raw log line
that contained a recognized marker. These tests pin that property against
malformed frames, oversized records, control characters, and synthetic
secret-like payloads.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from docker_sidecar.contract import MonotonicDeadline, parse_request
from docker_sidecar.engine import decode_log_frames
from docker_sidecar.service import DockerOperations


def _logs_request() -> object:
    return parse_request(
        {
            "operation": "logs",
            "target": "hikvision-doorbell",
            "deadline": time.monotonic() + 10,
            "since": "30s",
            "tail": 200,
        }
    )


class _StaticDocker:
    def __init__(self, events: list[dict[str, str]]) -> None:
        self._events = events

    def inspect(self, container: str, *, deadline: float) -> dict[str, str]:
        raise AssertionError("logs operation must not inspect status")

    def logs(
        self,
        container: str,
        duration_seconds: int,
        tail: int,
        *,
        deadline: float,
    ) -> list[dict[str, str]]:
        return self._events


def _execute(events: list[dict[str, str]]) -> dict[str, object]:
    operations = DockerOperations(_StaticDocker(events))
    return operations.execute(_logs_request())  # type: ignore[arg-type]


def test_marker_lines_project_to_typed_labels_without_line_content() -> None:
    result = _execute(
        [
            {
                "stream": "stdout",
                "timestamp": "2026-12-04T10:00:00Z",
                "message": "Doorbell ringing caller=+486001002003",
            },
            {
                "stream": "stdout",
                "timestamp": "2026-12-04T10:00:01Z",
                "message": "Motion detected from Gate zone=entry sensitivity=high",
            },
            {
                "stream": "stderr",
                "timestamp": "2026-12-04T10:00:02Z",
                "message": "Door 2 unlocked relay=main",
            },
        ]
    )

    assert result == {
        "events": [
            {"event": "Doorbell ringing", "timestamp": "2026-12-04T10:00:00Z"},
            {
                "event": "Motion detected from Gate",
                "timestamp": "2026-12-04T10:00:01Z",
            },
            {"event": "Door unlocked", "timestamp": "2026-12-04T10:00:02Z"},
        ]
    }


def test_synthetic_secret_payloads_never_reach_the_response() -> None:
    secret_line = (
        "Doorbell ringing password=hunter2 token=ghp_syntheticbearer1234 "
        "Authorization: Bearer abcsecret api_key=AKIASYNTHETIC"
    )
    encoded = json.dumps(
        _execute(
            [
                {"stream": "stdout", "timestamp": "2026-12-04T10:00:00Z", "message": secret_line},
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:01Z",
                    "message": "unrelated line password=hunter2 token=ghp_syntheticbearer1234",
                },
            ]
        )
    )

    assert "hunter2" not in encoded
    assert "ghp_syntheticbearer1234" not in encoded
    assert "abcsecret" not in encoded
    assert "AKIASYNTHETIC" not in encoded
    assert "unrelated line" not in encoded
    assert "message" not in encoded


def test_control_characters_are_absent_from_projected_events() -> None:
    encoded = json.dumps(
        _execute(
            [
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:00Z",
                    "message": "Motion detected from Gate\x00 injected\r\nfake header",
                },
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:01Z",
                    "message": "\x1b[31mDoorbell ringing\x1b[0m",
                },
            ]
        )
    )

    assert "\x00" not in encoded
    assert "\r" not in encoded
    assert "\x1b" not in encoded
    assert "fake header" not in encoded


def test_oversized_record_is_reduced_to_its_typed_label() -> None:
    padded_marker = "Doorbell ringing " + "x" * 200_000
    result = _execute(
        [
            {"stream": "stdout", "timestamp": "2026-12-04T10:00:00Z", "message": padded_marker},
        ]
    )

    encoded = json.dumps(result, separators=(",", ":")).encode()
    assert len(encoded) < 512
    assert result == {
        "events": [{"event": "Doorbell ringing", "timestamp": "2026-12-04T10:00:00Z"}]
    }


@pytest.mark.parametrize(
    "frame",
    [
        b"\x01\x00\x00",  # truncated header
        b"\x03\x00\x00\x00\x00\x00\x00\x04body",  # unsupported stream id
        b"\x01\x00\x00\x00\x00\x00\xff\xffshort",  # declared length exceeds body
        b"\x01\x00\x00\x00\x00\x00\x00\x0bnot-a-time",  # invalid event timestamp
    ],
)
def test_malformed_docker_frames_fail_closed(frame: bytes) -> None:
    with pytest.raises(ValueError):
        decode_log_frames(frame, MonotonicDeadline(time.monotonic() + 10))


def test_malformed_frame_yields_no_partial_disclosure_over_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real HTTP round trip fails the whole request instead of leaking bytes."""

    import socketserver
    import threading
    from http.server import BaseHTTPRequestHandler

    from docker_sidecar.engine import DockerEngineClient, UnixHTTPConnection
    from docker_sidecar.server import make_handler
    from docker_sidecar.service import DockerOperations

    malformed_frame = b"\x01\x00\x00\x00" + (9999).to_bytes(4, "big") + b"Doorbell ringing"

    class _MalformedDocker(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(malformed_frame)))
            self.end_headers()
            self.wfile.write(malformed_frame)

        def log_message(self, _format: str, *_args: str | int) -> None:
            return

    socket_path = tmp_path / "docker.sock"
    docker_server = socketserver.UnixStreamServer(str(socket_path), _MalformedDocker)
    docker_server.timeout = 2.0
    docker_worker = threading.Thread(target=docker_server.handle_request, daemon=True)
    docker_worker.start()
    monkeypatch.setenv("DOCKER_ENGINE_SOCKET", str(socket_path))

    sidecar_socket = tmp_path / "sidecar.sock"
    sidecar = socketserver.UnixStreamServer(
        str(sidecar_socket),
        make_handler(DockerOperations(DockerEngineClient()), "test-token"),
    )
    sidecar.timeout = 2.0
    sidecar_worker = threading.Thread(target=sidecar.handle_request, daemon=True)
    sidecar_worker.start()

    payload = json.dumps(
        {
            "operation": "logs",
            "target": "hikvision-doorbell",
            "deadline": time.monotonic() + 10,
            "since": "30s",
            "tail": 200,
        }
    ).encode()
    connection = UnixHTTPConnection(str(sidecar_socket), deadline=time.monotonic() + 10)
    try:
        connection.request(
            "POST",
            "/v1/operation",
            body=payload,
            headers={
                "Authorization": "Bearer test-token",
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        body = response.read()
        status = response.status
    finally:
        connection.close()
        docker_server.server_close()
        sidecar.server_close()
        docker_worker.join(timeout=2)
        sidecar_worker.join(timeout=2)

    assert status == 400
    assert b"Doorbell ringing" not in body
