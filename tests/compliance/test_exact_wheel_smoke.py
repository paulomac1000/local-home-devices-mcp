"""Exact-wheel smoke over the official MCP stdio client (R4).

Executed inside the CI `exact-wheel` job AFTER `dist/*.whl` is built once
from the assessed revision. The smoke installs THAT wheel (pointed to by
`WHEEL_PATH`) into a fresh virtual environment, drives it through the
official MCP stdio client, and covers the listing, representative read,
write boundary, and a failing request (failure path) — all with synthetic
mock devices and zero real device I/O.

Skips when `WHEEL_PATH` is not provided (local non-wheel gate stays
green).
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import venv
from pathlib import Path

import pytest

mcp = pytest.importorskip("mcp", reason="official MCP client dependency is required")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

WHEEL_PATH = os.environ.get("WHEEL_PATH", "")

_MOCK_TOOLS = {
    "mock_capture_snapshot",
    "mock_get_state",
    "mock_set_power",
    "mock_wait",
}


def _create_fresh_venv(venv_dir: Path) -> Path:
    with contextlib.suppress(SystemExit):
        venv.EnvBuilder(with_pip=True, clear=True).create(str(venv_dir))
    pip = venv_dir / "bin" / "pip"
    if not pip.exists():
        subprocess.run(
            [sys.executable, "-m", "virtualenv", "--quiet", "-p", sys.executable, str(venv_dir)],
            check=True,
            timeout=300,
            capture_output=True,
        )
    python = venv_dir / "bin" / "python"
    assert python.exists(), "fresh virtual environment did not produce a python binary"
    return python


def _install_wheel(python: Path, wheel: Path) -> Path:
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--only-binary",
            ":all:",
            str(wheel),
        ],
        check=True,
        timeout=600,
        capture_output=True,
    )
    entrypoint = python.parent / "local-home-devices-mcp"
    assert entrypoint.exists(), "wheel did not install the documented console entrypoint"
    return entrypoint


def _server_params(entrypoint: Path, tmp_path: Path) -> StdioServerParameters:
    return StdioServerParameters(
        command=str(entrypoint),
        args=[],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "MCP_MOCK_MODE": "1",
            "MCP_TRANSPORT": "stdio",
            "ENABLE_WRITE_OPERATIONS": "1",
            "MCP_ARTIFACT_ROOT": str(tmp_path / "artifacts"),
        },
    )


@pytest.mark.asyncio
@pytest.mark.skipif(
    not WHEEL_PATH or not Path(WHEEL_PATH).is_file(),
    reason="WHEEL_PATH must point at the exact built wheel",
)
@pytest.mark.parametrize("scenario", ["smoke", "failure_path"])
async def test_exact_wheel_official_client(tmp_path: Path, scenario: str) -> None:
    wheel = Path(WHEEL_PATH)
    venv_dir = tmp_path / "venv"
    python = _create_fresh_venv(venv_dir)
    entrypoint = _install_wheel(python, wheel)

    params = _server_params(entrypoint, tmp_path)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        info = await session.initialize()
        assert info.serverInfo.name
        tools = await session.list_tools()
        assert {tool.name for tool in tools.tools} >= _MOCK_TOOLS
        if scenario == "smoke":
            write_result = await session.call_tool(
                "mock_set_power", {"identifier": "dev_mock_light", "power": True}
            )
            assert write_result.isError is not True
            read_result = await session.call_tool(
                "mock_get_state", {"identifier": "dev_mock_light"}
            )
            assert read_result.isError is not True
        else:
            failure = await session.call_tool("mock_get_state", {"identifier": "no-such-device"})
            assert failure.isError is True
