from __future__ import annotations

import json
import os
import re
import time
from typing import Final, TypedDict

import requests
from pydantic import TypeAdapter, ValidationError

from local_home_devices_mcp.policy import InvocationContext, current_context

SIDECAR_URL: Final = "http://127.0.0.1:9120/v1/operation"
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
_RESTART_ADAPTER: Final = TypeAdapter(RestartResult)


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
    if operation == "restart":
        if (
            context.operation_kind != "destructive"
            or not context.settings.write_enabled
            or os.getenv("HIKVISION_DOCKER_SIDECAR_ALLOW_RESTART") != "1"
            or (
                "devices:admin" not in context.principal.scopes
                and "devices:dangerous" not in context.principal.scopes
            )
        ):
            raise SidecarAuthorizationError("container restart is disabled by operator policy")
    elif "devices:admin" not in context.principal.scopes and not (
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
    if operation == "restart":
        with context.dispatch_lock:
            if context.cancel_event.is_set() or time.monotonic() >= context.deadline:
                raise TimeoutError("restart deadline expired before dispatch")
            context.mutation_dispatched = True
    try:
        response = requests.post(
            SIDECAR_URL,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=2.0,
            stream=True,
            allow_redirects=False,
        )
    except requests.Timeout as exc:
        if operation == "restart":
            raise SidecarUnknownOutcome(
                "restart completion is unknown; reconcile before retry"
            ) from exc
        raise SidecarUnavailable("Docker sidecar is unavailable") from exc
    except requests.RequestException as exc:
        raise SidecarUnavailable("Docker sidecar is unavailable") from exc
    except OSError as exc:
        raise SidecarUnavailable("Docker sidecar is unavailable") from exc
    try:
        if response.status_code == 504:
            if operation == "restart":
                raise SidecarUnknownOutcome("restart completion is unknown; reconcile before retry")
            raise SidecarUnavailable("Docker sidecar operation exceeded its deadline")
        if response.status_code == 503:
            raise SidecarUnavailable("Docker API proxy is unavailable")
        if response.status_code == 404:
            raise SidecarProtocolError("sidecar rejected the target or operation")
        if response.status_code in {401, 403}:
            raise SidecarAuthorizationError("sidecar authorization failed")
        if response.status_code != 200:
            raise SidecarProtocolError("sidecar request failed")
        declared_size = response.headers.get("Content-Length")
        if declared_size is not None and (
            not declared_size.isdecimal() or int(declared_size) > MAX_RESPONSE_BYTES
        ):
            raise SidecarProtocolError("sidecar response exceeded the size limit")
        body = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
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
    except requests.Timeout as exc:
        if operation == "restart":
            raise SidecarUnknownOutcome(
                "restart completion is unknown; reconcile before retry"
            ) from exc
        raise SidecarUnavailable("Docker sidecar response timed out") from exc
    except requests.RequestException as exc:
        raise SidecarUnavailable("Docker sidecar response failed") from exc
    finally:
        response.close()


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
    logs = result.get("logs")
    if not isinstance(logs, str) or len(logs.encode()) > MAX_RESPONSE_BYTES:
        raise SidecarProtocolError("sidecar returned invalid logs")
    safe_lines = [
        line
        for line in logs.splitlines()
        if any(marker in line for marker in _SAFE_LOG_MARKERS) or _DOOR_UNLOCK_PATTERN.search(line)
    ]
    return "\n".join(_SECRET_PATTERN.sub(r"\1<REDACTED>", line) for line in safe_lines)


def restart_container() -> RestartResult:
    result = _call("restart")
    if result != {"success": True}:
        raise SidecarProtocolError("sidecar returned an invalid restart result")
    return _RESTART_ADAPTER.validate_python(
        {"success": True, "message": "Container restart accepted"}, strict=True
    )
