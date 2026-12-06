from __future__ import annotations

import json
import re
from typing import Final, Literal, Protocol, TypedDict, assert_never

from docker_sidecar.contract import (
    TARGET_ID,
    MonotonicDeadline,
    RelativeSeconds,
    SidecarRequest,
    remaining_seconds,
)

_APPROVED_EVENT_LABELS: Final = (
    "Motion detected from Gate",
    "Doorbell ringing",
    "Connected to doorbell",
    "Call dismissed",
    "tampering_alarm",
    "Invoking device trigger automation",
)
_DOOR_UNLOCK_PATTERN: Final = re.compile(r"\bDoor [0-9]+ unlocked\b")
_DOOR_UNLOCK_LABEL: Final = "Door unlocked"
_MAX_LOG_BYTES = 65536


class ContainerState(TypedDict, total=False):
    running: bool
    status: str
    started_at: str
    health: str


class StatusResult(TypedDict):
    running: bool
    status: str
    started_at: str
    health: str


class LogEvent(TypedDict):
    stream: Literal["stdout", "stderr"]
    timestamp: str
    message: str


class ApprovedEvent(TypedDict):
    event: str
    timestamp: str


class LogsResult(TypedDict):
    events: list[ApprovedEvent]


SidecarResult = StatusResult | LogsResult


class DockerApi(Protocol):
    def inspect(self, container: str, *, deadline: MonotonicDeadline) -> ContainerState: ...

    def logs(
        self,
        container: str,
        duration_seconds: RelativeSeconds,
        tail: int,
        *,
        deadline: MonotonicDeadline,
    ) -> list[LogEvent]: ...


class DockerOperations:
    def __init__(self, client: DockerApi) -> None:
        self._client = client

    def execute(self, request: SidecarRequest) -> SidecarResult:
        remaining_seconds(request.deadline)
        if request.target != TARGET_ID:
            raise ValueError("unknown target")
        match request.operation:
            case "status":
                state = self._client.inspect(TARGET_ID, deadline=request.deadline)
                remaining_seconds(request.deadline)
                return {
                    "running": bool(state.get("running", False)),
                    "status": str(state.get("status", "unknown"))[:32],
                    "started_at": str(state.get("started_at", ""))[:40],
                    "health": str(state.get("health", "no_healthcheck"))[:32],
                }
            case "logs":
                events = self._client.logs(
                    TARGET_ID,
                    request.since_seconds,
                    request.tail,
                    deadline=request.deadline,
                )
                remaining_seconds(request.deadline)
                approved_events: list[ApprovedEvent] = []
                remaining = _MAX_LOG_BYTES - len(b'{"events":[]}')
                for event in events:
                    label = _approved_label(event["message"])
                    if label is None:
                        continue
                    approved_event: ApprovedEvent = {
                        "event": label,
                        "timestamp": event["timestamp"],
                    }
                    size = len(json.dumps(approved_event, separators=(",", ":")).encode("utf-8"))
                    if approved_events:
                        size += 1
                    if size > remaining:
                        break
                    approved_events.append(approved_event)
                    remaining -= size
                return {"events": approved_events}
            case unreachable:
                assert_never(unreachable)


def _approved_label(message: str) -> str | None:
    for label in _APPROVED_EVENT_LABELS:
        if label in message:
            return label
    if _DOOR_UNLOCK_PATTERN.search(message):
        return _DOOR_UNLOCK_LABEL
    return None
