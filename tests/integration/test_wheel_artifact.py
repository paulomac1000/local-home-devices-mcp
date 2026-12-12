"""C5 exact-artifact regressions: wheel identity, fresh-venv install, stdio handshake.

The wheel is built from the exact working tree, hashed, installed into a fresh
virtual environment, and driven through the official MCP stdio client against
the installed console entrypoint -- with no path to this source tree on the
server's import path.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import subprocess
import sys
import venv
from pathlib import Path

import pytest

pytest.importorskip("build", reason="the 'build' dev dependency is required")
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
_MOCK_TOOLS = {
    "mock_capture_snapshot",
    "mock_get_state",
    "mock_set_power",
    "mock_wait",
}


def _build_wheel(dist_dir: Path) -> Path:
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist_dir)],
        cwd=ROOT,
        check=True,
        timeout=300,
        capture_output=True,
        text=True,
    )
    wheels = sorted(dist_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected exactly one built wheel, found {wheels}"
    return wheels[0]


def _create_fresh_venv(venv_dir: Path) -> Path:
    with contextlib.suppress(SystemExit):
        venv.EnvBuilder(with_pip=True, clear=True).create(str(venv_dir))
    pip = venv_dir / "bin" / "pip"
    if not pip.exists():
        subprocess.run(
            [sys.executable, "-m", "virtualenv", "--quiet", "-p", sys.executable, str(venv_dir)],
            check=True,
            timeout=300,
        )
    python = venv_dir / "bin" / "python"
    assert python.exists(), "fresh virtual environment did not produce a python binary"
    return python


def _install_wheel(python: Path, wheel: Path) -> None:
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
        text=True,
    )


def test_exact_wheel_installs_and_serves_stdio_mcp(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    wheel = _build_wheel(dist_dir)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert len(digest) == 64
    print(f"exact wheel: {wheel.name} sha256={digest}")

    venv_dir = tmp_path / "venv"
    python = _create_fresh_venv(venv_dir)
    _install_wheel(python, wheel)

    resolved_server = subprocess.run(
        [str(python), "-c", "import server; print(server.__file__)"],
        cwd=tmp_path,
        check=True,
        timeout=60,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert resolved_server.startswith(str(venv_dir)), (
        f"installed artifact must resolve from the fresh venv, not {resolved_server}"
    )

    entrypoint = venv_dir / "bin" / "local-home-devices-mcp"
    assert entrypoint.exists(), "wheel did not install the documented console entrypoint"

    async def handshake() -> tuple[str, set[str]]:
        params = StdioServerParameters(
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
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            info = await session.initialize()
            tools = await session.list_tools()
            return info.serverInfo.name, {tool.name for tool in tools.tools}

    server_name, tool_names = asyncio.run(asyncio.wait_for(handshake(), timeout=120))

    assert server_name
    assert tool_names >= _MOCK_TOOLS
