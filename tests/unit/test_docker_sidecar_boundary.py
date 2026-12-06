"""C4 privileged-boundary regressions exercised over the real sidecar HTTP boundary.

Every denial below is proven against an actual local ``UnixStreamServer`` running
the production request handler, not against mocked adapter functions.
"""

from __future__ import annotations

import json
import os
import socketserver
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from docker_sidecar.engine import UnixHTTPConnection
from docker_sidecar.server import make_handler
from docker_sidecar.service import ContainerState, DockerOperations

_TEST_TOKEN = "boundary-token"


class _FixtureDocker:
    def inspect(self, container: str, *, deadline: float) -> ContainerState:
        assert container == "hikvision-doorbell"
        assert deadline > time.monotonic()
        return {
            "running": True,
            "status": "running",
            "started_at": "2026-12-03T00:00:00Z",
            "health": "healthy",
        }

    def logs(
        self,
        container: str,
        duration_seconds: int,
        tail: int,
        *,
        deadline: float,
    ) -> list[dict[str, str]]:
        raise AssertionError("boundary tests must not fetch logs")


def _start_sidecar(tmp_path: Path) -> tuple[socketserver.UnixStreamServer, Path, Path]:
    socket_path = tmp_path / "sidecar.sock"
    server = socketserver.UnixStreamServer(
        str(socket_path),
        make_handler(DockerOperations(_FixtureDocker()), _TEST_TOKEN),
    )
    os.chmod(socket_path, 0o666)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, socket_path, worker  # type: ignore[return-value]


def _post(
    socket_path: Path,
    body: bytes,
    *,
    token: str | None = _TEST_TOKEN,
    path: str = "/v1/operation",
    content_length: str | None = None,
) -> tuple[int, bytes]:
    deadline = time.monotonic() + 10
    headers: dict[str, str] = {"Content-Type": "application/json", "Connection": "close"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if content_length is not None:
        headers["Content-Length"] = content_length
    connection = UnixHTTPConnection(str(socket_path), deadline=deadline)
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@pytest.fixture()
def _sidecar(tmp_path: Path) -> Any:
    server, socket_path, worker = _start_sidecar(tmp_path)
    try:
        yield socket_path
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def _payload(**overrides: object) -> bytes:
    payload: dict[str, object] = {
        "operation": "status",
        "target": "hikvision-doorbell",
        "deadline": time.monotonic() + 10,
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def test_valid_status_round_trip_over_real_http_boundary(_sidecar: Path) -> None:
    status, body = _post(_sidecar, _payload())

    assert status == 200
    assert json.loads(body) == {
        "running": True,
        "status": "running",
        "started_at": "2026-12-03T00:00:00Z",
        "health": "healthy",
    }


def test_missing_or_wrong_bearer_is_denied_over_real_http_boundary(
    _sidecar: Path,
) -> None:
    for token in (None, "wrong-token"):
        status, body = _post(_sidecar, _payload(), token=token)
        assert status == 403
        assert json.loads(body) == {"code": "AUTHORIZATION_DENIED"}


def test_unknown_endpoint_is_denied_over_real_http_boundary(_sidecar: Path) -> None:
    status, body = _post(_sidecar, _payload(), path="/v1/anything-else")

    assert status == 404
    assert json.loads(body) == {"code": "RESOURCE_NOT_FOUND"}


def test_restart_operation_stays_inactive_over_real_http_boundary(
    _sidecar: Path,
) -> None:
    status, body = _post(_sidecar, _payload(operation="restart"))

    assert status == 400
    assert json.loads(body) == {"code": "VALIDATION_ERROR"}


def test_other_container_target_is_denied_over_real_http_boundary(
    _sidecar: Path,
) -> None:
    status, body = _post(_sidecar, _payload(target="other-container"))

    assert status == 400
    assert json.loads(body) == {"code": "VALIDATION_ERROR"}


def test_oversized_request_is_denied_over_real_http_boundary(_sidecar: Path) -> None:
    status, body = _post(_sidecar, b"x" * 2049, content_length="2049")

    assert status == 413
    assert json.loads(body) == {"code": "VALIDATION_ERROR"}


def test_expired_deadline_is_denied_over_real_http_boundary(_sidecar: Path) -> None:
    status, body = _post(_sidecar, _payload(deadline=time.monotonic() - 1))

    assert status == 504
    assert json.loads(body) == {"code": "DEADLINE_EXCEEDED"}


def test_unbounded_future_deadline_is_rejected_over_real_http_boundary(
    _sidecar: Path,
) -> None:
    status, body = _post(_sidecar, _payload(deadline=time.monotonic() + 3600))

    assert status == 400
    assert json.loads(body) == {"code": "VALIDATION_ERROR"}


def test_non_json_body_is_denied_over_real_http_boundary(_sidecar: Path) -> None:
    status, body = _post(_sidecar, b"not-json")

    assert status == 400
    assert json.loads(body) == {"code": "VALIDATION_ERROR"}


def test_mcp_client_never_dials_the_raw_docker_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP-side client only ever constructs connections to the sidecar socket."""

    from tools.hikvision.sidecar_client import get_container_status

    server, socket_path, worker = _start_sidecar(tmp_path)
    dialed: list[str] = []
    real_init = UnixHTTPConnection.__init__

    def recording_init(self: UnixHTTPConnection, socket: str, **kwargs: object) -> None:
        dialed.append(socket)
        real_init(self, socket, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(UnixHTTPConnection, "__init__", recording_init)
    context = _mock_context()
    try:
        with (
            patch.dict("os.environ", {"HIKVISION_DOCKER_SIDECAR_TOKEN": _TEST_TOKEN}),
            patch("tools.hikvision.sidecar_transport.current_context", return_value=context),
            patch("tools.hikvision.sidecar_transport.SIDECAR_SOCKET_PATH", str(socket_path)),
        ):
            assert get_container_status()["running"] is True
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)

    assert dialed == [str(socket_path)]
    assert "/var/run/docker.sock" not in dialed


def test_missing_token_denies_before_any_socket_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.hikvision.sidecar_client import get_container_status
    from tools.hikvision.sidecar_transport import SidecarUnavailable

    monkeypatch.delenv("HIKVISION_DOCKER_SIDECAR_TOKEN", raising=False)
    with (
        patch(
            "tools.hikvision.sidecar_transport.current_context",
            return_value=_mock_context(),
        ),
        patch("tools.hikvision.sidecar_transport.UnixHTTPConnection") as connection,
        pytest.raises(SidecarUnavailable),
    ):
        get_container_status()

    connection.assert_not_called()


def test_get_method_is_not_served_over_real_http_boundary(_sidecar: Path) -> None:
    connection = UnixHTTPConnection(str(_sidecar), deadline=time.monotonic() + 10)
    try:
        connection.request("GET", "/v1/operation")
        response = connection.getresponse()
        status = response.status
        response.read()
    finally:
        connection.close()

    assert status == 501


def _mock_context() -> Mock:
    context = Mock()
    context.principal.scopes = frozenset({"devices:read"})
    context.deadline = time.monotonic() + 10
    context.cancel_event.is_set.return_value = False
    return context
