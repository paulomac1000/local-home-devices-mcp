from __future__ import annotations

import socketserver
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest

from docker_sidecar.contract import MonotonicDeadline


class _FragmentedDockerServer(socketserver.UnixStreamServer):
    allow_reuse_address = True

    fragments: ClassVar[tuple[bytes, ...]]
    interval_seconds: ClassVar[float]
    fragments_sent: ClassVar[int]
    release: ClassVar[threading.Event]


class _FragmentedDockerHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        request = bytearray()
        while b"\r\n\r\n" not in request:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            request.extend(chunk)

        for fragment in self.server.fragments:
            try:
                self.request.sendall(fragment)
            except OSError:
                return
            self.server.fragments_sent += 1
            self.server.release.wait(self.server.interval_seconds)


def _request_fragmented_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fragments: tuple[bytes, ...],
    interval_seconds: float,
    timeout: float,
) -> tuple[float, int]:
    from docker_sidecar.engine import DockerEngineClient

    socket_path = tmp_path / "docker.sock"
    _FragmentedDockerServer.fragments = fragments
    _FragmentedDockerServer.interval_seconds = interval_seconds
    _FragmentedDockerServer.fragments_sent = 0
    _FragmentedDockerServer.release = threading.Event()
    server = _FragmentedDockerServer(str(socket_path), _FragmentedDockerHandler)
    server.timeout = 1.0
    server.fragments_sent = 0
    worker = threading.Thread(target=server.handle_request)
    worker.start()
    monkeypatch.setenv("DOCKER_ENGINE_SOCKET", str(socket_path))

    started = time.monotonic()
    try:
        DockerEngineClient()._request(
            "GET",
            "/v1.41/containers/hikvision-doorbell/json",
            deadline=MonotonicDeadline(started + timeout),
        )
    except TimeoutError:
        elapsed = time.monotonic() - started
    else:
        pytest.fail("fragmented Docker response should exceed the absolute deadline")
    finally:
        _FragmentedDockerServer.release.set()
        server.server_close()
        worker.join(timeout=1)

    assert not worker.is_alive()
    return elapsed, server.fragments_sent


def test_total_deadline_bounds_fragmented_response_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed, fragments_sent = _request_fragmented_response(
        tmp_path,
        monkeypatch,
        (
            b"HTTP/1.1 200 OK\r\n",
            b"Content-Length: 4\r\n",
            b"X-Trace: first\r\n",
            b"X-Trace: second\r\n",
            b"X-Trace: third\r\n",
            b"X-Trace: fourth\r\n",
            b"X-Trace: fifth\r\n",
            b"\r\n",
            b"body",
        ),
        interval_seconds=0.05,
        timeout=0.15,
    )

    assert fragments_sent >= 2
    assert elapsed < 0.23


def test_total_deadline_bounds_fragmented_response_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed, fragments_sent = _request_fragmented_response(
        tmp_path,
        monkeypatch,
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n",
            b"a",
            b"b",
            b"c",
            b"d",
            b"e",
            b"f",
            b"g",
            b"h",
        ),
        interval_seconds=0.05,
        timeout=0.15,
    )

    assert fragments_sent >= 2
    assert elapsed < 0.23


def test_total_deadline_bounds_gradually_fragmented_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbody"
    fragments = tuple(bytes((byte,)) for byte in response)
    elapsed, fragments_sent = _request_fragmented_response(
        tmp_path,
        monkeypatch,
        fragments,
        interval_seconds=0.01,
        timeout=0.12,
    )

    assert fragments_sent >= 2
    assert elapsed < 0.22
