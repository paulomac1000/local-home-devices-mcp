"""Exact-container artifact probes (R4).

Executed inside the CI `container` job AFTER the image is built once from the
exact tested wheel. Runs the official MCP client against that exact image
over real stdio and real Streamable HTTP and records the results as JUnit so
the canonical evidence pipeline can bind an `artifact` claim to the image
archive.

Skips when Docker or the exact image is unavailable (local non-container
gate stays green).
"""

from __future__ import annotations

import os
import socket
import subprocess
import time

import httpx
import pytest

pytestmark = [pytest.mark.asyncio]

mcp = pytest.importorskip("mcp", reason="official MCP client dependency is required")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

IMAGE = os.environ.get("MCP_CONTAINER_IMAGE_TAG", "")
READ_TOKEN = "0123456789abcdef0123456789abcdef"


def _image_available() -> bool:
    if not IMAGE:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", IMAGE],
        capture_output=True,
        text=True,
    )
    return probe.returncode == 0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, container: str) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        probe = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container],
            capture_output=True,
            text=True,
        )
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
            raise RuntimeError(f"container exited: {logs.stdout[-400:]}")
        try:
            if httpx.get(url, timeout=0.3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise TimeoutError("container HTTP server did not become healthy")


@pytest.mark.skipif(
    not _image_available(), reason="exact container image is not available in this environment"
)
async def test_exact_container_stdio_official_client() -> None:
    params = StdioServerParameters(
        command="docker",
        args=[
            "run",
            "--rm",
            "-i",
            "-e",
            "MCP_MOCK_MODE=1",
            "-e",
            "MCP_TRANSPORT=stdio",
            "-e",
            "ENABLE_WRITE_OPERATIONS=1",
            IMAGE,
        ],
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        names = {tool.name for tool in tools.tools}
        assert "mock_get_state" in names
        result = await session.call_tool(
            "mock_set_power", {"identifier": "dev_mock_light", "power": True}
        )
        assert result.isError is not True
        state = await session.call_tool("mock_get_state", {"identifier": "dev_mock_light"})
        assert state.isError is not True


@pytest.mark.skipif(
    not _image_available(), reason="exact container image is not available in this environment"
)
async def test_exact_container_streamable_http_official_client() -> None:
    port = _free_port()
    container = "lhd-evidence-probe"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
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
            IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        base_url = f"http://127.0.0.1:{port}"
        _wait_http(f"{base_url}/health", container)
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
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, text=True)
