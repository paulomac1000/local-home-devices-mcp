from __future__ import annotations

import http.client
import math
import os
import re
import time
from collections.abc import Callable
from typing import Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict

from docker_sidecar.contract import (
    MAX_RELATIVE_LOG_SECONDS,
    MAX_UNIX_TIMESTAMP_SECONDS,
    MonotonicDeadline,
    RelativeSeconds,
    UnixTimestampSeconds,
    remaining_seconds,
)
from docker_sidecar.primitives import UnixHTTPConnection
from docker_sidecar.service import ContainerState, LogEvent

_DOCKER_API_VERSION: Final = "v1.41"
_INSPECT_PATH: Final = f"/{_DOCKER_API_VERSION}/containers/hikvision-doorbell/json"
_LOGS_PATH: Final = f"/{_DOCKER_API_VERSION}/containers/hikvision-doorbell/logs"
_ALLOWED_LOG_QUERY: Final = frozenset({"stdout", "stderr", "timestamps", "tail", "since"})
_DOCKER_TIMESTAMP: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_MAX_RESPONSE_BYTES: Final = 65536


def _validate_docker_request(method: str, path: str) -> None:
    """Allow only the fixed Docker Engine read routes used by this sidecar."""
    if method != "GET":
        raise PermissionError("Docker API method is not allowlisted")
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or path.startswith("//"):
        raise PermissionError("Docker API path must be origin-form")
    if path == _INSPECT_PATH:
        return
    if parsed.path != _LOGS_PATH:
        raise PermissionError("Docker API path is not allowlisted")
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    query = dict(pairs)
    if len(pairs) != len(query) or set(query) != _ALLOWED_LOG_QUERY:
        raise PermissionError("Docker API log query is not allowlisted")
    if (
        query["stdout"] != "true"
        or query["stderr"] != "true"
        or query["timestamps"] != "true"
        or not query["tail"].isdecimal()
        or not 1 <= int(query["tail"]) <= 200
        or not query["since"].isdecimal()
        or int(query["since"]) < 0
    ):
        raise PermissionError("Docker API log query is not allowlisted")
    expected_query = urlencode(
        {
            "stdout": "true",
            "stderr": "true",
            "timestamps": "true",
            "tail": query["tail"],
            "since": query["since"],
        }
    )
    if parsed.query != expected_query:
        raise PermissionError("Docker API log query encoding is not allowlisted")


def decode_log_frames(body: bytes, deadline: MonotonicDeadline) -> list[LogEvent]:
    """Decode Docker's multiplexed log response within the invocation budget."""
    events: list[LogEvent] = []
    cursor = 0
    while cursor < len(body):
        remaining_seconds(deadline)
        if len(body) - cursor < 8:
            raise ValueError("Docker log frame header is incomplete")
        stream_id = body[cursor]
        if stream_id not in {1, 2} or body[cursor + 1 : cursor + 4] != b"\x00\x00\x00":
            raise ValueError("Docker log frame header is invalid")
        length = int.from_bytes(body[cursor + 4 : cursor + 8], "big")
        cursor += 8
        end = cursor + length
        if end > len(body):
            raise ValueError("Docker log frame payload is incomplete")
        stream: Literal["stdout", "stderr"] = "stdout" if stream_id == 1 else "stderr"
        for line in body[cursor:end].decode("utf-8", "replace").splitlines():
            remaining_seconds(deadline)
            timestamp, separator, message = line.partition(" ")
            if not separator or not message or not _DOCKER_TIMESTAMP.fullmatch(timestamp):
                raise ValueError("Docker log event did not contain a valid timestamp")
            events.append({"stream": stream, "timestamp": timestamp, "message": message})
        cursor = end
    remaining_seconds(deadline)
    return events


class _DockerHealth(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    Status: str = "no_healthcheck"


class _DockerState(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    Running: bool = False
    Status: str = "unknown"
    StartedAt: str = ""
    Health: _DockerHealth | None = None


class _DockerInspection(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    State: _DockerState


class DockerEngineClient:
    """Make confined read-only requests to the configured Docker Engine socket."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._socket_path = os.getenv("DOCKER_ENGINE_SOCKET", "/var/run/docker.sock")
        self._clock = clock if clock is not None else time.time

    def _absolute_since_timestamp(
        self,
        duration_seconds: RelativeSeconds,
    ) -> UnixTimestampSeconds:
        duration = int(duration_seconds)
        if not 1 <= duration <= MAX_RELATIVE_LOG_SECONDS:
            raise ValueError("relative log duration is outside the supported bound")
        now = self._clock()
        if not math.isfinite(now) or now < 0 or now > MAX_UNIX_TIMESTAMP_SECONDS:
            raise ValueError("current clock is outside Unix timestamp bounds")
        timestamp = max(0, math.floor(now) - duration)
        if not 0 <= timestamp <= MAX_UNIX_TIMESTAMP_SECONDS:
            raise ValueError("computed log timestamp is outside Docker API bounds")
        return UnixTimestampSeconds(timestamp)

    def _request(
        self,
        method: str,
        path: str,
        *,
        deadline: MonotonicDeadline,
    ) -> tuple[int, bytes]:
        _validate_docker_request(method, path)
        remaining_seconds(deadline)
        connection = UnixHTTPConnection(self._socket_path, deadline=deadline)
        response: http.client.HTTPResponse | None = None
        try:
            connection.request(method, path, headers={"Connection": "close"})
            remaining_seconds(deadline)
            response = connection.getresponse()
            remaining_seconds(deadline)
            body = bytearray()
            while True:
                remaining_seconds(deadline)
                chunk = response.read(min(8192, _MAX_RESPONSE_BYTES + 1 - len(body)))
                remaining_seconds(deadline)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise ValueError("Docker API response exceeded limit")
            return response.status, bytes(body)
        finally:
            if response is not None:
                try:
                    response.close()
                finally:
                    connection.close()
            else:
                connection.close()

    def inspect(self, container: str, *, deadline: MonotonicDeadline) -> ContainerState:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        remaining_seconds(deadline)
        status, body = self._request("GET", _INSPECT_PATH, deadline=deadline)
        if status != 200:
            raise LookupError("container status unavailable")
        state = _DockerInspection.model_validate_json(body).State
        remaining_seconds(deadline)
        return {
            "running": state.Running,
            "status": state.Status,
            "started_at": state.StartedAt,
            "health": state.Health.Status if state.Health else "no_healthcheck",
        }

    def logs(
        self,
        container: str,
        duration_seconds: RelativeSeconds,
        tail: int,
        *,
        deadline: MonotonicDeadline,
    ) -> list[LogEvent]:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        remaining_seconds(deadline)
        since_timestamp = self._absolute_since_timestamp(duration_seconds)
        remaining_seconds(deadline)
        query = urlencode(
            {
                "stdout": "true",
                "stderr": "true",
                "timestamps": "true",
                "tail": tail,
                "since": since_timestamp,
            }
        )
        status, body = self._request("GET", f"{_LOGS_PATH}?{query}", deadline=deadline)
        if status != 200:
            raise LookupError("container logs unavailable")
        events = decode_log_frames(body, deadline)
        remaining_seconds(deadline)
        return events
