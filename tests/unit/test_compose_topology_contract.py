"""Compose topology contract (CR-07).

Pins the disabled-state, least-privilege sidecar topology without requiring a
Docker daemon:

- the MCP service never mounts the Docker socket and never uses host PID/etc.
- the sidecar service is profile-gated (never started by default), drops all
  capabilities, sets no-new-privileges, uses an internal-only network and
  reaches Docker only through the read-only engine socket mount.
- no environment flag combination activates the withdrawn sidecar capabilities
  (covered separately in test_manifests.py); this test pins the compose half.
"""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

pytestmark = pytest.mark.unit

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


@pytest.fixture(scope="module")
def services() -> dict:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return doc["services"]


def _volumes(service: dict) -> list[str]:
    return [str(v) for v in service.get("volumes", [])]


class TestMcpServiceIsolation:
    def test_mcp_never_mounts_docker_socket(self, services):
        mcp = services["local-home-devices-mcp"]
        assert not any("docker.sock" in volume for volume in _volumes(mcp))

    def test_mcp_drops_all_capabilities(self, services):
        mcp = services["local-home-devices-mcp"]
        assert "ALL" in mcp.get("cap_drop", [])
        assert any("no-new-privileges" in opt for opt in mcp.get("security_opt", []))
        assert mcp.get("read_only") is True

    def test_mcp_receives_no_docker_host_environment(self, services):
        environment = services["local-home-devices-mcp"].get("environment", {})
        assert "DOCKER_ENGINE_SOCKET" not in environment
        assert "DOCKER_HOST" not in environment
        assert "DOCKER_SIDECAR_HTTP_SOCKET" not in environment


class TestSidecarDisabledTopology:
    def test_sidecar_is_profile_gated(self, services):
        sidecar = services["hikvision-docker-sidecar"]
        assert sidecar.get("profiles") == ["hikvision-docker-sidecar"]

    def test_sidecar_least_privilege(self, services):
        sidecar = services["hikvision-docker-sidecar"]
        assert "ALL" in sidecar.get("cap_drop", [])
        assert any("no-new-privileges" in opt for opt in sidecar.get("security_opt", []))
        assert sidecar.get("read_only") is True
        assert sidecar.get("network_mode") != "host"
        assert sidecar.get("networks") == ["hikvision-sidecar-internal"]

    def test_sidecar_socket_mount_is_read_only(self, services):
        sidecar = services["hikvision-docker-sidecar"]
        socket_mounts = [v for v in _volumes(sidecar) if "docker.sock" in v]
        assert len(socket_mounts) == 1
        assert socket_mounts[0].endswith(":ro")

    def test_sidecar_has_no_host_pid_or_privileged(self, services):
        sidecar = services["hikvision-docker-sidecar"]
        assert sidecar.get("pid") != "host"
        assert sidecar.get("privileged") is not True

    def test_sidecar_network_is_internal(self, services):
        doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        assert doc["networks"]["hikvision-sidecar-internal"]["internal"] is True


class TestMcpPersistentOperationState:
    """Durable replay protection and forensics live on the persistent volume."""

    def test_operation_ledger_and_forensic_root_are_configured(self, services) -> None:
        environment = services["local-home-devices-mcp"].get("environment", {})
        assert environment["MCP_OPERATION_LEDGER_PATH"].startswith("/app/data/")
        assert environment["MCP_FORENSIC_ROOT"].startswith("/app/data/")
        assert not environment["MCP_OPERATION_LEDGER_PATH"].startswith("/tmp")
        assert not environment["MCP_FORENSIC_ROOT"].startswith("/tmp")

    def test_they_sit_on_a_named_persistent_volume(self, services) -> None:
        volumes = _volumes(services["local-home-devices-mcp"])
        assert any(volume.endswith(":/app/data") for volume in volumes)
        tmpfs = [str(entry) for entry in services["local-home-devices-mcp"].get("tmpfs", [])]
        assert any(entry.startswith("/tmp") for entry in tmpfs)
