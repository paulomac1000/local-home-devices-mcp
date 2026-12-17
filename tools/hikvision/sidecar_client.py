"""Authorized Hikvision Docker sidecar boundary: transport plus typed facade.

The private-IPC transport and the typed read facade live in one module so the
production import path reaches the Docker sidecar only through leaf primitives
(`docker_sidecar.primitives`) instead of threading through the engine module.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Final, NoReturn, TypedDict

from pydantic import TypeAdapter, ValidationError

MAX_RESPONSE_BYTES: Final = 65536
MAX_LOG_TAIL: Final = 200
_SINCE_PATTERN: Final = re.compile(r"^[1-9][0-9]{0,2}[smh]$")
_TIMESTAMP_PATTERN: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_APPROVED_EVENT_LABELS: Final = frozenset(
    {
        "Motion detected from Gate",
        "Doorbell ringing",
        "Connected to doorbell",
        "Call dismissed",
        "tampering_alarm",
        "Invoking device trigger automation",
        "Door unlocked",
    }
)
type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)

SIDECAR_ENABLED_ENV: Final = "HIKVISION_DOCKER_SIDECAR_ENABLED"

__all__ = [
    "CallEvents",
    "ContainerStatus",
    "Fetch",
    "LogEvent",
    "RestartResult",
    "SidecarAuthorizationError",
    "SidecarDeadlineExceeded",
    "SidecarError",
    "SidecarProtocolError",
    "SidecarUnavailable",
    "SidecarUnknownOutcome",
    "VmdEvents",
    "_docker_available",
    "count_call_events",
    "count_vmd_events",
    "get_container_logs",
    "get_container_status",
    "restart_container",
]


class SidecarError(RuntimeError):
    code = "DOCKER_SIDECAR_ERROR"


class SidecarUnavailable(SidecarError):
    code = "DEPENDENCY_UNAVAILABLE"


class SidecarAuthorizationError(SidecarError):
    code = "AUTHORIZATION_DENIED"


class SidecarProtocolError(SidecarError):
    code = "UPSTREAM_FAILURE"


class SidecarDeadlineExceeded(SidecarError):
    code = "DEADLINE_EXCEEDED"


class SidecarUnknownOutcome(SidecarError):
    code = "UNKNOWN_OUTCOME"


class ContainerStatus(TypedDict):
    running: bool
    status: str
    started_at: str
    health: str


class LogEvent(TypedDict):
    event: str
    timestamp: str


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


Fetch = Callable[[str, dict[str, str | int]], JsonObject]


def get_container_status(fetch: Fetch) -> ContainerStatus:
    result = fetch("status", {})
    if set(result) != {"running", "status", "started_at", "health"}:
        raise SidecarProtocolError("sidecar returned an invalid status record")
    try:
        return _STATUS_ADAPTER.validate_python(result, strict=True)
    except ValidationError as exc:
        raise SidecarProtocolError("sidecar returned an invalid status record") from exc


def get_container_logs(fetch: Fetch, since: str = "1h", tail: int = 100) -> str:
    if not _SINCE_PATTERN.fullmatch(since):
        raise SidecarProtocolError("log time window is invalid")
    bounded_tail = min(max(tail, 1), MAX_LOG_TAIL)
    result = fetch("logs", {"since": since, "tail": bounded_tail})
    try:
        events = _EVENTS_ADAPTER.validate_python(result.get("events"), strict=True)
    except ValidationError as exc:
        raise SidecarProtocolError("sidecar returned invalid log events") from exc
    for event in events:
        if event["event"] not in _APPROVED_EVENT_LABELS or not _TIMESTAMP_PATTERN.fullmatch(
            event["timestamp"]
        ):
            raise SidecarProtocolError("sidecar returned an unapproved log event")
    return "\n".join(f"{event['timestamp']} {event['event']}" for event in events)


def restart_container() -> NoReturn:
    raise SidecarAuthorizationError("container restart is permanently disabled")


def _docker_available() -> bool:
    return os.getenv(SIDECAR_ENABLED_ENV, "0") == "1" and bool(
        os.getenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "")
    )


def count_vmd_events(fetch: Fetch, since: str = "4h") -> VmdEvents:
    count = get_container_logs(fetch, since=since, tail=200).count("Motion detected from Gate")
    return {"vmd_count": count, "isapi_healthy": count > 0, "check_window": since}


def count_call_events(fetch: Fetch, since: str = "4h") -> CallEvents:
    count = get_container_logs(fetch, since=since, tail=200).count("Doorbell ringing")
    return {"call_count": count, "has_calls": count > 0, "check_window": since}
