"""Typed public facade over the authorized Hikvision Docker sidecar transport."""

from __future__ import annotations

import re
from typing import Final, NoReturn, TypedDict

from pydantic import TypeAdapter, ValidationError

from tools.hikvision.sidecar_transport import (
    SidecarAuthorizationError,
    SidecarDeadlineExceeded,
    SidecarError,
    SidecarProtocolError,
    SidecarUnavailable,
    SidecarUnknownOutcome,
    _call,
)

SIDECAR_SOCKET_PATH: Final = "/run/hikvision-sidecar/sidecar.sock"
SIDECAR_PATH: Final = "/v1/operation"
TARGET_ID: Final = "hikvision-doorbell"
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

__all__ = [
    "CallEvents",
    "ContainerStatus",
    "LogEvent",
    "RestartResult",
    "SidecarAuthorizationError",
    "SidecarDeadlineExceeded",
    "SidecarError",
    "SidecarProtocolError",
    "SidecarUnavailable",
    "SidecarUnknownOutcome",
    "VmdEvents",
    "get_container_logs",
    "get_container_status",
    "restart_container",
]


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
    for event in events:
        if event["event"] not in _APPROVED_EVENT_LABELS or not _TIMESTAMP_PATTERN.fullmatch(
            event["timestamp"]
        ):
            raise SidecarProtocolError("sidecar returned an unapproved log event")
    return "\n".join(f"{event['timestamp']} {event['event']}" for event in events)


def restart_container() -> NoReturn:
    raise SidecarAuthorizationError("container restart is permanently disabled")
