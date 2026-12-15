"""Exact-wheel smoke over the official MCP stdio client (R4 artifact gate).

Executed inside the CI `exact-wheel` job AFTER `dist/*.whl` is built once
from the assessed revision. The smoke installs THAT wheel (pointed to by
`WHEEL_PATH`) into a fresh virtual environment using the existing OFFLINE
wheelhouse and hash-locked requirements (no network, no alternative
dependency versions), then drives it through the official MCP stdio client:
listing, representative read, write boundary, and a failing request.

Gate semantics:
- dedicated gate (`MCP_EXACT_WHEEL_GATE=1`): a missing wheel, wheelhouse or
  lock file FAILS the gate (never a silent skip);
- ordinary non-real-system suite: no gate, no paths -> skip before any I/O.

Synthetic mock devices only — zero device I/O.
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

pytestmark = [pytest.mark.real_system]

GATE_ENABLED = os.environ.get("MCP_EXACT_WHEEL_GATE") == "1"
WHEEL_PATH = os.environ.get("WHEEL_PATH", "")
WHEELHOUSE = os.environ.get("WHEELHOUSE", "")
REQUIREMENTS_LOCK = os.environ.get("REQUIREMENTS_LOCK", "")

_MOCK_TOOLS = {
    "mock_capture_snapshot",
    "mock_get_state",
    "mock_set_power",
    "mock_wait",
}


def _require_gate_inputs() -> tuple[Path, Path, Path]:
    """Validate gate inputs inside the test; FAIL in the gate, skip otherwise."""
    if not GATE_ENABLED:
        if not WHEEL_PATH or not Path(WHEEL_PATH).is_file():
            pytest.skip("exact-wheel artifact gate is not enabled in this environment")
        pytest.fail("WHEEL_PATH without MCP_EXACT_WHEEL_GATE=1 must not run the recorded smoke")
    missing = [
        name
        for name, value, check in (
            ("WHEEL_PATH", WHEEL_PATH, Path(WHEEL_PATH).is_file() if WHEEL_PATH else False),
            ("WHEELHOUSE", WHEELHOUSE, Path(WHEELHOUSE).is_dir() if WHEELHOUSE else False),
            (
                "REQUIREMENTS_LOCK",
                REQUIREMENTS_LOCK,
                Path(REQUIREMENTS_LOCK).is_file() if REQUIREMENTS_LOCK else False,
            ),
        )
        if not check
    ]
    if missing:
        pytest.fail(f"exact-wheel gate requires {', '.join(missing)}")
    return Path(WHEEL_PATH), Path(WHEELHOUSE), Path(REQUIREMENTS_LOCK)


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


def _install_offline(python: Path, wheel: Path, wheelhouse: Path, lock: Path) -> Path:
    """Install the exact wheel with hash-locked, offline dependencies."""
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-index",
            f"--find-links={wheelhouse}",
            "--require-hashes",
            "-r",
            str(lock),
        ],
        check=True,
        timeout=600,
        capture_output=True,
    )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-index",
            "--no-deps",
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
@pytest.mark.parametrize("scenario", ["smoke", "failure_path"])
async def test_exact_wheel_official_client(tmp_path: Path, scenario: str) -> None:
    wheel, wheelhouse, lock = _require_gate_inputs()
    venv_dir = tmp_path / "venv"
    python = _create_fresh_venv(venv_dir)
    entrypoint = _install_offline(python, wheel, wheelhouse, lock)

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
            failure = await session.call_tool(
                "mock_get_state", {"identifier": "synthetic-missing-device"}
            )
            assert failure.isError is True
