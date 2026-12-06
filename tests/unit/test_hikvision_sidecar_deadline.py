from __future__ import annotations

import json
import time
from unittest.mock import Mock, patch

import pytest


def _context() -> Mock:
    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    context.deadline = time.monotonic() + 10
    context.cancel_event.is_set.return_value = False
    return context


def _connection(monkeypatch: pytest.MonkeyPatch, status: int, body: bytes = b"") -> Mock:
    connection = Mock()
    connection.sock = None
    response = Mock(status=status)
    response.getheader.return_value = str(len(body))
    response.read.side_effect = [body, b""]
    connection.getresponse.return_value = response
    monkeypatch.setattr(
        "tools.hikvision.sidecar_transport.UnixHTTPConnection",
        lambda *_args, **_kwargs: connection,
    )
    return connection


def test_client_sends_absolute_invocation_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision.sidecar_client import get_container_status

    context = _context()
    body = b'{"running":true,"status":"running","started_at":"","health":"healthy"}'
    connection = _connection(monkeypatch, 200, body)

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
    ):
        get_container_status()

    payload = json.loads(connection.request.call_args.kwargs["body"])
    assert payload["deadline"] == context.deadline


def test_sidecar_deadline_response_remains_a_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision.sidecar_client import get_container_status
    from tools.hikvision.sidecar_transport import SidecarDeadlineExceeded

    context = _context()
    _connection(monkeypatch, 504)

    with (
        patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": "test-secret"}),
        patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
        pytest.raises(SidecarDeadlineExceeded),
    ):
        get_container_status()
