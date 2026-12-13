"""Direct-IP HTTP transport with bounded request and invocation ownership."""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any

from tools.device_http_socket import DeviceConnectionError, DirectHttpSocket

__all__ = ["DeviceConnectionError", "_DeviceHttpSession"]

_RESPONSE_READ_CHUNK_BYTES = 64 * 1024


class _DeviceHttpSession:
    """Direct-IP client separating inactivity limits from operation deadlines."""

    def __init__(
        self,
        base_url: str,
        default_timeout: float = 10,
        max_retries: int = 1,
        *,
        operation_deadline: float | None = None,
        cancel_event: threading.Event | None = None,
        max_request_seconds: float = 30.0,
        max_response_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        if max_request_seconds <= 0 or max_response_bytes <= 0:
            raise DeviceConnectionError("device HTTP request limits must be positive")
        self._base_url: str = base_url.rstrip("/")
        self._default_timeout: float = default_timeout
        self._operation_deadline = operation_deadline
        self._cancel_event = cancel_event
        self._max_retries = max_retries
        self._max_request_seconds = max_request_seconds
        self._max_response_bytes = max_response_bytes
        self._socket_transport = DirectHttpSocket(cancel_event)

    def _resolve_timeout(self, timeout: float | None) -> float:
        return timeout if timeout is not None else self._default_timeout

    def _request_budget(self, timeout: float | None) -> float:
        requested = self._resolve_timeout(timeout)
        if requested <= 0:
            raise DeviceConnectionError("device HTTP request timeout must be positive")
        self._check_operation(self._operation_deadline)
        return requested

    def _check_operation(
        self,
        deadline: float | None,
        request_dispatched: bool = False,
    ) -> None:
        self._socket_transport.check(deadline, request_dispatched)

    def _url(self, path: str, params: dict[str, Any] | None) -> str:
        url = f"{self._base_url}{path}"
        if params:
            separator = "&" if "?" in url else "?"
            url += separator + urllib.parse.urlencode(params)
        return url

    def _request(
        self,
        path: str,
        params: dict[str, Any] | None,
        timeout: float | None,
        *,
        allow_redirects: bool,
        mutating: bool = False,
        allow_error_status: bool = False,
    ) -> tuple[int, bytes, bool]:
        request_timeout = self._request_budget(timeout)
        deadline = time.monotonic() + self._max_request_seconds
        if self._operation_deadline is not None:
            deadline = min(deadline, self._operation_deadline)
        url = self._url(path, params)
        redirects = 0
        retries = 0
        request_dispatched = False
        while True:
            self._check_operation(deadline)
            parsed = urllib.parse.urlsplit(url)
            if parsed.hostname is None:
                raise DeviceConnectionError("device URL must contain an IP address")
            connection: http.client.HTTPConnection | None = None
            socket_holder: list[socket.socket | None] = [None]
            stop_watcher = threading.Event()

            def interrupt_pending_io(
                stop_event: threading.Event = stop_watcher,
                pending_socket: list[socket.socket | None] = socket_holder,
            ) -> None:
                while not stop_event.is_set():
                    if self._cancel_event is not None and self._cancel_event.is_set():
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    stop_event.wait(min(remaining, 0.01))
                pending_connection = pending_socket[0]
                if not stop_event.is_set() and pending_connection is not None:
                    with contextlib.suppress(OSError):
                        pending_connection.shutdown(socket.SHUT_RDWR)

            watcher = threading.Thread(target=interrupt_pending_io, daemon=True)
            watcher.start()
            try:
                self._check_operation(deadline, request_dispatched)
                connection, active_socket = self._socket_transport.connect(
                    url,
                    request_timeout,
                    deadline,
                )
                socket_holder[0] = active_socket
                parsed = urllib.parse.urlsplit(url)
                self._check_operation(deadline, request_dispatched)
                request_path = urllib.parse.urlunsplit(
                    ("", "", parsed.path or "/", parsed.query, "")
                )
                if mutating:
                    from local_home_devices_mcp.policy import current_context

                    invocation = current_context()
                    if invocation is not None:
                        # Establish tracking under the dispatch lock BEFORE
                        # any write: a timeout/cancellation that fires before
                        # the request is written is then provably
                        # PRE-dispatch (DEADLINE_EXCEEDED), while a timeout
                        # after dispatch stays UNKNOWN_OUTCOME.
                        with invocation.dispatch_lock:
                            self._check_operation(deadline, request_dispatched)
                            invocation.mutation_dispatch_tracked = True
                    else:
                        self._check_operation(deadline, request_dispatched)
                else:
                    request_dispatched = True
                if mutating:
                    # Mark the dispatch at the write boundary, not with the
                    # tracking flag: between these points the operation is
                    # provably not dispatched. The cancellation/deadline
                    # check is repeated INSIDE this final critical section
                    # (review thread PRRT_kwDOSSqfeM7DXjBI): a cancellation
                    # that landed between the tracking lock and this lock
                    # must abort before any physical mutation is sent.
                    if invocation is not None:
                        with invocation.dispatch_lock:
                            self._check_operation(deadline, request_dispatched)
                            invocation.mutation_dispatched = True
                            request_dispatched = True
                    else:
                        self._check_operation(deadline, request_dispatched)
                        request_dispatched = True
                connection.request("GET", request_path)
                response = connection.getresponse()
                status = response.status
                if 300 <= status < 400:
                    if not allow_redirects:
                        raise DeviceConnectionError(
                            f"REDIRECT_REFUSED: device answered HTTP {status}",
                            request_dispatched=request_dispatched,
                        )
                    if redirects >= 5:
                        raise DeviceConnectionError(
                            "device exceeded the redirect limit",
                            request_dispatched=request_dispatched,
                        )
                    location = response.getheader("Location")
                    if not location:
                        raise DeviceConnectionError(
                            "device returned a redirect without a Location",
                            request_dispatched=request_dispatched,
                        )
                    try:
                        redirected = urllib.parse.urljoin(url, location)
                        target = urllib.parse.urlsplit(redirected)
                        target_origin = (target.scheme, target.hostname, target.port)
                    except ValueError as exc:
                        # A malformed Location (e.g. an invalid port) is a
                        # typed transport failure, never an unhandled error
                        # that aborts unrelated discovery work (F06).
                        raise DeviceConnectionError(
                            f"device redirect target is malformed: {exc}",
                            request_dispatched=request_dispatched,
                        ) from exc
                    if target_origin != (
                        parsed.scheme,
                        parsed.hostname,
                        parsed.port,
                    ):
                        raise DeviceConnectionError(
                            "device redirect changed its origin",
                            request_dispatched=request_dispatched,
                        )
                    url = redirected
                    redirects += 1
                    continue
                body = bytearray()
                while len(body) <= self._max_response_bytes:
                    self._check_operation(deadline, request_dispatched)
                    chunk = response.read(
                        min(_RESPONSE_READ_CHUNK_BYTES, self._max_response_bytes - len(body) + 1)
                    )
                    if not chunk:
                        break
                    if len(body) + len(chunk) > self._max_response_bytes:
                        raise DeviceConnectionError(
                            f"device HTTP response exceeds {self._max_response_bytes} bytes",
                            request_dispatched=request_dispatched,
                        )
                    body.extend(chunk)
                if response.length is not None and response.length > 0:
                    raise DeviceConnectionError(
                        "device HTTP response body ended prematurely",
                        request_dispatched=request_dispatched,
                    )
                self._check_operation(deadline, request_dispatched)
                if status >= 400 and not allow_error_status:
                    raise DeviceConnectionError(
                        f"HTTP {status}: {body[:100].decode('utf-8', errors='replace')}",
                        request_dispatched=request_dispatched,
                    )
                return status, bytes(body), request_dispatched
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                self._check_operation(deadline, request_dispatched)
                if not request_dispatched and not mutating and retries < self._max_retries:
                    retries += 1
                    continue
                message = (
                    "device HTTP request timed out"
                    if isinstance(exc, TimeoutError)
                    else f"device HTTP request failed: {type(exc).__name__}"
                )
                raise DeviceConnectionError(
                    message,
                    request_dispatched=request_dispatched,
                ) from exc
            finally:
                stop_watcher.set()
                watcher.join(timeout=1)
                if connection is not None:
                    connection.close()

    def get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int | None = None,
        allow_redirects: bool = True,
        *,
        mutating: bool = False,
    ) -> Any:
        """GET a JSON endpoint; classify by effect via the mutating flag.

        A decoding failure after the request reached the device preserves the
        dispatch flag so callers cannot certify a mutation as not performed
        (CR-01). Mutating calls pass ``mutating=True`` so the policy dispatch
        lock, ``mutation_dispatched`` tracking and unknown-outcome semantics
        participate.
        """
        _status, body, dispatched = self._request(
            path,
            params,
            timeout,
            allow_redirects=allow_redirects,
            mutating=mutating,
        )
        try:
            return json.loads(body)
        except ValueError as exc:
            raise DeviceConnectionError(
                f"Invalid JSON response from device: {exc}",
                request_dispatched=dispatched,
            ) from exc

    def get_form(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int | None = None,
        allow_redirects: bool = True,
        *,
        mutating: bool = False,
    ) -> str:
        """GET a form-encoded endpoint; mutating calls opt in explicitly.

        Effect-based classification replaces URL sniffing (CR-01): callers
        that change device state pass ``mutating=True``.
        """
        _status, body, _dispatched = self._request(
            path,
            params,
            timeout,
            allow_redirects=allow_redirects,
            mutating=mutating,
        )
        return body.decode("utf-8", errors="replace")

    def get_text(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int | None = None,
        allow_redirects: bool = True,
    ) -> tuple[int, str]:
        status, body, _dispatched = self._request(
            path,
            params,
            timeout,
            allow_redirects=allow_redirects,
            allow_error_status=True,
        )
        return status, body.decode("utf-8", errors="replace")
