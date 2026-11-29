"""Composed-server tests for the pilot_grant_token schema surface (WP2 defect).

FastMCP builds tool input schemas from the registered function signatures.
Before the fix, the three pilot mutations did not expose ``pilot_grant_token``,
so a schema-valid client call carrying the token the policy gate requires was
rejected with ``unexpected_keyword_argument`` before the handler ran. These
tests drive the REAL composed server over the REAL stdio transport (non-mock
catalogue, real policy gate, real ledger) in isolated subprocesses, so
``install_legacy_safety`` cannot leak into other tests and each scenario
starts from a fresh process and fresh ledger.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = "/home/pablo/tasmota-openbk-mcp-worktrees/issue-264-openbk-port"

SERVER_SCRIPT_TEMPLATE = r"""
import asyncio
import os
import sys

tool = sys.argv[1]
artifact_root = sys.argv[2]
grant_json = sys.argv[3]

os.environ["MCP_MOCK_MODE"] = "0"
os.environ["MCP_TRANSPORT"] = "stdio"
os.environ["MCP_ARTIFACT_ROOT"] = artifact_root
os.environ["MCP_PILOT_MUTATIONS_ENABLED"] = "1"
os.environ["MCP_PILOT_MUTATION_GRANT"] = grant_json
os.environ.pop("ENABLE_WRITE_OPERATIONS", None)
os.environ.pop("ENABLE_DANGEROUS_OPERATIONS", None)
os.environ.pop("MCP_PILOT_MUTATION_TARGETS", None)
os.chdir(sys.argv[4])

from local_home_devices_mcp.composition import build_server
from local_home_devices_mcp.config import load_settings

server, _gate = build_server(load_settings())
server.run()
"""

CALL_SCRIPT_TEMPLATE = r"""
import asyncio
import json
import sys

tool = sys.argv[1]
token = sys.argv[2]
server_command = json.loads(sys.argv[3])

arguments = {
    "iot_set_startup_command": {
        "identifier": "dev_unresolved",
        "command": "new command",
        "expected_current_sha256": "a" * 64,
    },
    "iot_set_flashvars_channel": {
        "identifier": "dev_unresolved",
        "channel": 207,
        "value": 1,
        "expected_current_value": 7,
    },
    "iot_pilot_restart": {
        "identifier": "dev_unresolved",
        "expected_current_sha256": "a" * 64,
    },
}[tool]

if token:
    arguments["pilot_grant_token"] = token


async def main():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    transport = StdioTransport(server_command[0], server_command[1:])
    async with Client(transport) as client:
        try:
            result = await client.call_tool(tool, arguments)
            payload = {
                "kind": "result",
                "text": "".join(
                    block.text for block in result.content if hasattr(block, "text")
                ),
            }
        except Exception as exc:
            payload = {"kind": "error", "text": str(exc)}
    print(json.dumps(payload))


asyncio.run(main())
"""


def _grant_json(operation: str, token: str, binds: dict) -> str:
    base = {
        "token": token,
        "target_id": "dev_unresolved",
        "mac": "aa:bb:cc:dd:ee:ff",
        "firmware_build": "1.17.482",
        "operation": operation,
        "expected_before_sha256": "a" * 64,
        "max_operations": 1,
        "issued_at": datetime.now(UTC).isoformat(),
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    base.update(binds)
    return json.dumps(base)


def _run_composed(tmp_path: Path, tool: str, token: str, grant_json: str) -> dict:
    import subprocess

    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(exist_ok=True)
    server_script = SERVER_SCRIPT_TEMPLATE
    call_script_path = tmp_path / "call_tool.py"
    call_script_path.write_text(CALL_SCRIPT_TEMPLATE)
    completed = subprocess.run(
        [
            sys.executable,
            str(call_script_path),
            tool,
            token,
            json.dumps(
                [
                    sys.executable,
                    "-c",
                    server_script,
                    tool,
                    str(artifact_root),
                    grant_json,
                    REPO_ROOT,
                ]
            ),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=REPO_ROOT,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    output_lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return json.loads(output_lines[-1])


class TestComposedPilotTokenSurface:
    """WP2: the policy gate's token must survive the public tool schema."""

    TOKEN = "t" * 32

    def test_valid_token_reaches_handler_and_consumes_grant(self, tmp_path):
        payload = _run_composed(
            tmp_path,
            "iot_set_startup_command",
            self.TOKEN,
            _grant_json(
                "iot_set_startup_command",
                self.TOKEN,
                {"payload_sha256": hashlib.sha256(b"new command").hexdigest()},
            ),
        )
        # The policy gate accepted the token: the call proceeds past
        # authorize (grant consumed) into exact target resolution / handler.
        # The synthetic identifier fails resolution (TARGET_NOT_FOUND from
        # the gate) or the handler's NAME_NOT_RESOLVED — either proves the
        # token path works; a policy FORBIDDEN would not.
        reached_beyond_policy = (
            "TARGET_NOT_FOUND" in payload["text"] or "NAME_NOT_RESOLVED" in payload["text"]
        )
        assert reached_beyond_policy, payload
        assert "FORBIDDEN" not in payload["text"]

        ledger_files = list((tmp_path / "artifacts").glob("pilot-grant-ledger.json"))
        assert len(ledger_files) == 1
        ledger = json.loads(ledger_files[0].read_text())
        assert len(ledger["grants"]) == 1
        consumed = next(iter(ledger["grants"].values()))
        assert consumed["consumed"] == 1

    def test_missing_token_refused_without_consumption(self, tmp_path):
        payload = _run_composed(
            tmp_path,
            "iot_set_startup_command",
            "",
            _grant_json("iot_set_startup_command", self.TOKEN, {}),
        )
        assert payload["kind"] == "error"
        assert "FORBIDDEN" in payload["text"]
        assert "token does not match" in payload["text"]
        ledger_files = list((tmp_path / "artifacts").glob("pilot-grant-ledger.json"))
        assert (
            all(json.loads(f.read_text()).get("grants") == {} for f in ledger_files)
            if ledger_files
            else True
        )

    def test_wrong_token_refused_without_consumption(self, tmp_path):
        payload = _run_composed(
            tmp_path,
            "iot_set_startup_command",
            "w" * 32,
            _grant_json("iot_set_startup_command", self.TOKEN, {}),
        )
        assert payload["kind"] == "error"
        assert "token does not match" in payload["text"]
        assert self.TOKEN not in payload["text"]
        ledger_files = list((tmp_path / "artifacts").glob("pilot-grant-ledger.json"))
        assert (
            all(json.loads(f.read_text()).get("grants") == {} for f in ledger_files)
            if ledger_files
            else True
        )

    def test_flashvars_and_restart_reach_handler_with_valid_token(self, tmp_path):
        for tool, binds in (
            (
                "iot_set_flashvars_channel",
                {
                    "payload_sha256": hashlib.sha256(b"1").hexdigest(),
                    "expected_before_sha256": hashlib.sha256(b"7").hexdigest(),
                },
            ),
            ("iot_pilot_restart", {}),
        ):
            tool_tmp = tmp_path / tool
            tool_tmp.mkdir()
            payload = _run_composed(
                tool_tmp, tool, self.TOKEN, _grant_json(tool, self.TOKEN, binds)
            )
            reached_beyond_policy = (
                "TARGET_NOT_FOUND" in payload["text"] or "NAME_NOT_RESOLVED" in payload["text"]
            )
            assert reached_beyond_policy, payload
            assert "FORBIDDEN" not in payload["text"]
            ledger_files = list((tool_tmp / "artifacts").glob("pilot-grant-ledger.json"))
            assert len(ledger_files) == 1
            ledger = json.loads(ledger_files[0].read_text())
            assert len(ledger["grants"]) == 1

    def test_token_never_appears_in_responses_or_receipts(self, tmp_path):
        payload = _run_composed(
            tmp_path,
            "iot_set_startup_command",
            self.TOKEN,
            _grant_json(
                "iot_set_startup_command",
                self.TOKEN,
                {"payload_sha256": hashlib.sha256(b"new command").hexdigest()},
            ),
        )
        assert self.TOKEN not in json.dumps(payload)
        for ledger_file in (tmp_path / "artifacts").glob("pilot-grant-ledger.json"):
            assert self.TOKEN not in ledger_file.read_text()
