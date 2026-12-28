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

REPO_ROOT = str(Path(__file__).resolve().parents[2])

SERVER_SCRIPT_TEMPLATE = r"""
import asyncio
import os
import sys
import threading

tool = sys.argv[1]
artifact_root = sys.argv[2]
grant_json = sys.argv[3]
stored_command = sys.argv[5] if len(sys.argv) > 5 else "startDriver NTP"

os.environ["MCP_MOCK_MODE"] = "0"
os.environ["MCP_TRANSPORT"] = "stdio"
os.environ["MCP_ARTIFACT_ROOT"] = artifact_root
os.environ["MCP_OPERATION_LEDGER_PATH"] = os.path.join(artifact_root, "operations.json")
os.environ["MCP_PILOT_MUTATIONS_ENABLED"] = "1"
os.environ["MCP_PILOT_MUTATION_GRANT"] = grant_json
os.environ.pop("ENABLE_WRITE_OPERATIONS", None)
os.environ.pop("ENABLE_DANGEROUS_OPERATIONS", None)
os.environ.pop("MCP_PILOT_MUTATION_TARGETS", None)
os.chdir(sys.argv[4])

if tool == "iot_pilot_restart":
    # Mock OpenBK device on loopback serving /api/info, /startup_command and
    # the restart command, so the composed path reaches the ACK receipt.
    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import unquote, urlparse

    class _MockOpenBK(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = unquote(urlparse(self.path).path)
            query = urlparse(self.path).query
            if path == "/api/info":
                body = _json.dumps(
                    {
                        "mac": "aa:bb:cc:dd:ee:ff",
                        "build": "Build on Feb 24 2024 14:55:27 version 1.17.482",
                        "chipset": "BK7231N",
                    }
                ).encode()
            elif path == "/startup_command":
                body = (
                    '<input type="text" id="data" name="data" value="'
                    + stored_command
                    + '">'
                ).encode()
            elif path == "/cm" and "restart" in query:
                body = b"{}"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    mock_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenBK)
    threading.Thread(target=mock_server.serve_forever, daemon=True).start()
    mock_port = mock_server.server_address[1]

    # Route every tool HTTP session to the mock server's ephemeral port: the
    # device ip is recorded as plain 127.0.0.1 (normalize_selector cannot
    # carry ip:port), so the test session class appends the port at
    # construction time. Test scaffolding only.
    # IOT_DATA_PATH must be set before ANY tools.iot_discovery import: the
    # cache path is frozen from the env at import time.
    device_root = os.path.join(artifact_root, "iot-data")
    os.makedirs(device_root, exist_ok=True)
    os.environ["IOT_DATA_PATH"] = device_root
    # The bound target address (loopback) is rewritten into the identifier;
    # direct-IP resolution must stay enabled for the tool-side re-resolve.
    os.environ["MCP_ALLOW_DIRECT_IP_TARGETS"] = "1"
    with open(os.path.join(device_root, "discovered_devices.json"), "w") as handle:
        _json.dump(
            {
                "version": 1,
                "last_scan": "2026-01-01T00:00:00Z",
                "devices": [
                    {
                        "target_id": "dev_pilot",
                        "name": "dev_pilot",
                        "ip": "127.0.0.1",
                        "mac": "aa:bb:cc:dd:ee:ff",
                    }
                ],
            },
            handle,
        )

    import tools.http_session as _http_session_module
    import tools.iot_config as _iot_config_module
    import tools.iot_discovery as _iot_discovery_module

    _OriginalSession = _http_session_module._DeviceHttpSession

    class _PortedSession(_OriginalSession):
        def __init__(self, base_url, *args, **kwargs):
            super().__init__(f"{base_url}:{mock_port}", *args, **kwargs)

    _http_session_module._DeviceHttpSession = _PortedSession
    _iot_config_module._DeviceHttpSession = _PortedSession
    _iot_discovery_module._DeviceHttpSession = _PortedSession

    # Targeting shim: the mock device is bound to loopback, which the
    # production validate_address rejects as non-device. Test scaffolding
    # only, applied before the gate resolves targets; legacy_compat binds
    # the name at import, so both namespaces are patched.
    import local_home_devices_mcp.legacy_compat as _legacy_compat
    import local_home_devices_mcp.targeting as _targeting

    _targeting.validate_address = lambda address, settings: address
    _legacy_compat.validate_address = _targeting.validate_address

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
overrides = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}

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

arguments.update(overrides)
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


def _run_composed(
    tmp_path: Path,
    tool: str,
    token: str,
    grant_json: str,
    argument_overrides: dict | None = None,
    stored_command: str | None = None,
) -> dict:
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
                    *([stored_command] if stored_command else []),
                ]
            ),
            json.dumps(argument_overrides or {}),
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
        # authorize into exact target resolution. The synthetic identifier
        # fails resolution (TARGET_NOT_FOUND from the gate) or the
        # handler's NAME_NOT_RESOLVED — either proves the token path
        # works; a policy FORBIDDEN would not.
        reached_beyond_policy = (
            "TARGET_NOT_FOUND" in payload["text"] or "NAME_NOT_RESOLVED" in payload["text"]
        )
        assert reached_beyond_policy, payload
        assert "FORBIDDEN" not in payload["text"]

        # Refusal-before-target-validation must NOT consume the grant
        # (review thread PRRT_kwDOSSqfeM6-GH_Y): consumption moved to the
        # authorized execution boundary, so a TARGET_NOT_FOUND refusal
        # leaves the ledger without a grant entry.
        ledger_files = list((tmp_path / "artifacts").glob("pilot-grant-ledger.json"))
        if ledger_files:
            ledger = json.loads(ledger_files[0].read_text())
            assert ledger.get("grants") == {}
        # Consumption on a fully successful chain is proven by
        # test_pilot_restart_returns_structured_ack_scheduled.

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
            # Refusal before target validation must not consume the grant
            # (GH_Y); a present ledger stays empty of grant entries.
            ledger_files = list((tool_tmp / "artifacts").glob("pilot-grant-ledger.json"))
            if ledger_files:
                ledger = json.loads(ledger_files[0].read_text())
                assert ledger.get("grants") == {}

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


class TestComposedPilotOutcomeNormalization:
    """Canonical pilot outcomes are returned as structured results, not LegacyToolFailure.

    Live evidence for the defect: restart #1 rebooted the device (uptime 62 s,
    startup 504 B SHA 6fe1323c..., CH207=0) but MCP raised ``LegacyToolFailure:
    legacy tool failed`` because normalize_legacy_result raised on any
    success:false payload — misreporting a successful ACK as failure and
    consuming the grant.
    """

    TOKEN = "t" * 32

    def test_pilot_restart_returns_structured_ack_scheduled(self, tmp_path):
        import hashlib
        from datetime import datetime, timedelta

        grant = json.dumps(
            {
                "token": self.TOKEN,
                "target_id": "dev_pilot",
                "mac": "aa:bb:cc:dd:ee:ff",
                "firmware_build": "1.17.482",
                "operation": "iot_pilot_restart",
                "expected_before_sha256": hashlib.sha256(b"startDriver NTP").hexdigest(),
                "max_operations": 1,
                "issued_at": datetime.now(UTC).isoformat(),
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }
        )
        payload = _run_composed(
            tmp_path,
            "iot_pilot_restart",
            self.TOKEN,
            grant,
            {
                "identifier": "dev_pilot",
                "expected_current_sha256": hashlib.sha256(b"startDriver NTP").hexdigest(),
            },
        )

        assert "LegacyToolFailure" not in payload["text"]
        assert "legacy tool failed" not in payload["text"]
        assert "ACK_SCHEDULED" in payload["text"]
        data = json.loads(payload["text"])
        assert data["success"] is False
        assert data["error"]["outcome"] == "ACK_SCHEDULED"
        assert data["error"]["verified"] is False
        assert data["error"]["write_performed"] is True

        ledger_files = list((tmp_path / "artifacts").glob("pilot-grant-ledger.json"))
        assert len(ledger_files) == 1
        ledger = json.loads(ledger_files[0].read_text())
        assert len(ledger["grants"]) == 1
        assert self.TOKEN not in payload["text"]
        assert self.TOKEN not in ledger_files[0].read_text()

    def test_pilot_restart_drift_returns_structured_refusal_receipt(self, tmp_path):
        import hashlib
        from datetime import datetime, timedelta

        grant = json.dumps(
            {
                "token": self.TOKEN,
                "target_id": "dev_pilot",
                "mac": "aa:bb:cc:dd:ee:ff",
                "firmware_build": "1.17.482",
                "operation": "iot_pilot_restart",
                "expected_before_sha256": hashlib.sha256(b"startDriver NTP").hexdigest(),
                "max_operations": 1,
                "issued_at": datetime.now(UTC).isoformat(),
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }
        )
        # The gate bind passes (argument == grant bind); the DEVICE's stored
        # command is drifted, so the tool's own hash gate refuses.
        payload = _run_composed(
            tmp_path,
            "iot_pilot_restart",
            self.TOKEN,
            grant,
            {
                "identifier": "dev_pilot",
                "expected_current_sha256": hashlib.sha256(b"startDriver NTP").hexdigest(),
            },
            stored_command="drifted on device",
        )

        assert "LegacyToolFailure" not in payload["text"]
        assert "EXPECTED_HASH_MISMATCH" in payload["text"]
        assert "REFUSED_NO_MUTATION" in payload["text"]
        data = json.loads(payload["text"])
        assert data["success"] is False
        assert data["error"]["outcome"] == "REFUSED_NO_MUTATION"
