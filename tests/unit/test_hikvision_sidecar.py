from __future__ import annotations

import json
import os
import socketserver
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


def _read_context(scopes: set[str] | frozenset[str] = frozenset({"devices:read"})) -> Mock:
    context = Mock()
    context.principal.scopes = frozenset(scopes)
    context.deadline = time.monotonic() + 10
    context.cancel_event.is_set.return_value = False
    return context


def _install_response(monkeypatch: pytest.MonkeyPatch, body: bytes) -> Mock:
    connection = Mock()
    connection.sock = None
    response = Mock(status=200)
    response.getheader.return_value = str(len(body))
    response.read.side_effect = [body, b""]
    connection.getresponse.return_value = response
    monkeypatch.setattr(
        "tools.hikvision.sidecar_transport.UnixHTTPConnection",
        lambda *_args, **_kwargs: connection,
    )
    return connection


def test_missing_sidecar_returns_typed_unavailability() -> None:
    from tools.hikvision.sidecar_client import get_container_status
    from tools.hikvision.sidecar_transport import SidecarUnavailable

    context = _read_context()
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection", side_effect=OSError),
        pytest.raises(SidecarUnavailable) as failure,
    ):
        get_container_status()

    assert failure.value.code == "DEPENDENCY_UNAVAILABLE"


def test_client_refuses_unauthorized_capability_before_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, get_container_status

    with (
        patch("tools.hikvision.sidecar_transport.current_context", return_value=None),
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection") as connection,
        pytest.raises(SidecarAuthorizationError),
    ):
        get_container_status()

    connection.assert_not_called()


def test_client_refuses_missing_scope_before_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, get_container_status

    context = _read_context(frozenset())
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection") as connection,
        pytest.raises(SidecarAuthorizationError),
    ):
        get_container_status()

    connection.assert_not_called()


def test_sidecar_client_sends_fixed_target_with_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision.sidecar_client import get_container_status

    context = _read_context()
    body = b'{"running":true,"status":"running","started_at":"","health":"healthy"}'
    connection = _install_response(monkeypatch, body)
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
    ):
        assert get_container_status()["running"] is True

    assert connection.request.call_args.args[:2] == ("POST", "/v1/operation")
    assert json.loads(connection.request.call_args.kwargs["body"]) == {
        "operation": "status",
        "target": "hikvision-doorbell",
        "deadline": context.deadline,
    }
    assert connection.request.call_args.kwargs["headers"]["Authorization"] == "Bearer test-secret"


def test_sidecar_client_rejects_oversized_result_before_read() -> None:
    from tools.hikvision.sidecar_client import SidecarProtocolError, get_container_status

    context = _read_context()
    connection = Mock()
    response = Mock(status=200)
    response.getheader.return_value = "70000"
    connection.getresponse.return_value = response
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        patch(
            "tools.hikvision.sidecar_transport.UnixHTTPConnection",
            return_value=connection,
        ),
        pytest.raises(SidecarProtocolError),
    ):
        get_container_status()

    response.read.assert_not_called()


def test_container_restart_is_refused_without_sidecar_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, restart_container

    with (
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection") as connection,
        pytest.raises(SidecarAuthorizationError),
    ):
        restart_container()

    connection.assert_not_called()


def test_logs_are_structured_bounded_and_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.hikvision.sidecar_client import SidecarProtocolError, get_container_logs

    context = _read_context()
    body = json.dumps(
        {
            "events": [
                {"event": "private record", "timestamp": "2026-12-04T10:00:00Z"},
                {
                    "event": "Doorbell ringing",
                    "timestamp": "2026-12-04T10:00:02Z",
                },
            ]
        }
    ).encode()
    connection = _install_response(monkeypatch, body)
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        pytest.raises(SidecarProtocolError, match="unapproved log event"),
    ):
        get_container_logs(tail=50)

    payload = json.loads(connection.request.call_args.kwargs["body"])
    assert payload == {
        "operation": "logs",
        "target": "hikvision-doorbell",
        "deadline": context.deadline,
        "tail": 50,
        "since": "1h",
    }


def test_approved_events_format_without_line_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision.sidecar_client import get_container_logs

    context = _read_context()
    body = json.dumps(
        {
            "events": [
                {
                    "event": "Doorbell ringing",
                    "timestamp": "2026-12-04T10:00:02Z",
                },
                {
                    "event": "Motion detected from Gate",
                    "timestamp": "2026-12-04T10:00:03Z",
                },
            ]
        }
    ).encode()
    _install_response(monkeypatch, body)
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
    ):
        logs = get_container_logs(tail=50)

    assert logs == (
        "2026-12-04T10:00:02Z Doorbell ringing\n2026-12-04T10:00:03Z Motion detected from Gate"
    )


def test_authorized_read_round_trip_uses_sidecar_http_contract(tmp_path: Path) -> None:
    from docker_sidecar.contract import TARGET_ID
    from docker_sidecar.server import make_handler
    from docker_sidecar.service import ContainerState, DockerOperations
    from tools.hikvision.sidecar_client import get_container_status

    class FixtureDocker:
        def inspect(self, container: str, *, deadline: float) -> ContainerState:
            assert container == TARGET_ID
            assert deadline > time.monotonic()
            return {
                "running": True,
                "status": "running",
                "started_at": "2026-12-03T00:00:00Z",
                "health": "healthy",
            }

    socket_path = tmp_path / "sidecar.sock"
    server = socketserver.UnixStreamServer(
        str(socket_path),
        make_handler(DockerOperations(FixtureDocker()), "test-secret"),
    )
    os.chmod(socket_path, 0o666)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    context = _read_context()
    try:
        with (
            patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
            patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
            patch("tools.hikvision.sidecar_transport.SIDECAR_SOCKET_PATH", str(socket_path)),
        ):
            assert get_container_status() == {
                "running": True,
                "status": "running",
                "started_at": "2026-12-03T00:00:00Z",
                "health": "healthy",
            }
    finally:
        server.shutdown()
        worker.join(timeout=2)
        server.server_close()
        socket_path.unlink()


def test_expired_invocation_deadline_prevents_sidecar_connection() -> None:
    from tools.hikvision.sidecar_client import get_container_status
    from tools.hikvision.sidecar_transport import SidecarDeadlineExceeded

    context = _read_context()
    context.deadline = time.monotonic() - 1
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection") as connection,
        pytest.raises(SidecarDeadlineExceeded),
    ):
        get_container_status()

    connection.assert_not_called()


def test_sidecar_client_enforces_total_deadline_after_body_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision import sidecar_transport
    from tools.hikvision.sidecar_client import get_container_status
    from tools.hikvision.sidecar_transport import SidecarDeadlineExceeded

    context = _read_context()
    context.deadline = 15.0
    body = b'{"running":true,"status":"running","started_at":"","health":"healthy"}'
    _install_response(monkeypatch, body)
    clock_values = iter((10.0,) * 9 + (20.0,))
    monkeypatch.setattr(sidecar_transport.time, "monotonic", lambda: next(clock_values))

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        pytest.raises(SidecarDeadlineExceeded, match="deadline"),
    ):
        get_container_status()
