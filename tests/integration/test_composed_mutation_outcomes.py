"""Composed-server mutation outcome regressions (CR-01).

Drives the REAL composed server over REAL stdio with a loopback mock device,
asserting the PUBLIC MCP result classification for ambiguous mutations:

- SetChannel reaches the device but returns malformed JSON -> the public
  result must be MUTATION_OUTCOME_UNKNOWN with write_performed=true,
  never REFUSED_NO_MUTATION.
- Restart reaches the device but returns malformed JSON -> the public result
  must carry an unknown restart acknowledgement, never a clean refusal.

Synthetic identifiers only; loopback I/O only.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = str(Path(__file__).resolve().parents[2])

SERVER_SCRIPT_TEMPLATE = r"""
import json as _json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

artifact_root = sys.argv[1]
malformed_tools = set(sys.argv[2].split(","))
stored_command = "startDriver NTP"
os.environ["MCP_PILOT_MUTATION_GRANT"] = sys.argv[3]

class _MockOpenBK(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        query = urlparse(self.path).query
        content_type = "application/json"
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
        elif path == "/cm" and "SetChannel" in query:
            if "iot_set_flashvars_channel" in malformed_tools:
                body = b"<html>partial device reply</html>"
                content_type = "text/html"
            else:
                body = b"1"
        elif path == "/cm" and "GetChannel" in query:
            body = b"7"
        elif path == "/cm" and "restart" in query:
            if "iot_pilot_restart" in malformed_tools:
                body = b""
            else:
                body = b"{}"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

mock_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenBK)
threading.Thread(target=mock_server.serve_forever, daemon=True).start()
mock_port = mock_server.server_address[1]

os.environ["MCP_MOCK_MODE"] = "0"
os.environ["MCP_TRANSPORT"] = "stdio"
os.environ["MCP_ALLOW_DIRECT_IP_TARGETS"] = "1"
os.environ["MCP_ARTIFACT_ROOT"] = artifact_root
# Qualified write-enabled deployments configure the durable ledger; without it
# the boundary now refuses to mutate (fail-closed replay protection).
os.environ["MCP_OPERATION_LEDGER_PATH"] = os.path.join(artifact_root, "operations.json")
os.environ["MCP_PILOT_MUTATIONS_ENABLED"] = "1"

device_root = os.path.join(artifact_root, "iot-data")
os.makedirs(device_root, exist_ok=True)
os.environ["IOT_DATA_PATH"] = device_root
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

server_command = json.loads(sys.argv[1])
tool = sys.argv[2]
overrides = json.loads(sys.argv[3])


async def main():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    transport = StdioTransport(server_command[0], server_command[1:])
    async with Client(transport) as client:
        try:
            result = await client.call_tool(tool, overrides)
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

TOKEN = "t" * 32


def _grant(operation: str, binds: dict) -> str:
    base = {
        "token": TOKEN,
        "target_id": "dev_pilot",
        "mac": "aa:bb:cc:dd:ee:ff",
        "firmware_build": "1.17.482",
        "operation": operation,
        "max_operations": 1,
        "issued_at": datetime.now(UTC).isoformat(),
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    base.update(binds)
    return json.dumps(base)


def _run(tmp_path: Path, tool: str, grant: str, arguments: dict, malformed: str) -> dict:
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(exist_ok=True)
    call_script = tmp_path / "call.py"
    call_script.write_text(CALL_SCRIPT_TEMPLATE)
    completed = subprocess.run(
        [
            sys.executable,
            str(call_script),
            json.dumps(
                [
                    sys.executable,
                    "-c",
                    SERVER_SCRIPT_TEMPLATE,
                    str(artifact_root),
                    malformed,
                    grant,
                ]
            ),
            tool,
            json.dumps(arguments),
        ],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=REPO_ROOT,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _loads(payload: dict) -> dict:
    try:
        return json.loads(payload["text"])
    except (json.JSONDecodeError, KeyError):
        return {}


class TestComposedMutationOutcomes:
    def test_setchannel_malformed_reply_is_unknown_not_refused(self, tmp_path):
        grant = _grant(
            "iot_set_flashvars_channel",
            {
                "payload_sha256": hashlib.sha256(b"1").hexdigest(),
                "expected_before_sha256": hashlib.sha256(b"7").hexdigest(),
            },
        )
        payload = _run(
            tmp_path,
            "iot_set_flashvars_channel",
            grant,
            {
                "identifier": "dev_pilot",
                "channel": 207,
                "value": 1,
                "expected_current_value": 7,
                "pilot_grant_token": TOKEN,
            },
            malformed="iot_set_flashvars_channel",
        )
        data = _loads(payload)
        assert data, payload
        assert data["success"] is False
        assert data["error"]["outcome"] == "MUTATION_OUTCOME_UNKNOWN"
        assert data["error"]["write_performed"] is True

    def test_restart_malformed_reply_is_unknown_ack(self, tmp_path):
        grant = _grant(
            "iot_pilot_restart",
            {"expected_before_sha256": hashlib.sha256(b"startDriver NTP").hexdigest()},
        )
        payload = _run(
            tmp_path,
            "iot_pilot_restart",
            grant,
            {
                "identifier": "dev_pilot",
                "expected_current_sha256": hashlib.sha256(b"startDriver NTP").hexdigest(),
                "pilot_grant_token": TOKEN,
            },
            malformed="iot_pilot_restart",
        )
        data = _loads(payload)
        assert data, payload
        assert data["success"] is False
        error = data["error"]
        assert error["outcome"] == "MUTATION_OUTCOME_UNKNOWN"
        assert error["write_performed"] is True
