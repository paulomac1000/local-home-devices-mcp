from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Final, Literal, NewType

from pydantic import BaseModel, ConfigDict, Field, ValidationError

TARGET_ID: Final = "hikvision-doorbell"
ALLOWED_OPERATIONS: Final = frozenset({"status", "logs"})
_SINCE_PATTERN: Final = r"^[1-9][0-9]{0,2}[smh]$"
_SINCE_REGEX: Final = re.compile(_SINCE_PATTERN)
_DURATION_MULTIPLIERS: Final = {"s": 1, "m": 60, "h": 3600}
MAX_RELATIVE_LOG_SECONDS: Final = 999 * 3600
MAX_UNIX_TIMESTAMP_SECONDS: Final = 253_402_300_799
MAX_INVOCATION_DURATION_SECONDS: Final = 15.0
RelativeSeconds = NewType("RelativeSeconds", int)
UnixTimestampSeconds = NewType("UnixTimestampSeconds", int)
MonotonicDeadline = NewType("MonotonicDeadline", float)


class InvalidRequest(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SidecarRequest:
    operation: Literal["status", "logs"]
    target: Literal["hikvision-doorbell"]
    deadline: MonotonicDeadline
    since_seconds: RelativeSeconds = RelativeSeconds(3600)
    tail: int = 100


class _RequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["status", "logs"]
    target: Literal["hikvision-doorbell"]
    deadline: float = Field(strict=True, gt=0, allow_inf_nan=False)
    since: str = Field(default="1h", pattern=_SINCE_PATTERN)
    tail: int = Field(default=100, strict=True, ge=1, le=200)


def parse_request(payload: object) -> SidecarRequest:
    try:
        request = _RequestPayload.model_validate(payload)
    except ValidationError as exc:
        raise InvalidRequest("request fields are not allowlisted") from exc
    if request.deadline - time.monotonic() > MAX_INVOCATION_DURATION_SECONDS:
        raise InvalidRequest("invocation deadline exceeds the supported bound")
    if request.operation != "logs" and (
        "since" in request.model_fields_set or "tail" in request.model_fields_set
    ):
        raise InvalidRequest("log options are valid only for logs")
    return SidecarRequest(
        request.operation,
        request.target,
        MonotonicDeadline(request.deadline),
        parse_relative_duration(request.since),
        request.tail,
    )


def parse_relative_duration(value: str) -> RelativeSeconds:
    if not _SINCE_REGEX.fullmatch(value):
        raise InvalidRequest("log time window is invalid")
    amount = int(value[:-1])
    duration = amount * _DURATION_MULTIPLIERS[value[-1]]
    if not 1 <= duration <= MAX_RELATIVE_LOG_SECONDS:
        raise InvalidRequest("log time window is outside the supported bound")
    return RelativeSeconds(duration)


def remaining_seconds(deadline: MonotonicDeadline) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Docker sidecar invocation deadline expired")
    return remaining
