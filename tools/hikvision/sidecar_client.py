from __future__ import annotations

import http.client
import json
import os
import re
import time
from typing import Final, NoReturn, TypedDict

from pydantic import TypeAdapter, ValidationError

from docker_sidecar.server import UnixHTTPConnection
from local_home_devices_mcp.policy import InvocationContext, current_context

SIDECAR_SOCKET_PATH: Final = "/run/hikvision-sidecar/sidecar.sock"
SIDECAR_PATH: Final = "/v1/operation"
TARGET_ID: Final = "hikvision-doorbell"
MAX_RESPONSE_BYTES: Final = 65536
MAX_LOG_TAIL: Final = 200
_SECRET_PATTERN = re.compile(r"(?i)(bearer\s+|password[=:]\s*|token[=:]\s*)\S+")
_SINCE_PATTERN = re.compile(r"^[1-9][0-9]{0,2}[smh]$")
_SAFE_LOG_MARKERS: Final = (
    "Motion detected from Gate",
    "Doorbell ringing",
    "Connected to doorbell",
    "Call dismissed",
    "tampering_alarm",
    "Invoking device trigger automation",
)
_DOOR_UNLOCK_PATTERN: Final = re.compile(r"\bDoor [0-9]+ unlocked\b")


class ContainerStatus(TypedDict):
    running: bool
    status: str
    started_at: str
    health: str


class LogEvent(TypedDict):
    stream: str
    timestamp: str
    message: str


class VmdEvents(TypedDict):
    vmd_count: int
    isapi_healthy: bool
    check_window: str


class CallEvents(TypedDict):
    call_count: int
    has_calls: bool
    check_window: str


class RestartResult(TypedDict):
    success: bool
    message: str


_STATUS_ADAPTER: Final = TypeAdapter(ContainerStatus)
_EVENTS_ADAPTER: Final = TypeAdapter(list[LogEvent])


class SidecarError(RuntimeError):
    code = "DOCKER_SIDECAR_ERROR"


class SidecarUnavailable(SidecarError):
    code = "DEPENDENCY_UNAVAILABLE"


class SidecarAuthorizationError(SidecarError):
    code = "AUTHORIZATION_DENIED"


class SidecarProtocolError(SidecarError):
    code = "UPSTREAM_FAILURE"


class SidecarUnknownOutcome(SidecarError):
    code = "UNKNOWN_OUTCOME"


def _authorized(operation: str) -> tuple[str, InvocationContext]:
    context = current_context()
    if context is None:
        raise SidecarAuthorizationError("sidecar access requires an authorized invocation")
    if operation not in {"status", "logs"}:
        raise SidecarAuthorizationError("Docker sidecar operation is not allowlisted")
    if "devices:admin" not in context.principal.scopes and not (
        {"devices:read"} & context.principal.scopes
    ):
        raise SidecarAuthorizationError("sidecar read requires devices:read")
    token = os.getenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "")
    if not token:
        raise SidecarUnavailable("Docker sidecar is not configured")
    return token, context


def _call(operation: str, **arguments: str | int) -> dict[str, object]:
    token, context = _authorized(operation)
    payload: dict[str, str | int] = {"operation": operation, "target": TARGET_ID}
    payload.update(arguments)

    def remaining_time() -> float:
        remaining = context.deadline - time.monotonic()
        if context.cancel_event.is_set() or remaining <= 0:
            raise TimeoutError("Docker sidecar invocation deadline expired")
        return remaining

    connection: http.client.HTTPConnection | None = None
    try:
        connection = UnixHTTPConnection(SIDECAR_SOCKET_PATH, timeout=remaining_time())
        connection.request(
            "POST",
            SIDECAR_PATH,
            body=json.dumps(payload, separators=(",", ":")),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        if response.status == 504:
            raise SidecarUnavailable("Docker sidecar operation exceeded its deadline")
        if response.status == 503:
            raise SidecarUnavailable("Docker Engine is unavailable")
        if response.status == 404:
            raise SidecarProtocolError("sidecar rejected the target or operation")
        if response.status in {401, 403}:
            raise SidecarAuthorizationError("sidecar authorization failed")
        if response.status != 200:
            raise SidecarProtocolError("sidecar request failed")
        declared_size = response.getheader("Content-Length")
        if declared_size is not None and (
            not declared_size.isdecimal() or int(declared_size) > MAX_RESPONSE_BYTES
        ):
            raise SidecarProtocolError("sidecar response exceeded the size limit")
        body = bytearray()
        while True:
            timeout = remaining_time()
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            chunk = response.read(min(8192, MAX_RESPONSE_BYTES + 1 - len(body)))
            remaining_time()
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise SidecarProtocolError("sidecar response exceeded the size limit")
        try:
            result = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SidecarProtocolError("sidecar returned an invalid response") from exc
        if not isinstance(result, dict):
            raise SidecarProtocolError("sidecar returned an invalid response")
        return result
    except (http.client.HTTPException, OSError) as exc:
        raise SidecarUnavailable("Docker sidecar request exceeded its deadline or failed") from exc
    finally:
        if connection is not None:
            connection.close()


def get_container_status() -> ContainerStatus:
    result = _call("status")
    if set(result) != {"running", "status", "started_at", "health"}:
        raise SidecarProtocolError("sidecar returned an invalid status record")
    try:
        return _STATUS_ADAPTER.validate_python(result, strict=True)
    except ValidationError as exc:
        raise SidecarProtocolError("sidecar returned an invalid status record") from exc


def get_container_logs(since: str = "1h", tail: int = 100) -> str:
    if not _SINCE_PATTERN.fullmatch(since):
        raise SidecarProtocolError("log time window is invalid")
    bounded_tail = min(max(tail, 1), MAX_LOG_TAIL)
    result = _call("logs", since=since, tail=bounded_tail)
    try:
        events = _EVENTS_ADAPTER.validate_python(result.get("events"), strict=True)
    except ValidationError as exc:
        raise SidecarProtocolError("sidecar returned invalid log events") from exc
    safe_events = [
        f"{event['timestamp']} {_SECRET_PATTERN.sub(r'\1<REDACTED>', event['message'])}"
        for event in events
        if event["stream"] in {"stdout", "stderr"}
        and (
            any(marker in event["message"] for marker in _SAFE_LOG_MARKERS)
            or _DOOR_UNLOCK_PATTERN.search(event["message"])
        )
    ]
    return "\n".join(safe_events)


def restart_container() -> NoReturn:
    raise SidecarAuthorizationError("container restart is permanently disabled")
