from __future__ import annotations

import hashlib
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from tools.http_session import _DeviceHttpSession
from tools.iot_config import _set_startup_command

pytestmark = pytest.mark.integration

_OLD_COMMAND = "startDriver NTP"


class _OpenBKServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.accepted_clear = threading.Event()
        self.release_response = threading.Event()
        self.command = _OLD_COMMAND
        self.response_mode = "trickle"
        super().__init__(("127.0.0.1", 0), _OpenBKHandler)


class _OpenBKHandler(BaseHTTPRequestHandler):
    server: _OpenBKServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/startup_command" and "startup_cmd=1" not in parsed.query:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f'<input name="data" value="{self.server.command}">'.encode())
            return
        if parsed.path == "/startup_command":
            self.server.command = ""
            self.server.accepted_clear.set()
            self.send_response(200)
            if self.server.response_mode == "close":
                self.send_header("Content-Length", "64")
                self.end_headers()
                self.wfile.write(b"partial")
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if self.server.response_mode == "ok":
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"OK")
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if self.server.response_mode == "garbage":
                self.wfile.write(b"7\r\ngarbage\r\n")
                self.wfile.flush()
            while not self.server.release_response.wait(0.02):
                try:
                    self.wfile.write(b"1\r\nx\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        self.send_error(404)


@pytest.fixture
def openbk_server() -> _OpenBKServer:
    server = _OpenBKServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.release_response.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def test_empty_clear_deadline_returns_unknown_and_allows_readback(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = f"http://127.0.0.1:{openbk_server.server_port}"
    monkeypatch.setattr(
        "tools.iot_config._resolve_or_fail", lambda _: address.removeprefix("http://")
    )
    monkeypatch.setattr("tools.iot_discovery._detect_device_type", lambda *_: "openbk")
    monkeypatch.setattr(
        "tools.iot_config._DeviceHttpSession",
        lambda base_url, **kwargs: _DeviceHttpSession(address, **kwargs),
    )

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(
        _set_startup_command,
        "test-device",
        "",
        hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
        0.2,
        True,
    )
    try:
        assert openbk_server.accepted_clear.wait(timeout=0.5)
        future.result(timeout=0.6)
        completed_before_release = True
    except TimeoutError:
        completed_before_release = False
    finally:
        openbk_server.release_response.set()
    result = future.result(timeout=1)
    executor.shutdown(wait=True)

    assert completed_before_release
    receipt = json.loads(result)["error"]
    assert receipt["outcome"] == "MUTATION_OUTCOME_UNKNOWN"
    assert receipt["retryable"] is False
    assert receipt["unknown_outcome"] is True
    session = _DeviceHttpSession(address, default_timeout=0.2)
    assert 'value=""' in session.get_form("/startup_command")


@pytest.mark.asyncio
async def test_unknown_clear_releases_target_permit_for_followup_read(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_home_devices_mcp.config import Settings
    from local_home_devices_mcp.legacy_compat import _wrap
    from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS, MockTargetResolver
    from local_home_devices_mcp.policy import OperationGate, Principal

    address = f"http://127.0.0.1:{openbk_server.server_port}"
    monkeypatch.setattr(
        "tools.iot_config._resolve_or_fail", lambda _: address.removeprefix("http://")
    )
    monkeypatch.setattr("tools.iot_discovery._detect_device_type", lambda *_: "openbk")
    monkeypatch.setattr(
        "tools.iot_config._DeviceHttpSession",
        lambda base_url, **kwargs: _DeviceHttpSession(address, **kwargs),
    )

    def clear_startup_command(identifier: str, power: bool) -> str:
        return _set_startup_command(
            identifier,
            "",
            hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
            0.2,
            True,
        )

    runtime = OperationGate(
        Settings.for_mock(),
        MOCK_MANIFESTS,
        target_resolver=MockTargetResolver(),
    )
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 500
    outcome = await runtime.invoke_async(
        "mock_set_power",
        _wrap(clear_startup_command),
        {"identifier": "Mock Light", "power": True},
        Principal("writer", frozenset({"devices:power:write"}), "test"),
    )

    assert outcome["error"]["code"] == "MUTATION_OUTCOME_UNKNOWN"
    assert runtime.concurrency.entry_count == 0
    next_read = await runtime.invoke_async(
        "mock_get_state",
        lambda identifier: "read proceeded",
        {"identifier": "Mock Light"},
        Principal("reader", frozenset({"devices:read"}), "test"),
    )
    assert next_read == "read proceeded"


@pytest.mark.parametrize(
    ("response_mode", "expected_outcome"),
    [
        ("garbage", "MUTATION_OUTCOME_UNKNOWN"),
        ("close", "MUTATION_OUTCOME_UNKNOWN"),
        ("ok", "APPLIED_VERIFIED"),
    ],
)
def test_clear_receipt_uses_readback_after_ack_variants(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
    response_mode: str,
    expected_outcome: str,
) -> None:
    address = f"http://127.0.0.1:{openbk_server.server_port}"
    openbk_server.response_mode = response_mode
    monkeypatch.setattr(
        "tools.iot_config._resolve_or_fail", lambda _: address.removeprefix("http://")
    )
    monkeypatch.setattr("tools.iot_discovery._detect_device_type", lambda *_: "openbk")
    monkeypatch.setattr(
        "tools.iot_config._DeviceHttpSession",
        lambda base_url, **kwargs: _DeviceHttpSession(address, **kwargs),
    )

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(
        _set_startup_command,
        "test-device",
        "",
        hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
        0.2,
        True,
    )
    try:
        assert openbk_server.accepted_clear.wait(timeout=0.5)
        future.result(timeout=0.6)
        completed_before_release = True
    except TimeoutError:
        completed_before_release = False
    finally:
        openbk_server.release_response.set()
    result = future.result(timeout=1)
    executor.shutdown(wait=True)

    receipt = json.loads(result)
    body = receipt.get("data", receipt.get("error", {}))
    assert body["outcome"] == expected_outcome
    assert receipt["success"] is (expected_outcome == "APPLIED_VERIFIED")
    assert completed_before_release
    if expected_outcome == "APPLIED_VERIFIED":
        assert body["after"]["length_bytes"] == 0
    assert openbk_server.command == ""
