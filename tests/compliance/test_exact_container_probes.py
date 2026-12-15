"""Exact-container artifact probes (R4 artifact gate).

Runs ONLY inside the dedicated CI `container` gate, after the image was
built once from the exact tested wheel. Marked `real_system` and gated by
an explicit opt-in (`MCP_EXACT_CONTAINER_GATE=1`), so the ordinary
non-real-system suite neither collects nor touches Docker:

- no Docker I/O at import or collection time;
- no behaviour driven by an accidentally inherited environment variable;
- the gate fails (not skips) when the image or a required dependency is
  missing;
- unique campaign container name plus bounded cleanup.

Synthetic mock devices only — zero device I/O.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid

import pytest

mcp = pytest.importorskip("mcp", reason="official MCP client dependency is required")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

pytestmark = [pytest.mark.real_system]

GATE_ENABLED = os.environ.get("MCP_EXACT_CONTAINER_GATE") == "1"
IMAGE = os.environ.get("MCP_CONTAINER_IMAGE_TAG", "")
READ_TOKEN = "0123456789abcdef0123456789abcdef"
CONTAINER = f"lhd-r4-evidence-{uuid.uuid4().hex[:12]}"


def _require_gate() -> str:
    """Validate the disposable environment inside the test (never at collection)."""
    if not GATE_ENABLED:
        pytest.fail("MCP_EXACT_CONTAINER_GATE=1 is required for the exact-container artifact gate")
    if not IMAGE:
        pytest.fail("MCP_CONTAINER_IMAGE_TAG must identify the exact image under test")
    probe = subprocess.run(
        ["docker", "image", "inspect", IMAGE],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if probe.returncode != 0:
        pytest.fail(
            f"exact container image {IMAGE!r} is not available in this disposable environment"
        )
    return IMAGE


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, container: str) -> None:
    import httpx

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        probe = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            logs = subprocess.run(
                ["docker", "logs", container], capture_output=True, text=True, timeout=30
            )
            raise RuntimeError(f"container exited: {logs.stdout[-400:]}")
        try:
            if httpx.get(url, timeout=0.3).status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.2)
    raise TimeoutError("container HTTP server did not become healthy")


def _cleanup(container: str) -> None:
    subprocess.run(
        ["docker", "rm", "-f", container],
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.asyncio
async def test_exact_container_stdio_official_client() -> None:
    image = _require_gate()
    params = StdioServerParameters(
        command="docker",
        args=[
            "run",
            "--rm",
            "-i",
            "--name",
            f"{CONTAINER}-stdio",
            "-e",
            "MCP_MOCK_MODE=1",
            "-e",
            "MCP_TRANSPORT=stdio",
            "-e",
            "ENABLE_WRITE_OPERATIONS=1",
            image,
        ],
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} >= {"mock_get_state", "mock_set_power"}
        write_result = await session.call_tool(
            "mock_set_power", {"identifier": "dev_mock_light", "power": True}
        )
        assert write_result.isError is not True
        state = await session.call_tool("mock_get_state", {"identifier": "dev_mock_light"})
        assert state.isError is not True


@pytest.mark.asyncio
async def test_exact_container_streamable_http_official_client() -> None:
    image = _require_gate()
    port = _free_port()
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            CONTAINER,
            "--network",
            "host",
            "-e",
            "MCP_MOCK_MODE=1",
            "-e",
            "MCP_TRANSPORT=http",
            "-e",
            "BIND_HOST=127.0.0.1",
            "-e",
            f"MCP_PORT={port}",
            "-e",
            f"MCP_AUTH_READ_TOKEN={READ_TOKEN}",
            "-e",
            "MCP_HTTP_DEVELOPMENT_MODE=1",
            image,
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    try:
        import httpx

        base_url = f"http://127.0.0.1:{port}"
        _wait_http(f"{base_url}/health", CONTAINER)
        headers = {"Authorization": "Bearer " + READ_TOKEN}
        async with (
            httpx.AsyncClient(headers=headers) as client,
            streamable_http_client(f"{base_url}/mcp", http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert "mock_get_state" in names
            assert "mock_set_power" not in names
            result = await session.call_tool("mock_get_state", {"identifier": "dev_mock_light"})
            assert result.isError is not True
            denied = await session.call_tool(
                "mock_set_power", {"identifier": "dev_mock_light", "power": True}
            )
            assert denied.isError is True
    finally:
        _cleanup(CONTAINER)
