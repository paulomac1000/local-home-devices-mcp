"""RED regressions for CR-01: mutation dispatch status must survive JSON decoding.

The canonical contract: a `DeviceConnectionError.request_dispatched` flag must
reflect whether the device may have received the request. A malformed or empty
JSON reply after a request reached the device is an AMBIGUOUS mutation, never a
pre-dispatch refusal.

Also pins the effect-based classification: mutating JSON/form operations must
pass `mutating=True` into `_request()` so the policy dispatch lock,
`mutation_dispatched` tracking and unknown-outcome semantics participate.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from tools.device_http_transport import DeviceConnectionError, _DeviceHttpSession

pytestmark = pytest.mark.unit


def _session() -> _DeviceHttpSession:
    return _DeviceHttpSession("http://192.168.1.100", default_timeout=5, max_retries=0)


class TestJsonDispatchFlagPreservation:
    """CR-01: decoding failures must not fabricate a pre-dispatch refusal."""

    def test_empty_body_after_dispatch_preserves_flag(self):
        session = _session()
        with (
            patch.object(session, "_request", return_value=(200, b"", True)),
            pytest.raises(DeviceConnectionError) as excinfo,
        ):
            session.get_json("/cm?cmnd=SetChannel%20207%201", allow_redirects=False)
        assert excinfo.value.request_dispatched is True

    def test_malformed_body_after_dispatch_preserves_flag(self):
        session = _session()
        with (
            patch.object(session, "_request", return_value=(200, b"{not json", True)),
            pytest.raises(DeviceConnectionError) as excinfo,
        ):
            session.get_json("/cm?cmnd=Restart%201", allow_redirects=False)
        assert excinfo.value.request_dispatched is True

    def test_malformed_body_before_dispatch_keeps_flag_false(self):
        session = _session()
        with (
            patch.object(session, "_request", return_value=(200, b"{not json", False)),
            pytest.raises(DeviceConnectionError) as excinfo,
        ):
            session.get_json("/cm?cmnd=SetChannel%20207%201", allow_redirects=False)
        assert excinfo.value.request_dispatched is False

    def test_redirect_refusal_after_dispatch_preserves_flag_via_request(self):
        """_request already carries the flag; get_json must not lose it."""
        session = _session()
        with (
            patch.object(
                session,
                "_request",
                side_effect=DeviceConnectionError("REDIRECT_REFUSED", request_dispatched=True),
            ),
            pytest.raises(DeviceConnectionError) as excinfo,
        ):
            session.get_json("/cm?cmnd=Restart%201", allow_redirects=False)
        assert excinfo.value.request_dispatched is True


class TestEffectBasedMutatingClassification:
    """CR-01: mutating JSON/form calls must pass mutating=True into _request."""

    def test_get_json_forwards_mutating_flag(self):
        session = _session()
        with patch.object(session, "_request", return_value=(200, b"1", True)) as req:
            session.get_json("/cm?cmnd=SetChannel%20207%201", allow_redirects=False, mutating=True)
        assert req.call_args.kwargs["mutating"] is True

    def test_get_json_default_is_non_mutating(self):
        session = _session()
        with patch.object(session, "_request", return_value=(200, b"{}", True)) as req:
            session.get_json("/api/info")
        assert req.call_args.kwargs.get("mutating", False) is False

    def test_get_form_forwards_mutating_flag(self):
        session = _session()
        with patch.object(session, "_request", return_value=(200, b"OK", True)) as req:
            session.get_form("/startup_command", allow_redirects=False, mutating=True)
        assert req.call_args.kwargs["mutating"] is True

    def test_get_form_no_longer_sniffs_url(self):
        """Effect classification replaces the startup_cmd path heuristic."""
        session = _session()
        with patch.object(session, "_request", return_value=(200, b"OK", True)) as req:
            session.get_form("/startup_command?startup_cmd=1", allow_redirects=False)
        assert req.call_args.kwargs.get("mutating", False) is False


class TestMutationDispatchedContextTracking:
    """CR-01: mutating transport calls set invocation.mutation_dispatched."""

    def test_mutating_json_sets_context_dispatch_flag(self):
        """Real loopback HTTP: a mutating GET marks invocation.mutation_dispatched."""
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from local_home_devices_mcp.config import Settings
        from local_home_devices_mcp.policy import InvocationContext, Principal, _current_context

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b"1"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        context = InvocationContext(
            principal=Principal("inv", frozenset({"devices:read"}), "test"),
            request_id="req_dispatch",
            deadline=time.monotonic() + 30,
            settings=Settings.for_mock(),
            operation_kind="write",
            target=None,
        )
        token = _current_context.set(context)
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}", default_timeout=5, max_retries=0
            )
            assert session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True) == 1
            assert context.mutation_dispatched is True
        finally:
            _current_context.reset(token)
            server.shutdown()


class TestFlashvarsAndRestartClassification:
    """CR-01 end-to-end at the adapter: malformed reply after dispatch is unknown."""

    def _call_flashvars(self, error: DeviceConnectionError):
        from tools.iot_config import _set_flashvars_channel

        with (
            patch("tools.iot_config._resolve_or_fail", return_value="192.168.1.100"),
            patch("tools.iot_discovery._detect_device_type", return_value="openbk"),
            patch("tools.iot_config._DeviceHttpSession") as session_cls,
        ):
            session = MagicMock()
            session.get_json.side_effect = [7, error]
            session_cls.return_value = session
            result = _set_flashvars_channel("192.168.1.100", 207, 1, expected_current_value=7)
            return json.loads(result)

    def test_malformed_json_after_dispatch_is_unknown_not_refused(self):
        data = self._call_flashvars(
            DeviceConnectionError(
                "Invalid JSON response from device: Expecting value",
                request_dispatched=True,
            )
        )
        assert data["success"] is False
        assert data["error"]["outcome"] == "MUTATION_OUTCOME_UNKNOWN"
        assert data["error"]["write_performed"] is True


class TestTransportDispatchEdgeCases:
    """CR-01: partial dispatch, cancellation and deadline after dispatch."""

    def _serve(self, handler_body):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                handler_body(self)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, server.server_address[1]

    def test_partial_body_after_dispatch_is_ambiguous(self):
        """Headers then truncated body: request reached the device."""

        def body(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b'{"partial":')
            handler.wfile.flush()
            handler.close_connection = True

        server, port = self._serve(body)
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}", default_timeout=5, max_retries=0
            )
            with pytest.raises(DeviceConnectionError) as excinfo:
                session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True)
            assert excinfo.value.request_dispatched is True
        finally:
            server.shutdown()

    def test_cancellation_during_read_is_ambiguous_not_refused(self):
        """Cancellation after dispatch must not look like a clean refusal."""
        import threading

        release = threading.Event()

        def body(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "30")
            handler.end_headers()
            handler.wfile.flush()
            release.wait(timeout=5)

        server, port = self._serve(body)
        cancel = threading.Event()
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}",
                default_timeout=5,
                max_retries=0,
                cancel_event=cancel,
            )
            # Cancel shortly after the request is in flight.
            threading.Timer(0.2, cancel.set).start()
            with pytest.raises(DeviceConnectionError) as excinfo:
                session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True)
            assert excinfo.value.request_dispatched is True
        finally:
            release.set()
            server.shutdown()

    def test_deadline_expiry_after_dispatch_is_ambiguous(self):
        """An operation deadline that expires mid-read keeps the dispatch flag."""
        import threading
        import time

        release = threading.Event()

        def body(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "30")
            handler.end_headers()
            handler.wfile.flush()
            release.wait(timeout=5)

        server, port = self._serve(body)
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}",
                default_timeout=0.4,
                max_retries=0,
                operation_deadline=time.monotonic() + 0.8,
            )
            with pytest.raises(DeviceConnectionError) as excinfo:
                session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True)
            assert excinfo.value.request_dispatched is True
        finally:
            release.set()
            server.shutdown()
