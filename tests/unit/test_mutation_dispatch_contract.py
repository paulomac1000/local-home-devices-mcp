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
from typing import ClassVar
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
            assert context.mutation_dispatch_tracked is True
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
        """Deterministic: cancel only after the request reached the handler."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        arrived = threading.Event()
        release = threading.Event()

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                arrived.set()
                self.send_response(200)
                self.send_header("Content-Length", "30")
                self.end_headers()
                self.wfile.flush()
                release.wait(timeout=10)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        cancel = threading.Event()
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}",
                default_timeout=10,
                max_retries=0,
                cancel_event=cancel,
            )
            errors: list[DeviceConnectionError] = []

            def run():
                try:
                    session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True)
                except DeviceConnectionError as exc:
                    errors.append(exc)

            worker = threading.Thread(target=run)
            worker.start()
            assert arrived.wait(timeout=10), "request never reached the device"
            cancel.set()
            release.set()
            worker.join(timeout=10)
            assert not worker.is_alive()
            assert errors, "expected a transport failure"
            assert errors[0].request_dispatched is True
        finally:
            release.set()
            server.shutdown()

    def test_cancellation_between_lock_boundaries_never_dispatches(self):
        """F01: cancel between tracking and dispatch aborts before sending."""
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from local_home_devices_mcp.config import Settings
        from local_home_devices_mcp.policy import (
            InvocationContext,
            Principal,
            _current_context,
        )

        hits: list[str] = []

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(b"1")

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        cancel = threading.Event()
        context = InvocationContext(
            principal=Principal("inv", frozenset({"devices:read"}), "test"),
            request_id="req_race",
            deadline=time.monotonic() + 30,
            settings=Settings.for_mock(),
            operation_kind="write",
            target=None,
        )
        token = _current_context.set(context)
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}",
                default_timeout=5,
                max_retries=0,
                cancel_event=cancel,
            )
            original = session._check_operation

            def hook(deadline, request_dispatched=False):
                # The first check observed after tracking is established but
                # before dispatch is marked is exactly the unprotected window
                # the final-lock recheck must close: land the cancellation
                # there, before the check runs.
                if (
                    context.mutation_dispatch_tracked
                    and not context.mutation_dispatched
                    and not cancel.is_set()
                ):
                    cancel.set()
                return original(deadline, request_dispatched)

            session._check_operation = hook  # type: ignore[method-assign]
            with pytest.raises(DeviceConnectionError) as excinfo:
                session.get_json("/cm?cmnd=SetChannel%20207%201", mutating=True)
            assert excinfo.value.request_dispatched is False
            assert context.mutation_dispatched is False
            assert hits == [], f"mutation was sent after cancellation: {hits}"
        finally:
            _current_context.reset(token)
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


class TestMutatingCallSiteDriftGuard:
    """CR-01 drift guard: every mutating transport call site stays effect-classified.

    The URL-sniffing heuristic that previously covered the startup write is
    gone; this contract pins the explicit classification so a new mutating
    call site cannot silently regress to pre-dispatch semantics.
    """

    MUTATING_CALLS: ClassVar[dict[tuple[str, str], int]] = {
        ("_set_flags", "url_path"): 2,
        ("_set_name", "url_path"): 1,
        ("_configure_mqtt", "url_path"): 1,
        ("_set_gpio", "url_path"): 1,
        ("_execute_command", "url_path"): 1,
        ("_start_ha_discovery", "url_path"): 1,
        ("_set_startup_command", "url_path"): 1,
        ("_set_flashvars_channel", "write_url"): 1,
        ("_pilot_restart", "restart_url"): 1,
        ("_set_friendly_name", "url_path"): 1,
    }

    def test_every_mutating_call_passes_mutating_true(self):
        import ast
        from pathlib import Path

        source = (Path(__file__).resolve().parents[2] / "tools" / "iot_config.py").read_text()
        tree = ast.parse(source)
        found: dict[tuple[str, str], int] = {}
        readonly_calls: list[tuple[str, str]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for child in ast.walk(node):
                if not (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr in {"get_json", "get_form", "get_text"}
                ):
                    continue
                arg_expr = ast.unparse(child.args[0]) if child.args else ""
                has_mutating = any(
                    kw.arg == "mutating" and getattr(kw.value, "value", None) is True
                    for kw in child.keywords
                )
                key = (node.name, arg_expr)
                if has_mutating:
                    found[key] = found.get(key, 0) + 1
                elif node.name in {name for name, _ in self.MUTATING_CALLS}:
                    readonly_calls.append(key)
        assert found == self.MUTATING_CALLS, f"mutating call sites drifted: {found!r}"
        # The only non-mutating calls inside mutation functions are pre-reads.
        allowed_reads = {
            ("_set_flashvars_channel", "read_url"),
        }
        assert set(readonly_calls) <= allowed_reads, f"unclassified calls: {readonly_calls!r}"


class TestPreDispatchTimeoutClassification:
    """CR-01: a timeout before dispatch is DEADLINE_EXCEEDED, not UNKNOWN."""

    def _run(self, dispatched: bool):
        import asyncio
        import hashlib

        from local_home_devices_mcp.composition import _invoke_public_component
        from local_home_devices_mcp.config import Settings
        from local_home_devices_mcp.policy import (
            OperationGate,
            Principal,
            current_context,
        )
        from local_home_devices_mcp.targeting import BoundTarget
        from tools.constants import TOOL_MANIFESTS

        class _Resolver:
            async def resolve(self, selector, *, allowed_target_ids=None):
                return BoundTarget(
                    target_id=selector,
                    address="192.168.1.100",
                    display_name="Dev_Test",
                    fingerprint=hashlib.sha256(selector.encode()).hexdigest()[:20],
                )

            async def revalidate(self, target):
                return None

            async def readiness(self):
                return {}

        settings = Settings.for_mock()
        gate = OperationGate(settings, TOOL_MANIFESTS, target_resolver=_Resolver())

        async def slow_callback():
            context = current_context()
            if context is not None:
                with context.dispatch_lock:
                    if dispatched:
                        context.mutation_dispatch_tracked = True
                        context.mutation_dispatched = True
                    else:
                        # Tracking established, dispatch provably not started.
                        context.mutation_dispatch_tracked = True
            await asyncio.sleep(5)
            return {"ok": True}

        async def run():
            return await _invoke_public_component(
                gate,
                settings,
                "iot_mqtt_publish",
                {"target_id": "dev_test", "topic": "cmnd/x/Power", "payload": "ON"},
                Principal("w", frozenset({"devices:mqtt:publish"}), "test"),
                slow_callback,
            )

        with (
            patch(
                "local_home_devices_mcp.composition.manifest_timeout_seconds",
                return_value=0.1,
            ),
            # The write capability is inactive in the composed catalogue; this
            # test targets the timeout classification branch only.
            patch(
                "local_home_devices_mcp.policy.is_runtime_active",
                return_value=True,
            ),
            pytest.raises(Exception) as excinfo,
        ):
            asyncio.run(run())
        return excinfo.value

    def test_predispatch_timeout_is_deadline_exceeded(self):
        error = self._run(dispatched=False)
        assert getattr(error, "code", None) == "DEADLINE_EXCEEDED"

    def test_postdispatch_timeout_is_unknown_outcome(self):
        error = self._run(dispatched=True)
        assert getattr(error, "code", None) == "UNKNOWN_OUTCOME"
        assert getattr(error, "unknown_outcome", False) is True


class TestSkippedRecordAmbiguitySemantics:
    """CR-02: skipping an identity-less record cannot create a wrong bind."""

    def test_named_valid_record_binds_even_beside_identityless_twin_name(self):
        """Same name, one record unidentifiable: the bindable record wins."""
        import ipaddress

        from local_home_devices_mcp.targeting import resolve_exact_target

        class _S:
            allow_direct_ip_targets = False
            allowed_networks = (ipaddress.ip_network("192.168.0.0/16"),)

        valid = {
            "ip": "192.168.1.100",
            "name": "Shared_Name",
            "mac": "AA:BB:CC:DD:EE:FF",
        }
        identityless = {"ip": "192.168.1.102", "name": "Shared_Name"}
        target = resolve_exact_target("Shared_Name", [valid, identityless], _S())
        assert target.address == "192.168.1.100"


class TestDispatchFlagOrdering:
    """CR-01: tracking is established before dispatch; dispatch at the write."""

    def test_source_order_tracking_then_dispatch_then_request(self):
        from pathlib import Path

        source = (
            Path(__file__).resolve().parents[2] / "tools" / "device_http_transport.py"
        ).read_text()
        tracked = source.index("invocation.mutation_dispatch_tracked = True")
        dispatched = source.index("invocation.mutation_dispatched = True")
        request = source.index('connection.request("GET", request_path)')
        assert tracked < dispatched < request, (
            "tracking must be established before dispatch, and dispatch must be "
            "marked at the write boundary immediately before the request"
        )

    def test_successful_mutating_call_marks_tracking_and_dispatch(self):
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
            request_id="req_order",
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
            assert context.mutation_dispatch_tracked is True
            assert context.mutation_dispatched is True
        finally:
            _current_context.reset(token)
            server.shutdown()


class TestMalformedRedirectMapping:
    """F06: a malformed redirect target is a typed transport error."""

    def test_invalid_redirect_port_raises_typed_error(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:not-a-port/status")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}", default_timeout=5, max_retries=0
            )
            with pytest.raises(DeviceConnectionError) as excinfo:
                session.get_json("/cm?cmnd=Status%205")
            assert "malformed" in str(excinfo.value)
            assert excinfo.value.request_dispatched is True
        finally:
            server.shutdown()

    def test_malformed_redirect_never_becomes_unhandled_valueerror(self):
        """The typed error is what optional discovery probes catch."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://[::bad/status")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Device)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            session = _DeviceHttpSession(
                f"http://127.0.0.1:{port}", default_timeout=5, max_retries=0
            )
            with pytest.raises(DeviceConnectionError):
                session.get_text("/cm?cmnd=Status%205")
        finally:
            server.shutdown()
