"""Composed-server secret-egress test for OpenHASP config tools (issue #26).

Drives the REAL composed server over the REAL stdio transport with a
synthetic mock OpenHASP panel on loopback. Synthetic canary values only;
no real device credentials and no non-loopback network I/O.

Asserts that forbidden canary bytes never cross the public tool-result
boundary for the success path (allowlisted config projection), the refused
raw download path (SECRET_EGRESS_BLOCKED) and the sanitized file-content
path (boot.cmd).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = str(Path(__file__).resolve().parents[2])

CANARY_PASS = "SYNTHETIC_CANARY_PASS_VALUE_7f3a"
CANARY_PWD = "SYNTHETIC_CANARY_PWD_VALUE_9c21"
CANARY_PASSWORD = "SYNTHETIC_CANARY_PASSWORD_VALUE_d50b"
CANARIES = [CANARY_PASS, CANARY_PWD, CANARY_PASSWORD]

SERVER_SCRIPT_TEMPLATE = r"""
import json as _json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

artifact_root = sys.argv[1]

CANARY_PASS = "SYNTHETIC_CANARY_PASS_VALUE_7f3a"
CANARY_PWD = "SYNTHETIC_CANARY_PWD_VALUE_9c21"

PANEL_CONFIG = {
    "hasp": {"startpage": "1", "theme": "dark", "version": "0.7.0-rc13"},
    "gui": {"bckl": 255, "bcklinv": 0, "idle1": 30, "idle2": 120},
    "mqtt": {
        "host": "192.168.1.100",
        "port": 1883,
        "name": "OpenHASP_Test",
        "pass": CANARY_PASS,
        "user": "panel",
    },
    "wifi": {"ssid": "TestWiFi", "pwd": CANARY_PWD, "pass": CANARY_PASS},
    "custom_plugin_credential_field": "SYNTHETIC_CANARY_LOCAL_KEY_VALUE_2ac7",
}

BOOT_CMD = "startup: pass=" + CANARY_PASS + "; setChannel 207 1"


class _MockOpenHASP(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/config.json":
            body = _json.dumps(PANEL_CONFIG).encode()
            content_type = "application/json"
        elif path == "/boot.cmd":
            body = BOOT_CMD.encode()
            content_type = "text/plain"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)


mock_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenHASP)
threading.Thread(target=mock_server.serve_forever, daemon=True).start()
mock_port = mock_server.server_address[1]

os.environ["MCP_MOCK_MODE"] = "0"
os.environ["MCP_TRANSPORT"] = "stdio"
os.environ["MCP_ALLOW_DIRECT_IP_TARGETS"] = "1"
os.environ["MCP_ARTIFACT_ROOT"] = artifact_root
os.environ["MCP_OPERATION_LEDGER_PATH"] = os.path.join(artifact_root, "operations.json")
os.environ["OPENHASP_HTTP_PORT"] = str(mock_port)

# IOT_DATA_PATH must be set before ANY tools.iot_discovery import.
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
                    "target_id": "dev_openhasp",
                    "name": "dev_openhasp",
                    "ip": "127.0.0.1",
                    "mac": "aa:bb:cc:dd:ee:ff",
                    "type": "openhasp",
                }
            ],
        },
        handle,
    )

# Targeting shim: the mock panel is bound to loopback, which the production
# validate_address rejects as non-device. Test scaffolding only, applied
# before the gate resolves targets.
import local_home_devices_mcp.legacy_compat as _legacy_compat
import local_home_devices_mcp.targeting as _targeting

_targeting.validate_address = lambda address, settings: address
_legacy_compat.validate_address = _targeting.validate_address

# Activation scaffolding (test only): the composed non-mock catalogue keeps
# every openhasp_* capability force-inactive pending separate review. The
# purpose of this test is the egress boundary of the two READ tools, not
# activation policy, so exactly those two reads are activated here.
import local_home_devices_mcp.manifests as _manifests

_original_lifecycle = _manifests._legacy_lifecycle


def _test_lifecycle(name, raw, operation_kind):
    if name in ("openhasp_get_config", "openhasp_download_file"):
        return "active", "available"
    return _original_lifecycle(name, raw, operation_kind)


_manifests._legacy_lifecycle = _test_lifecycle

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


async def main():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    transport = StdioTransport(server_command[0], server_command[1:])
    payloads = []
    async with Client(transport) as client:
        for tool, arguments in [
            ("openhasp_get_config", {"identifier": "dev_openhasp"}),
            (
                "openhasp_download_file",
                {"identifier": "dev_openhasp", "filename": "config.json"},
            ),
            (
                "openhasp_download_file",
                {"identifier": "dev_openhasp", "filename": "boot.cmd"},
            ),
        ]:
            try:
                result = await client.call_tool(tool, arguments)
                text = "".join(
                    block.text for block in result.content if hasattr(block, "text")
                )
                payloads.append({"tool": tool, "kind": "result", "text": text})
            except Exception as exc:
                payloads.append({"tool": tool, "kind": "error", "text": str(exc)})
    print(json.dumps(payloads))


asyncio.run(main())
"""


def _run_composed(tmp_path: Path) -> list[dict]:
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir(exist_ok=True)
    call_script_path = tmp_path / "call_tool.py"
    call_script_path.write_text(CALL_SCRIPT_TEMPLATE)
    completed = subprocess.run(
        [
            sys.executable,
            str(call_script_path),
            json.dumps(
                [
                    sys.executable,
                    "-c",
                    SERVER_SCRIPT_TEMPLATE,
                    str(artifact_root),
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


class TestComposedOpenHASPSecretEgress:
    def test_no_canary_bytes_cross_public_boundary(self, tmp_path):
        payloads = _run_composed(tmp_path)
        assert len(payloads) == 3

        # Every returned payload - success, refusal and sanitized content -
        # must be free of synthetic canary bytes.
        for payload in payloads:
            for canary in CANARIES:
                assert canary not in payload["text"], (
                    f"canary leaked in {payload['tool']} ({payload['kind']})"
                )

        # Success path: allowlisted projection, never raw config.
        config_payload = payloads[0]
        assert config_payload["tool"] == "openhasp_get_config"
        assert config_payload["kind"] == "result"
        parsed = json.loads(config_payload["text"])
        projection = (
            parsed["config_projection"]
            if "config_projection" in parsed
            else parsed["data"]["config_projection"]
        )
        assert projection["mode"] == "allowlist"
        assert projection["fields"]["gui"]["bckl"] == 255
        assert projection["fields"]["mqtt"]["name"] == "OpenHASP_Test"
        assert "wifi" in projection["omitted_keys"]
        # No raw configuration LEAF CONTENT is present anywhere in the
        # result; section names alone (presence flags) are expected.
        assert '"theme"' not in config_payload["text"]
        assert '"startpage"' not in config_payload["text"]
        assert '"ssid"' not in config_payload["text"]
        assert '"user"' not in config_payload["text"]

        # Refusal path: config.json raw download is blocked before I/O.
        # The stable error code survives legacy translation into the public
        # MCP response (regression for review thread PRRT_kwDOSSqfeM6-GH-_).
        refusal_payload = payloads[1]
        assert refusal_payload["tool"] == "openhasp_download_file"
        refusal_text = refusal_payload["text"]
        assert "SECRET_EGRESS_BLOCKED" in refusal_text
        assert "content" not in refusal_text or '"content"' not in refusal_text
        if refusal_payload["kind"] == "result":
            refusal = json.loads(refusal_text)
            error = refusal.get("error", refusal)
            assert error.get("code") == "SECRET_EGRESS_BLOCKED"

        # Sanitized content path: functional data survives, canaries do not.
        boot_payload = payloads[2]
        assert boot_payload["kind"] == "result"
        boot = json.loads(boot_payload["text"])
        content = boot["content"] if "content" in boot else boot["data"]["content"]
        assert "setChannel 207 1" in content
