"""Leaf invocation primitives shared by the sidecar client and the Docker engine.

This module carries no local imports on purpose: both the in-container Docker
Engine client and the private-IPC client on the MCP side apply the same absolute
monotonic deadline to socket I/O, and neither may reach the other's module graph
to do it.
"""

from __future__ import annotations

import http.client
import io
import select
import socket
import time
from collections.abc import Buffer, Callable
from typing import NewType

MonotonicDeadline = NewType("MonotonicDeadline", float)


def remaining_seconds(deadline: MonotonicDeadline) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Docker sidecar invocation deadline expired")
    return remaining


class _DeadlineSocketReader(io.RawIOBase):
    """Read nonblocking socket data against the owning invocation deadline."""

    def __init__(self, connection: _DeadlineSocket) -> None:
        self._connection = connection

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer) -> int:
        return self._connection.receive_into(memoryview(buffer))

    def close(self) -> None:
        try:
            self._connection.close()
        finally:
            super().close()


class _DeadlineSocket:
    """Apply one absolute monotonic deadline to HTTP socket I/O."""

    def __init__(
        self,
        sock: socket.socket,
        deadline: MonotonicDeadline,
        cancellation_check: Callable[[], bool] | None,
    ) -> None:
        self._socket = sock
        self._deadline = deadline
        self._cancellation_check = cancellation_check

    def _remaining(self) -> float:
        if self._cancellation_check is not None and self._cancellation_check():
            raise TimeoutError("Docker socket operation was cancelled")
        return remaining_seconds(self._deadline)

    def sendall(self, data: bytes | bytearray | memoryview) -> None:
        remaining_data = memoryview(data)
        while remaining_data:
            self._remaining()
            _, writable, _ = select.select([], [self._socket], [], self._remaining())
            if not writable:
                raise TimeoutError("Docker socket write exceeded the invocation deadline")
            try:
                sent = self._socket.send(remaining_data)
            except BlockingIOError:
                continue
            if sent == 0:
                raise BrokenPipeError("Docker socket closed during request write")
            remaining_data = remaining_data[sent:]
        self._remaining()

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("deadline socket only supports binary response reads")
        reader_socket = self._socket.dup()
        reader_socket.setblocking(False)
        reader_connection = _DeadlineSocket(
            reader_socket,
            self._deadline,
            self._cancellation_check,
        )
        return io.BufferedReader(_DeadlineSocketReader(reader_connection))

    def receive_into(self, buffer: memoryview) -> int:
        while True:
            readable, _, _ = select.select([self._socket], [], [], self._remaining())
            if not readable:
                raise TimeoutError("Docker socket read exceeded the invocation deadline")
            try:
                received = self._socket.recv_into(buffer, len(buffer))
            except BlockingIOError:
                continue
            self._remaining()
            return received

    def close(self) -> None:
        self._socket.close()

    def fileno(self) -> int:
        return self._socket.fileno()


class UnixHTTPConnection(http.client.HTTPConnection):
    """Connect an HTTP request to a Unix socket under one invocation deadline."""

    def __init__(
        self,
        socket_path: str,
        *,
        deadline: MonotonicDeadline,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__("docker-engine", timeout=None)
        self._socket_path = socket_path
        self._deadline = deadline
        self._cancellation_check = cancellation_check

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if self._cancellation_check is not None and self._cancellation_check():
                raise TimeoutError("Docker socket connection was cancelled")
            sock.settimeout(remaining_seconds(self._deadline))
            sock.connect(self._socket_path)
            remaining_seconds(self._deadline)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self.sock = _DeadlineSocket(sock, self._deadline, self._cancellation_check)
