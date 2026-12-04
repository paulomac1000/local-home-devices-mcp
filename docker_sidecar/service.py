from __future__ import annotations

import os
import re
from typing import Final, Protocol, TypedDict, assert_never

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


class LogsResult(TypedDict):
    logs: str


class RestartResult(TypedDict):
    success: bool


SidecarResult = StatusResult | LogsResult | RestartResult


class DockerApi(Protocol):
    def inspect(self, container: str, *, timeout: float) -> ContainerState: ...

    def logs(self, container: str, since: str, tail: int, *, timeout: float) -> str: ...

    def restart(self, container: str, *, timeout: float) -> bool: ...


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
                raw_logs = self._client.logs(TARGET_ID, request.since, request.tail, timeout=1.5)
                safe_lines = [
                    line
                    for line in raw_logs.splitlines()
                    if any(marker in line for marker in _SAFE_LOG_MARKERS)
                    or _DOOR_UNLOCK_PATTERN.search(line)
                ]
                safe_logs = "\n".join(
                    _SECRET_PATTERN.sub(r"\1<REDACTED>", line) for line in safe_lines
                )
                encoded = safe_logs.encode()[:_MAX_LOG_BYTES]
                return {"logs": encoded.decode("utf-8", errors="replace")}
            case "restart":
                if os.getenv("DOCKER_SIDECAR_ALLOW_RESTART") != "1":
                    raise PermissionError("restart is disabled by operator policy")
                if not self._client.restart(TARGET_ID, timeout=1.5):
                    return {"success": False}
                return {"success": True}
            case unreachable:
                assert_never(unreachable)
