from __future__ import annotations

import asyncio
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
        self.preread_started = threading.Event()
        self.release_preread = threading.Event()
        self.block_preread = False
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
            if self.server.block_preread:
                self.server.preread_started.set()
                self.server.release_preread.wait(timeout=10)
            self.send_response(200)
            self.end_headers()
            try:
                self.wfile.write(f'<input name="data" value="{self.server.command}">'.encode())
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        if parsed.path == "/startup_command":
            if self.server.response_mode != "invalid_complete":
                self.server.command = ""
            self.server.accepted_clear.set()
            if self.server.response_mode == "error":
                self.send_response(500)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"error")
                return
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
            if self.server.response_mode == "invalid_complete":
                self.send_header("Content-Length", "7")
                self.end_headers()
                self.wfile.write(b"garbage")
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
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
        server.release_preread.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def test_empty_clear_partial_ack_is_unknown_and_allows_readback(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = f"http://127.0.0.1:{openbk_server.server_port}"
    openbk_server.response_mode = "close"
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
        5,
        True,
    )
    try:
        assert openbk_server.accepted_clear.wait(timeout=2)
        future.result(timeout=3)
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
    session = _DeviceHttpSession(address, default_timeout=5)
    assert 'value=""' in session.get_form("/startup_command")


@pytest.mark.asyncio
async def test_client_cancellation_retains_target_permit_until_worker_stops(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_home_devices_mcp.config import Settings
    from local_home_devices_mcp.legacy_compat import _wrap
    from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS, MockTargetResolver
    from local_home_devices_mcp.policy import OperationGate, PolicyError, Principal

    address = f"http://127.0.0.1:{openbk_server.server_port}"
    monkeypatch.setattr(
        "tools.iot_config._resolve_or_fail", lambda _: address.removeprefix("http://")
    )
    monkeypatch.setattr("tools.iot_discovery._detect_device_type", lambda *_: "openbk")
    monkeypatch.setattr(
        "tools.iot_config._DeviceHttpSession",
        lambda base_url, **kwargs: _DeviceHttpSession(address, **kwargs),
    )

    worker_stopped = threading.Event()

    def clear_startup_command(identifier: str, power: bool) -> str:
        try:
            return _set_startup_command(
                identifier,
                "",
                hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
                5,
                True,
            )
        finally:
            worker_stopped.set()

    runtime = OperationGate(
        Settings.for_mock(),
        MOCK_MANIFESTS,
        target_resolver=MockTargetResolver(),
    )
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 5000
    runtime.catalog["mock_set_power"]["concurrency"]["queue_limit"] = 0
    first = asyncio.create_task(
        runtime.invoke_async(
            "mock_set_power",
            _wrap(clear_startup_command),
            {"identifier": "Mock Light", "power": True},
            Principal("writer", frozenset({"devices:power:write"}), "test"),
        )
    )
    assert await asyncio.to_thread(openbk_server.accepted_clear.wait, 2)
    with pytest.raises(PolicyError, match="queue is full"):
        await runtime.invoke_async(
            "mock_set_power",
            lambda identifier, power: "must not dispatch",
            {"identifier": "Mock Light", "power": False},
            Principal("writer", frozenset({"devices:power:write"}), "test"),
        )
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.to_thread(worker_stopped.wait, 2)

    next_read = await runtime.invoke_async(
        "mock_get_state",
        lambda identifier: "read proceeded",
        {"identifier": "Mock Light"},
        Principal("reader", frozenset({"devices:read"}), "test"),
    )
    assert next_read == "read proceeded"
    assert openbk_server.command == ""


@pytest.mark.asyncio
async def test_operation_deadline_cancels_transport_and_releases_permit_after_worker_stops(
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
    worker_stopped = threading.Event()

    def clear_startup_command(identifier: str, power: bool) -> str:
        try:
            return _set_startup_command(
                identifier,
                "",
                hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
                5,
                True,
            )
        finally:
            worker_stopped.set()

    runtime = OperationGate(
        Settings.for_mock(),
        MOCK_MANIFESTS,
        target_resolver=MockTargetResolver(),
    )
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 1000
    runtime.catalog["mock_set_power"]["concurrency"]["queue_limit"] = 0
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            runtime.invoke_async(
                "mock_set_power",
                _wrap(clear_startup_command),
                {"identifier": "Mock Light", "power": True},
                Principal("writer", frozenset({"devices:power:write"}), "test"),
            ),
            timeout=3,
        )
    assert openbk_server.accepted_clear.is_set()
    assert await asyncio.to_thread(worker_stopped.wait, 2)
    next_read = await runtime.invoke_async(
        "mock_get_state",
        lambda identifier: "reconciliation read proceeded",
        {"identifier": "Mock Light"},
        Principal("reader", frozenset({"devices:read"}), "test"),
    )
    assert next_read == "reconciliation read proceeded"


@pytest.mark.asyncio
async def test_expired_pre_dispatch_budget_returns_refusal_not_unknown_receipt(
    openbk_server: _OpenBKServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_home_devices_mcp.config import Settings
    from local_home_devices_mcp.legacy_compat import _wrap
    from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS, MockTargetResolver
    from local_home_devices_mcp.policy import OperationGate, PolicyError, Principal

    address = f"http://127.0.0.1:{openbk_server.server_port}"
    openbk_server.block_preread = True
    monkeypatch.setattr(
        "tools.iot_config._resolve_or_fail", lambda _: address.removeprefix("http://")
    )
    monkeypatch.setattr("tools.iot_discovery._detect_device_type", lambda *_: "openbk")
    monkeypatch.setattr(
        "tools.iot_config._DeviceHttpSession",
        lambda base_url, **kwargs: _DeviceHttpSession(address, **kwargs),
    )
    worker_stopped = threading.Event()
    worker_receipts: list[dict[str, object]] = []

    def clear_startup_command(identifier: str, power: bool) -> str:
        try:
            result = _set_startup_command(
                identifier,
                "",
                hashlib.sha256(_OLD_COMMAND.encode()).hexdigest(),
                5,
                True,
            )
            worker_receipts.append(json.loads(result))
            return result
        finally:
            worker_stopped.set()

    runtime = OperationGate(
        Settings.for_mock(),
        MOCK_MANIFESTS,
        target_resolver=MockTargetResolver(),
    )
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 1000
    runtime.catalog["mock_set_power"]["concurrency"]["queue_limit"] = 0
    first = asyncio.create_task(
        runtime.invoke_async(
            "mock_set_power",
            _wrap(clear_startup_command),
            {"identifier": "Mock Light", "power": True},
            Principal("writer", frozenset({"devices:power:write"}), "test"),
        )
    )
    assert await asyncio.to_thread(openbk_server.preread_started.wait, 2)
    with pytest.raises(PolicyError, match="queue is full"):
        await runtime.invoke_async(
            "mock_set_power",
            lambda identifier, power: "must not dispatch",
            {"identifier": "Mock Light", "power": False},
            Principal("writer", frozenset({"devices:power:write"}), "test"),
        )
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(first, timeout=3)
    assert await asyncio.to_thread(worker_stopped.wait, 2)
    openbk_server.release_preread.set()
    receipt = worker_receipts[0]["error"]
    assert receipt["outcome"] == "REFUSED_NO_MUTATION"
    assert receipt["changed"] is False
    assert receipt["write_performed"] is False
    assert openbk_server.accepted_clear.is_set() is False


@pytest.mark.parametrize(
    ("response_mode", "expected_outcome"),
    [
        ("error", "MUTATION_OUTCOME_UNKNOWN"),
        ("close", "MUTATION_OUTCOME_UNKNOWN"),
        ("ok", "APPLIED_VERIFIED"),
        ("invalid_complete", "READBACK_MISMATCH"),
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
        5,
        True,
    )
    try:
        assert openbk_server.accepted_clear.wait(timeout=2)
        future.result(timeout=3)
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
        assert body["acknowledged"] is True
    if response_mode == "invalid_complete":
        assert body["acknowledged"] is False
        assert body["write_performed"] is True
    assert openbk_server.command == (_OLD_COMMAND if response_mode == "invalid_complete" else "")
