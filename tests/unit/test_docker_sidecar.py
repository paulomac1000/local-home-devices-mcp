from __future__ import annotations

import json

import pytest


def test_unknown_target_and_arbitrary_path_are_rejected() -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    with pytest.raises(InvalidRequest):
        parse_request({"operation": "status", "target": "other-container"})
    with pytest.raises(InvalidRequest):
        parse_request({"operation": "GET", "path": "/containers/other/json"})


def test_restart_is_not_a_supported_sidecar_operation() -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    with pytest.raises(InvalidRequest):
        parse_request({"operation": "restart", "target": "hikvision-doorbell"})


def test_status_is_scoped_to_the_fixed_container() -> None:
    from docker_sidecar.contract import parse_request
    from docker_sidecar.service import ContainerState, DockerOperations

    class FixtureDocker:
        def inspect(self, container: str, *, timeout: float) -> ContainerState:
            assert container == "hikvision-doorbell"
            assert timeout > 0
            return {"running": True, "status": "running", "health": "healthy"}

    operations = DockerOperations(FixtureDocker())
    request = parse_request({"operation": "status", "target": "hikvision-doorbell"})

    assert operations.execute(request) == {
        "running": True,
        "status": "running",
        "started_at": "",
        "health": "healthy",
    }


def test_logs_are_event_allowlisted_and_byte_bounded() -> None:
    from docker_sidecar.contract import parse_request
    from docker_sidecar.service import ContainerState, DockerOperations

    class FixtureDocker:
        def inspect(self, container: str, *, timeout: float) -> ContainerState:
            raise AssertionError("logs operation must not inspect status")

        def logs(
            self, container: str, since: str, tail: int, *, timeout: float
        ) -> list[dict[str, str]]:
            assert (container, since, tail) == ("hikvision-doorbell", "30s", 200)
            return [
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:00Z",
                    "message": "Private line",
                },
                {
                    "stream": "stderr",
                    "timestamp": "2026-12-04T10:00:01Z",
                    "message": "Authorization: Bearer topsecret",
                },
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:02Z",
                    "message": "Doorbell ringing",
                },
                *(
                    [
                        {
                            "stream": "stdout",
                            "timestamp": "2026-12-04T10:00:03Z",
                            "message": "Motion detected from Gate",
                        }
                    ]
                    * 6000
                ),
            ]

    operations = DockerOperations(FixtureDocker())
    request = parse_request(
        {"operation": "logs", "target": "hikvision-doorbell", "since": "30s", "tail": 200}
    )

    result = operations.execute(request)
    events = result["events"]
    assert len(json.dumps(events, separators=(",", ":")).encode()) <= 65536
    assert all("Private line" not in event["message"] for event in events)
    assert all("topsecret" not in event["message"] for event in events)
    assert any("Doorbell ringing" in event["message"] for event in events)


def test_docker_log_multiplex_frames_decode_as_typed_events() -> None:
    from docker_sidecar.server import decode_log_frames

    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    stderr = b"2026-12-04T10:00:01Z Authorization: Bearer private-token\n"
    framed = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout
    framed += b"\x02\x00\x00\x00" + len(stderr).to_bytes(4, "big") + stderr

    events = decode_log_frames(framed)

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
    from docker_sidecar.server import DockerEngineClient

    client = DockerEngineClient()

    with pytest.raises(PermissionError):
        client._request("POST", "/containers/hikvision-doorbell/restart", timeout=1.0)
    with pytest.raises(PermissionError):
        client._request("GET", "/containers/other/json", timeout=1.0)
    with pytest.raises(PermissionError):
        client._request(
            "GET",
            "http://attacker/v1.41/containers/hikvision-doorbell/json",
            timeout=1.0,
        )


def test_docker_api_uses_pinned_version_and_exact_log_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docker_sidecar.server import DockerEngineClient

    client = DockerEngineClient()
    calls: list[tuple[str, str]] = []
    stdout = b"2026-12-04T10:00:00Z Doorbell ringing\n"
    frame = b"\x01\x00\x00\x00" + len(stdout).to_bytes(4, "big") + stdout

    def request(method: str, path: str, *, timeout: float) -> tuple[int, bytes]:
        calls.append((method, path))
        return 200, frame

    monkeypatch.setattr(client, "_request", request)
    events = client.logs("hikvision-doorbell", "1h", 100, timeout=1.0)

    assert events[0]["message"] == "Doorbell ringing"
    assert calls == [
        (
            "GET",
            "/v1.41/containers/hikvision-doorbell/logs?stdout=true&stderr=true&timestamps=true&tail=100&since=3600",
        )
    ]


def test_docker_api_enforces_total_deadline_after_response_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker_sidecar.server as server_module
    from docker_sidecar.server import DockerEngineClient

    class FixtureResponse:
        status = 200

        def read(self, _size: int) -> bytes:
            return b"body"

    class FixtureConnection:
        sock = None

        def __init__(self, _socket_path: str, *, timeout: float) -> None:
            assert timeout == 1.0

        def request(self, _method: str, _path: str, *, headers: dict[str, str]) -> None:
            assert headers == {"Connection": "close"}

        def getresponse(self) -> FixtureResponse:
            return FixtureResponse()

        def close(self) -> None:
            return

    moments = iter((0.0, 0.5, 2.0))
    monkeypatch.setattr(server_module.time, "monotonic", lambda: next(moments))
    monkeypatch.setattr(server_module, "UnixHTTPConnection", FixtureConnection)

    with pytest.raises(TimeoutError, match="total deadline"):
        DockerEngineClient()._request(
            "GET",
            "/v1.41/containers/hikvision-doorbell/json",
            timeout=1.0,
        )


def test_docker_api_rejects_noncanonical_log_query_encoding() -> None:
    from docker_sidecar.server import DockerEngineClient

    client = DockerEngineClient()
    path = (
        "/v1.41/containers/hikvision-doorbell/logs?stdout=%74rue&stderr=true&"
        "timestamps=true&tail=100&since=3600"
    )

    with pytest.raises(PermissionError):
        client._request("GET", path, timeout=1.0)


def test_docker_api_inspection_uses_pinned_versioned_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docker_sidecar.server import DockerEngineClient

    client = DockerEngineClient()
    calls: list[tuple[str, str]] = []

    def request(method: str, path: str, *, timeout: float) -> tuple[int, bytes]:
        calls.append((method, path))
        return 200, b'{"State":{"Running":true,"Status":"running"}}'

    monkeypatch.setattr(client, "_request", request)
    state = client.inspect("hikvision-doorbell", timeout=1.0)

    assert state["running"] is True
    assert calls == [("GET", "/v1.41/containers/hikvision-doorbell/json")]
