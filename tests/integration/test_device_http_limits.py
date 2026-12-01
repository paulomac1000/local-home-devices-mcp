from __future__ import annotations

import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tools.device_http_transport import DeviceConnectionError, _DeviceHttpSession

pytestmark = pytest.mark.integration


class _LimitServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.response_started = threading.Event()
        self.peer_closed = threading.Event()
        self.bytes_sent = 0
        super().__init__(("127.0.0.1", 0), _LimitHandler)


class _LimitHandler(BaseHTTPRequestHandler):
    server: _LimitServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        status = 500 if self.path.startswith("/error") else 200
        self.send_response(status)
        self.send_header("Content-Length", "1000")
        self.end_headers()
        self.server.response_started.set()
        if self.path in {"/large", "/error-large"}:
            self.wfile.write(b"x" * 1000)
            self.wfile.flush()
            self.server.bytes_sent = 1000
            return
        for _ in range(1000):
            try:
                self.wfile.write(b"x")
                self.wfile.flush()
                self.server.bytes_sent += 1
            except (BrokenPipeError, ConnectionResetError):
                self.server.peer_closed.set()
                return
            self.connection.settimeout(0.01)
            try:
                if not self.connection.recv(1):
                    self.server.peer_closed.set()
                    return
            except TimeoutError:
                pass
            threading.Event().wait(0.04)


@pytest.fixture
def server() -> Generator[_LimitServer]:
    instance = _LimitServer()
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield instance
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def test_trickling_body_obeys_total_request_deadline_and_closes_socket(
    server: _LimitServer,
) -> None:
    client = _DeviceHttpSession(
        f"http://127.0.0.1:{server.server_port}",
        default_timeout=1,
        max_request_seconds=0.2,
    )
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(client.get_form, "/trickle")
        assert server.response_started.wait(timeout=1)
        with pytest.raises(DeviceConnectionError, match="deadline") as error:
            result.result(timeout=1)
    elapsed = time.monotonic() - started
    assert error.value.request_dispatched
    assert elapsed < 0.8
    assert server.bytes_sent < 25
    assert server.peer_closed.wait(timeout=1)


def test_success_response_body_obeys_explicit_byte_cap(server: _LimitServer) -> None:
    client = _DeviceHttpSession(
        f"http://127.0.0.1:{server.server_port}",
        max_response_bytes=32,
    )

    with pytest.raises(DeviceConnectionError, match="response exceeds 32 bytes") as error:
        client.get_form("/large")

    assert error.value.request_dispatched


def test_error_response_body_obeys_explicit_byte_cap(server: _LimitServer) -> None:
    client = _DeviceHttpSession(
        f"http://127.0.0.1:{server.server_port}",
        max_response_bytes=32,
    )

    with pytest.raises(DeviceConnectionError, match="response exceeds 32 bytes") as error:
        client.get_form("/error-large")

    assert error.value.request_dispatched


def test_error_response_body_obeys_total_request_deadline(server: _LimitServer) -> None:
    client = _DeviceHttpSession(
        f"http://127.0.0.1:{server.server_port}",
        default_timeout=1,
        max_request_seconds=0.2,
    )
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(client.get_form, "/error-trickle")
        assert server.response_started.wait(timeout=1)
        with pytest.raises(DeviceConnectionError, match="deadline") as error:
            result.result(timeout=1)

    assert error.value.request_dispatched
    assert time.monotonic() - started < 0.8
