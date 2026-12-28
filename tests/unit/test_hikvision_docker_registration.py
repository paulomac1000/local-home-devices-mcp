from __future__ import annotations

from pathlib import Path
from unittest.mock import patch


def test_sidecar_activation_is_configuration_only_and_never_probes_socket() -> None:
    from tools.hikvision.sidecar_client import _docker_available

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_ENABLED": "0"}),
        patch("socket.socket", side_effect=AssertionError("socket access is forbidden")),
    ):
        assert _docker_available() is False


def test_mcp_adapters_contain_no_docker_socket_implementation() -> None:
    tool_root = Path(__file__).parents[2] / "tools"
    sources = [path.read_text() for path in tool_root.rglob("*.py")]

    assert not any("DOCKER_SOCKET" in source or "_docker_request" in source for source in sources)


def test_legacy_docker_tool_list_excludes_disabled_container_restart() -> None:
    from tools.constants import DOCKER_TOOL_NAMES

    assert "hikvision_restart_container" not in DOCKER_TOOL_NAMES
