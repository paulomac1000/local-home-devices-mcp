from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue

import pytest

from tools.device_http_transport import DeviceConnectionError, _DeviceHttpSession

pytestmark = pytest.mark.integration


class _Server(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.requests = 0
        self.response_gates: Queue[threading.Event] = Queue()
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self.server.requests += 1
        if self.path == "/read-redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.server.started.set()
            self.server.release.wait(timeout=10)
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.server.started.set()
            self.server.release.wait(timeout=10)
            return
        if self.path == "/stall":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"1\r\nx\r\n")
            self.wfile.flush()
            self.server.started.set()
            self.server.release.wait(timeout=10)
            return
        if self.path == "/headers":
            self.server.started.set()
            self.server.release.wait(timeout=10)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            try:
                self.wfile.write(b"ok")
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        if self.path == "/error-body":
            self.send_response(500)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"1\r\nx\r\n")
            self.wfile.flush()
            self.server.started.set()
            self.server.release.wait(timeout=10)
            return
        if self.path == "/sequence":
            response_gate = threading.Event()
            self.server.response_gates.put(response_gate)
            response_gate.wait(timeout=10)
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


@pytest.fixture
def server() -> _Server:
    instance = _Server()
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield instance
    finally:
        instance.release.set()
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def _session(server: _Server, **kwargs: object) -> _DeviceHttpSession:
    return _DeviceHttpSession(f"http://127.0.0.1:{server.server_port}", **kwargs)


def test_write_redirect_does_not_wait_for_or_drain_body(server: _Server) -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(
            _session(server, default_timeout=1).get_form,
            "/redirect",
            None,
            None,
            False,
        )
        assert server.started.wait(timeout=2)
        with pytest.raises(DeviceConnectionError, match="REDIRECT_REFUSED"):
            result.result(timeout=1)


def test_read_redirect_reuses_remaining_operation_budget(server: _Server) -> None:
    client = _session(
        server,
        default_timeout=2,
        operation_deadline=time.monotonic() + 2,
    )
    assert client.get_form("/read-redirect") == "ok"
    assert server.requests == 2


def test_cancellation_interrupts_a_stalled_body(server: _Server) -> None:
    cancellation = threading.Event()
    client = _session(server, default_timeout=5, cancel_event=cancellation)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(client.get_form, "/stall")
        assert server.started.wait(timeout=2)
        cancellation.set()
        with pytest.raises(DeviceConnectionError, match="cancel"):
            result.result(timeout=2)


def test_request_timeout_interrupts_pending_response_headers(server: _Server) -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(_session(server, default_timeout=1).get_form, "/headers")
        assert server.started.wait(timeout=2)
        with pytest.raises(DeviceConnectionError, match="timed out"):
            result.result(timeout=3)


def test_error_body_respects_per_request_timeout(server: _Server) -> None:
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(_session(server, default_timeout=1).get_form, "/error-body")
        assert server.started.wait(timeout=2)
        with pytest.raises(DeviceConnectionError, match="timed out"):
            result.result(timeout=3)


def test_connect_wait_is_cancelled_while_nonblocking_connect_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from errno import EINPROGRESS

    started = threading.Event()
    release_select = threading.Event()
    cancellation = threading.Event()

    class PendingSocket:
        def connect_ex(self, address: tuple[str, int]) -> int:
            return EINPROGRESS

        def setblocking(self, enabled: bool) -> None:
            return

        def settimeout(self, timeout: float) -> None:
            return

    def wait_for_connect(readable, writable, exceptional, timeout):
        started.set()
        release_select.wait(timeout=timeout)
        return [], [], []

    monkeypatch.setattr("tools.device_http_socket.select.select", wait_for_connect)
    client = _DeviceHttpSession("http://192.0.2.1", cancel_event=cancellation)
    device_socket = PendingSocket()
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(
            client._socket_transport._connect_socket,
            device_socket,
            ("192.0.2.1", 80),
            5,
            None,
        )
        assert started.wait(timeout=2)
        cancellation.set()
        release_select.set()
        with pytest.raises(DeviceConnectionError, match="cancelled"):
            result.result(timeout=2)


def test_slow_requests_have_independent_budgets(server: _Server) -> None:
    client = _session(server, default_timeout=1.5)
    timers: list[threading.Timer] = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(lambda: [client.get_form("/sequence") for _ in range(3)])
        for _ in range(3):
            gate = server.response_gates.get(timeout=2)
            timer = threading.Timer(0.65, gate.set)
            timers.append(timer)
            timer.start()
        assert result.result(timeout=5) == ["ok", "ok", "ok"]
    for timer in timers:
        timer.join(timeout=1)
    assert server.requests == 3


def test_explicit_operation_deadline_caps_a_slow_request(server: _Server) -> None:
    client = _session(
        server,
        default_timeout=5,
        operation_deadline=time.monotonic() + 1,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(client.get_form, "/stall")
        assert server.started.wait(timeout=2)
        with pytest.raises(DeviceConnectionError, match="deadline"):
            result.result(timeout=3)


def test_expired_operation_deadline_prevents_request_dispatch(server: _Server) -> None:
    with pytest.raises(DeviceConnectionError, match="deadline"):
        _session(server, default_timeout=1, operation_deadline=0).get_form("/ok")
    assert server.requests == 0


def test_cancelled_operation_is_refused_before_dispatch(server: _Server) -> None:
    cancellation = threading.Event()
    cancellation.set()
    with pytest.raises(DeviceConnectionError, match="cancelled"):
        _session(server, default_timeout=1, cancel_event=cancellation).get_form("/ok")
    assert server.requests == 0


def test_direct_http_does_not_use_environment_proxy_or_netrc(
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NETRC", "/does/not/exist")
    client = _session(server, default_timeout=1)
    assert client.get_form("/ok") == "ok"
