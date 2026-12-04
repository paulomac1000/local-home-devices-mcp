from __future__ import annotations

from unittest.mock import patch

import pytest


def test_unknown_target_and_arbitrary_path_are_rejected() -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    with pytest.raises(InvalidRequest):
        parse_request({"operation": "status", "target": "other-container"})
    with pytest.raises(InvalidRequest):
        parse_request({"operation": "GET", "path": "/containers/other/json"})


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

        def logs(self, container: str, since: str, tail: int, *, timeout: float) -> str:
            assert (container, since, tail) == ("hikvision-doorbell", "30s", 200)
            return "Private line\nAuthorization: Bearer topsecret\nDoorbell ringing\n" + (
                "Motion detected from Gate\n" * 6000
            )

        def restart(self, container: str, *, timeout: float) -> bool:
            raise AssertionError("logs operation must not restart")

    operations = DockerOperations(FixtureDocker())
    request = parse_request(
        {"operation": "logs", "target": "hikvision-doorbell", "since": "30s", "tail": 200}
    )

    logs = operations.execute(request)["logs"]
    assert isinstance(logs, str)
    assert len(logs.encode()) <= 65536
    assert "Private line" not in logs
    assert "topsecret" not in logs
    assert "Doorbell ringing" in logs


def test_restart_is_denied_by_sidecar_policy_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from docker_sidecar.contract import parse_request
    from docker_sidecar.service import DockerOperations

    class FixtureDocker:
        def inspect(self, container: str, *, timeout: float) -> dict[str, object]:
            raise AssertionError("restart operation must not inspect status")

        def logs(self, container: str, since: str, tail: int, *, timeout: float) -> str:
            raise AssertionError("restart operation must not read logs")

        def restart(self, container: str, *, timeout: float) -> bool:
            raise AssertionError("restart operation must not reach Docker by default")

    monkeypatch.delenv("DOCKER_SIDECAR_ALLOW_RESTART", raising=False)
    operations = DockerOperations(FixtureDocker())
    request = parse_request({"operation": "restart", "target": "hikvision-doorbell"})

    with pytest.raises(PermissionError):
        operations.execute(request)


def test_sidecar_binds_only_to_its_private_container_address() -> None:
    from docker_sidecar.server import private_bind_host

    with (
        patch("docker_sidecar.server.socket.gethostname", return_value="sidecar"),
        patch("docker_sidecar.server.socket.gethostbyname", return_value="172.20.0.4"),
    ):
        assert private_bind_host() == "172.20.0.4"

    with (
        patch("docker_sidecar.server.socket.gethostname", return_value="sidecar"),
        patch("docker_sidecar.server.socket.gethostbyname", return_value="0.0.0.0"),
        pytest.raises(RuntimeError),
    ):
        private_bind_host()
