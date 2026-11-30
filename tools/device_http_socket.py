from __future__ import annotations

import errno
import http.client
import ipaddress
import select
import socket
import ssl
import threading
import time
import urllib.parse


class DeviceConnectionError(Exception):
    def __init__(self, message: str, *, request_dispatched: bool = False) -> None:
        super().__init__(message)
        self.request_dispatched = request_dispatched


class DirectHttpSocket:
    def __init__(self, cancel_event: threading.Event | None) -> None:
        self._cancel_event = cancel_event

    def check(self, deadline: float | None, request_dispatched: bool = False) -> None:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise DeviceConnectionError(
                "device HTTP operation cancelled", request_dispatched=request_dispatched
            )
        if deadline is not None and time.monotonic() >= deadline:
            raise DeviceConnectionError(
                "device HTTP deadline exceeded",
                request_dispatched=request_dispatched,
            )

    def connect(
        self,
        url: str,
        request_timeout: float,
        operation_deadline: float | None,
    ) -> tuple[http.client.HTTPConnection, socket.socket]:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise DeviceConnectionError("device URL must use direct HTTP(S)")
        if parsed.username is not None or parsed.password is not None:
            raise DeviceConnectionError("device URL must not contain credentials")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError as exc:
            raise DeviceConnectionError("device URL must contain a literal IP address") from exc
        connection_type = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        self.check(operation_deadline)
        connection = connection_type(parsed.hostname, parsed.port, timeout=request_timeout)
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        device_socket = socket.socket(family, socket.SOCK_STREAM)
        connection.sock = device_socket
        handed_to_request = False
        try:
            device_socket.setblocking(False)
            default_port = 443 if parsed.scheme == "https" else 80
            self._connect_socket(
                device_socket,
                (parsed.hostname, parsed.port or default_port),
                request_timeout,
                operation_deadline,
            )
            if parsed.scheme == "https":
                tls_socket = ssl.create_default_context().wrap_socket(
                    device_socket,
                    server_hostname=parsed.hostname,
                    do_handshake_on_connect=False,
                )
                connection.sock = tls_socket
                self._handshake_tls(tls_socket, request_timeout, operation_deadline)
                handed_to_request = True
                return connection, tls_socket
            device_socket.settimeout(self._socket_timeout(request_timeout, operation_deadline))
            handed_to_request = True
            return connection, device_socket
        finally:
            if not handed_to_request:
                connection.close()

    def connect_probe(
        self,
        host: str,
        port: int,
        request_timeout: float,
        operation_deadline: float | None,
    ) -> None:
        """Connect to one TCP probe target under both request and invocation limits."""
        address = ipaddress.ip_address(host)
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        device_socket = socket.socket(family, socket.SOCK_STREAM)
        device_socket.setblocking(False)
        try:
            self._connect_socket(
                device_socket,
                (host, port),
                request_timeout,
                operation_deadline,
            )
        finally:
            device_socket.close()

    def _socket_timeout(self, request_timeout: float, operation_deadline: float | None) -> float:
        timeout = request_timeout
        if operation_deadline is not None:
            timeout = min(timeout, operation_deadline - time.monotonic())
        if timeout <= 0:
            self.check(operation_deadline)
            raise DeviceConnectionError("device HTTP request timed out")
        return timeout

    def _connect_socket(
        self,
        device_socket: socket.socket,
        address: tuple[str, int],
        request_timeout: float,
        operation_deadline: float | None,
    ) -> None:
        connect_deadline = time.monotonic() + request_timeout
        error = device_socket.connect_ex(address)
        pending_errors = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR}
        if error != 0 and error not in pending_errors:
            raise OSError(error, "device connection failed")
        while error:
            self.check(operation_deadline)
            deadline = connect_deadline
            if operation_deadline is not None:
                deadline = min(deadline, operation_deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.check(operation_deadline)
                raise DeviceConnectionError("device connection timed out")
            _readable, writable, exceptional = select.select(
                [], [device_socket], [device_socket], max(0.0, min(remaining, 0.05))
            )
            if exceptional:
                error = device_socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                raise OSError(error, "device connection failed")
            if writable:
                error = device_socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, "device connection failed")
                break
        self.check(operation_deadline)
        device_socket.settimeout(self._socket_timeout(request_timeout, operation_deadline))

    def _handshake_tls(
        self,
        tls_socket: ssl.SSLSocket,
        request_timeout: float,
        operation_deadline: float | None,
    ) -> None:
        handshake_deadline = time.monotonic() + request_timeout
        while True:
            self.check(operation_deadline)
            try:
                tls_socket.do_handshake()
                self.check(operation_deadline)
                tls_socket.settimeout(self._socket_timeout(request_timeout, operation_deadline))
                return
            except ssl.SSLWantReadError as exc:
                remaining = (
                    min(
                        handshake_deadline,
                        operation_deadline
                        if operation_deadline is not None
                        else handshake_deadline,
                    )
                    - time.monotonic()
                )
                if remaining <= 0:
                    self.check(operation_deadline)
                    raise DeviceConnectionError("TLS handshake timed out") from exc
                select.select([tls_socket], [], [], min(remaining, 0.05))
            except ssl.SSLWantWriteError as exc:
                remaining = (
                    min(
                        handshake_deadline,
                        operation_deadline
                        if operation_deadline is not None
                        else handshake_deadline,
                    )
                    - time.monotonic()
                )
                if remaining <= 0:
                    self.check(operation_deadline)
                    raise DeviceConnectionError("TLS handshake timed out") from exc
                select.select([], [tls_socket], [], min(remaining, 0.05))
