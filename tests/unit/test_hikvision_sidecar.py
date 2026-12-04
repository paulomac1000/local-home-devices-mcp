from __future__ import annotations

import threading
import time
from http.server import HTTPServer
from unittest.mock import Mock, patch

import pytest
from requests import Timeout


def test_missing_sidecar_returns_typed_unavailability() -> None:
    from tools.hikvision.sidecar_client import SidecarUnavailable, get_container_status

    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post", side_effect=OSError),
        pytest.raises(SidecarUnavailable) as failure,
    ):
        get_container_status()

    assert failure.value.code == "DEPENDENCY_UNAVAILABLE"


def test_client_refuses_unauthorized_capability_before_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, get_container_status

    with (
        patch("tools.hikvision.sidecar_client.current_context", return_value=None),
        patch("tools.hikvision.sidecar_client.requests.post") as request,
        pytest.raises(SidecarAuthorizationError),
    ):
        get_container_status()

    request.assert_not_called()


def test_client_refuses_missing_scope_before_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, get_container_status

    context = Mock()
    context.principal.scopes = frozenset()
    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post") as request,
        pytest.raises(SidecarAuthorizationError),
    ):
        get_container_status()

    request.assert_not_called()


def test_sidecar_client_sends_fixed_target_and_allowlisted_operation() -> None:
    from tools.hikvision.sidecar_client import get_container_status

    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    context.settings.write_enabled = False
    response = Mock(status_code=200)
    response.headers = {"Content-Length": "84"}
    response.iter_content.return_value = [
        b'{"running":true,"status":"running","started_at":"","health":"healthy"}'
    ]

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post", return_value=response) as request,
    ):
        assert get_container_status()["running"] is True

    assert request.call_args.kwargs["json"] == {
        "operation": "status",
        "target": "hikvision-doorbell",
    }
    assert request.call_args.kwargs["timeout"] == 2.0
    assert request.call_args.kwargs["allow_redirects"] is False


def test_sidecar_client_rejects_malformed_or_oversized_result() -> None:
    from tools.hikvision.sidecar_client import SidecarProtocolError, get_container_status

    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    response = Mock(status_code=200)
    response.headers = {"Content-Length": "70000"}

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post", return_value=response),
        pytest.raises(SidecarProtocolError),
    ):
        get_container_status()


def test_restart_is_disabled_before_sidecar_io_by_default() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, restart_container

    context = Mock()
    context.principal.scopes = frozenset({"devices:admin"})
    context.settings.write_enabled = True
    context.dispatch_lock = threading.Lock()
    context.cancel_event = threading.Event()
    context.deadline = time.monotonic() + 10
    context.mutation_dispatched = False

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_ALLOW_RESTART": "0"}),
        patch("tools.hikvision.sidecar_client.requests.post") as request,
        pytest.raises(SidecarAuthorizationError),
    ):
        restart_container()

    request.assert_not_called()


def test_restart_refuses_principal_without_dangerous_scope_before_io() -> None:
    from tools.hikvision.sidecar_client import SidecarAuthorizationError, restart_container

    context = Mock()
    context.principal.scopes = frozenset({"devices:write"})
    context.operation_kind = "destructive"
    context.settings.write_enabled = True
    context.dispatch_lock = threading.Lock()
    context.cancel_event = threading.Event()
    context.deadline = time.monotonic() + 10
    context.mutation_dispatched = False
    with (
        patch.dict(
            "os.environ",
            {
                "HIKVISION_DOCKER_SIDECAR_ALLOW_RESTART": "1",
                "HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret",
            },
        ),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post") as request,
        pytest.raises(SidecarAuthorizationError),
    ):
        restart_container()

    request.assert_not_called()


def test_logs_request_has_bounded_tail_and_sanitized_output() -> None:
    from tools.hikvision.sidecar_client import get_container_logs

    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    response = Mock(status_code=200)
    response.headers = {"Content-Length": "64"}
    response.iter_content.return_value = [
        b'{"logs":"private record\\nAuthorization: Bearer abcsecret\\nDoorbell ringing"}'
    ]

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch("tools.hikvision.sidecar_client.requests.post", return_value=response) as request,
    ):
        logs = get_container_logs(tail=50)

    assert request.call_args.kwargs["json"] == {
        "operation": "logs",
        "target": "hikvision-doorbell",
        "tail": 50,
        "since": "1h",
    }
    assert "abcsecret" not in logs
    assert "private record" not in logs
    assert "Doorbell ringing" in logs


def test_authorized_read_round_trip_uses_sidecar_http_contract() -> None:
    from docker_sidecar.contract import TARGET_ID
    from docker_sidecar.server import make_handler
    from docker_sidecar.service import ContainerState, DockerOperations
    from tools.hikvision.sidecar_client import get_container_status

    class FixtureDocker:
        def inspect(self, container: str, *, timeout: float) -> ContainerState:
            assert container == TARGET_ID
            assert timeout > 0
            return {
                "running": True,
                "status": "running",
                "started_at": "2026-12-03T00:00:00Z",
                "health": "healthy",
            }

    server = HTTPServer(
        ("127.0.0.1", 0),
        make_handler(DockerOperations(FixtureDocker()), "test-secret"),
    )
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    try:
        with (
            patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
            patch("tools.hikvision.sidecar_client.current_context", return_value=context),
            patch(
                "tools.hikvision.sidecar_client.SIDECAR_URL",
                f"http://127.0.0.1:{server.server_port}/v1/operation",
            ),
        ):
            assert get_container_status() == {
                "running": True,
                "status": "running",
                "started_at": "2026-12-03T00:00:00Z",
                "health": "healthy",
            }
    finally:
        server.shutdown()
        worker.join(timeout=2)
        server.server_close()


def test_sidecar_mutation_timeout_is_unknown_and_never_retried() -> None:
    from tools.hikvision.sidecar_client import SidecarUnknownOutcome, restart_container

    context = Mock()
    context.principal.scopes = frozenset({"devices:admin"})
    context.operation_kind = "destructive"
    context.settings.write_enabled = True
    context.dispatch_lock = threading.Lock()
    context.cancel_event = threading.Event()
    context.deadline = time.monotonic() + 10
    context.mutation_dispatched = False
    with (
        patch("tools.hikvision.sidecar_client.current_context", return_value=context),
        patch.dict(
            "os.environ",
            {
                "HIKVISION_DOCKER_SIDECAR_ALLOW_RESTART": "1",
                "HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret",
            },
        ),
        patch(
            "tools.hikvision.sidecar_client.requests.post",
            side_effect=Timeout,
        ) as request,
        pytest.raises(SidecarUnknownOutcome),
    ):
        restart_container()

    request.assert_called_once()
    assert context.mutation_dispatched is True
