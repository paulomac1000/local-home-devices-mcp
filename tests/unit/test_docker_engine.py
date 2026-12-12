from __future__ import annotations

import time

import pytest

from docker_sidecar.contract import MonotonicDeadline, parse_relative_duration
from docker_sidecar.engine import DockerEngineClient, decode_log_frames


def _future_deadline() -> MonotonicDeadline:
    return MonotonicDeadline(time.monotonic() + 10)


def test_docker_log_multiplex_frames_decode_as_typed_events() -> None:
    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    stderr = b"2026-12-04T10:00:01Z Authorization: Bearer private-token\n"
    framed = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout
    framed += b"\x02\x00\x00\x00" + len(stderr).to_bytes(4, "big") + stderr

    events = decode_log_frames(framed, _future_deadline())

    assert events == [
        {
            "stream": "stdout",
            "timestamp": "2026-12-04T10:00:00Z",
            "message": "Doorbell ringing",
        },
        {
            "stream": "stderr",
            "timestamp": "2026-12-04T10:00:01Z",
            "message": "Authorization: Bearer private-token",
        },
    ]


def test_docker_api_rejects_non_allowlisted_method_and_path() -> None:
    client = DockerEngineClient()
    deadline = _future_deadline()

    with pytest.raises(PermissionError):
        client._request("POST", "/containers/hikvision-doorbell/restart", deadline=deadline)
    with pytest.raises(PermissionError):
        client._request("GET", "/containers/other/json", deadline=deadline)
    with pytest.raises(PermissionError):
        client._request(
            "GET",
            "http://attacker/v1.41/containers/hikvision-doorbell/json",
            deadline=deadline,
        )


def test_docker_api_uses_pinned_version_and_exact_log_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker_sidecar.engine as engine_module

    now = 1_800_000_000
    monkeypatch.setattr(engine_module.time, "time", lambda: float(now))
    client = DockerEngineClient()
    calls: list[tuple[str, str]] = []
    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    frame = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout

    def request(
        method: str,
        path: str,
        *,
        deadline: MonotonicDeadline,
    ) -> tuple[int, bytes]:
        calls.append((method, path))
        return 200, frame

    monkeypatch.setattr(client, "_request", request)
    events = client.logs(
        "hikvision-doorbell",
        parse_relative_duration("1h"),
        100,
        deadline=_future_deadline(),
    )

    assert events[0]["message"] == "Doorbell ringing"
    assert calls == [
        (
            "GET",
            "/v1.41/containers/hikvision-doorbell/logs?stdout=true&stderr=true&timestamps=true&tail=100&since=1799996400",
        )
    ]


@pytest.mark.parametrize(
    ("relative", "duration_seconds"),
    [("30s", 30), ("1m", 60), ("1h", 3600), ("999h", 3_596_400)],
)
def test_relative_log_duration_is_converted_to_absolute_unix_time(
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
    duration_seconds: int,
) -> None:
    import docker_sidecar.engine as engine_module

    now = 1_800_000_000
    monkeypatch.setattr(engine_module.time, "time", lambda: float(now))
    client = DockerEngineClient()
    paths: list[str] = []
    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    frame = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout

    def request(
        method: str,
        path: str,
        *,
        deadline: MonotonicDeadline,
    ) -> tuple[int, bytes]:
        paths.append(path)
        return 200, frame

    monkeypatch.setattr(client, "_request", request)
    client.logs(
        "hikvision-doorbell",
        parse_relative_duration(relative),
        100,
        deadline=_future_deadline(),
    )

    assert paths[0].endswith(f"since={now - duration_seconds}")


def test_relative_log_window_clamps_before_unix_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker_sidecar.engine as engine_module

    monkeypatch.setattr(engine_module.time, "time", lambda: 10.0)
    client = DockerEngineClient()
    paths: list[str] = []
    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    frame = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout

    def request(
        method: str,
        path: str,
        *,
        deadline: MonotonicDeadline,
    ) -> tuple[int, bytes]:
        paths.append(path)
        return 200, frame

    monkeypatch.setattr(client, "_request", request)
    client.logs(
        "hikvision-doorbell",
        parse_relative_duration("30s"),
        100,
        deadline=_future_deadline(),
    )

    assert paths[0].endswith("since=0")


@pytest.mark.parametrize("since", ["0s", "1000h", "1d", "1.5h", ""])
def test_invalid_relative_log_window_is_rejected(since: str) -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    with pytest.raises(InvalidRequest):
        parse_request(
            {
                "operation": "logs",
                "target": "hikvision-doorbell",
                "deadline": float(_future_deadline()),
                "since": since,
                "tail": 100,
            }
        )


@pytest.mark.parametrize("now", [-1.0, float("nan"), float("inf"), 253_402_300_800.0])
def test_invalid_clock_epoch_is_rejected_before_docker_request(
    monkeypatch: pytest.MonkeyPatch,
    now: float,
) -> None:
    import docker_sidecar.engine as engine_module

    monkeypatch.setattr(engine_module.time, "time", lambda: now)
    client = DockerEngineClient()
    monkeypatch.setattr(
        client,
        "_request",
        lambda *_args, **_kwargs: pytest.fail("invalid clock must not issue a request"),
    )

    with pytest.raises(ValueError, match="timestamp"):
        client.logs(
            "hikvision-doorbell",
            parse_relative_duration("30s"),
            100,
            deadline=_future_deadline(),
        )


def test_docker_api_enforces_total_deadline_after_response_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker_sidecar.engine as engine_module

    class FixtureResponse:
        status = 200

        def read(self, _size: int) -> bytes:
            return b"body"

        def close(self) -> None:
            return

    class FixtureConnection:
        sock = None
        closed = False

        def __init__(self, _socket_path: str, *, deadline: MonotonicDeadline) -> None:
            assert deadline == MonotonicDeadline(1.0)

        def request(self, _method: str, _path: str, *, headers: dict[str, str]) -> None:
            assert headers == {"Connection": "close"}

        def getresponse(self) -> FixtureResponse:
            return FixtureResponse()

        def close(self) -> None:
            self.closed = True

    moments = iter((0.0, 0.5, 2.0))
    monkeypatch.setattr(engine_module.time, "monotonic", lambda: next(moments))
    connection = FixtureConnection("/var/run/docker.sock", deadline=MonotonicDeadline(1.0))
    monkeypatch.setattr(engine_module, "UnixHTTPConnection", lambda *_a, **_k: connection)

    with pytest.raises(TimeoutError, match="deadline"):
        DockerEngineClient()._request(
            "GET",
            "/v1.41/containers/hikvision-doorbell/json",
            deadline=MonotonicDeadline(1.0),
        )

    assert connection.closed is True


def test_docker_api_rejects_noncanonical_log_query_encoding() -> None:
    client = DockerEngineClient()
    path = (
        "/v1.41/containers/hikvision-doorbell/logs?stdout=%74rue&stderr=true&"
        "timestamps=true&tail=100&since=3600"
    )

    with pytest.raises(PermissionError):
        client._request("GET", path, deadline=_future_deadline())


def test_docker_api_inspection_uses_pinned_versioned_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DockerEngineClient()
    calls: list[tuple[str, str]] = []

    def request(
        method: str,
        path: str,
        *,
        deadline: MonotonicDeadline,
    ) -> tuple[int, bytes]:
        calls.append((method, path))
        return 200, b'{"State":{"Running":true,"Status":"running"}}'

    monkeypatch.setattr(client, "_request", request)
    state = client.inspect("hikvision-doorbell", deadline=_future_deadline())

    assert state["running"] is True
    assert calls == [("GET", "/v1.41/containers/hikvision-doorbell/json")]
