from __future__ import annotations

import json
import re
from typing import Final, Literal, Protocol, TypedDict, assert_never

from docker_sidecar.contract import TARGET_ID, SidecarRequest

_SECRET_PATTERN = re.compile(r"(?i)(bearer\s+|password[=:]\s*|token[=:]\s*)\S+")
_SAFE_LOG_MARKERS = (
    "Motion detected from Gate",
    "Doorbell ringing",
    "Connected to doorbell",
    "Call dismissed",
    "tampering_alarm",
    "Invoking device trigger automation",
)
_DOOR_UNLOCK_PATTERN: Final = re.compile(r"\bDoor [0-9]+ unlocked\b")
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


class LogsResult(TypedDict):
    events: list[LogEvent]


SidecarResult = StatusResult | LogsResult


class DockerApi(Protocol):
    def inspect(self, container: str, *, timeout: float) -> ContainerState: ...

    def logs(self, container: str, since: str, tail: int, *, timeout: float) -> list[LogEvent]: ...


class DockerOperations:
    def __init__(self, client: DockerApi) -> None:
        self._client = client

    def execute(self, request: SidecarRequest) -> SidecarResult:
        if request.target != TARGET_ID:
            raise ValueError("unknown target")
        match request.operation:
            case "status":
                state = self._client.inspect(TARGET_ID, timeout=1.5)
                return {
                    "running": bool(state.get("running", False)),
                    "status": str(state.get("status", "unknown"))[:32],
                    "started_at": str(state.get("started_at", ""))[:40],
                    "health": str(state.get("health", "no_healthcheck"))[:32],
                }
            case "logs":
                events = self._client.logs(TARGET_ID, request.since, request.tail, timeout=1.5)
                safe_events: list[LogEvent] = []
                for event in events:
                    if not (
                        any(marker in event["message"] for marker in _SAFE_LOG_MARKERS)
                        or _DOOR_UNLOCK_PATTERN.search(event["message"])
                    ):
                        continue
                    safe_event: LogEvent = {
                        "stream": event["stream"],
                        "timestamp": event["timestamp"],
                        "message": _SECRET_PATTERN.sub(r"\1<REDACTED>", event["message"])[
                            :_MAX_LOG_BYTES
                        ],
                    }
                    safe_events.append(safe_event)
                encoded_events: list[LogEvent] = []
                remaining = _MAX_LOG_BYTES - len(b'{"events":[]}')
                for event in safe_events:
                    size = len(json.dumps(event, separators=(",", ":")).encode("utf-8"))
                    if encoded_events:
                        size += 1
                    if size > remaining:
                        break
                    encoded_events.append(event)
                    remaining -= size
                return {"events": encoded_events}
            case unreachable:
                assert_never(unreachable)
