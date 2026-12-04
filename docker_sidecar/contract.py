from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

TARGET_ID: Final = "hikvision-doorbell"
ALLOWED_OPERATIONS: Final = frozenset({"status", "logs", "restart"})
_SINCE_PATTERN: Final = r"^[1-9][0-9]{0,2}[smh]$"


class InvalidRequest(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SidecarRequest:
    operation: Literal["status", "logs", "restart"]
    target: Literal["hikvision-doorbell"]
    since: str = "1h"
    tail: int = 100


class _RequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["status", "logs", "restart"]
    target: Literal["hikvision-doorbell"]
    since: str = Field(default="1h", pattern=_SINCE_PATTERN)
    tail: int = Field(default=100, strict=True, ge=1, le=200)


def parse_request(payload: object) -> SidecarRequest:
    try:
        request = _RequestPayload.model_validate(payload)
    except ValidationError as exc:
        raise InvalidRequest("request fields are not allowlisted") from exc
    if request.operation != "logs" and (
        "since" in request.model_fields_set or "tail" in request.model_fields_set
    ):
        raise InvalidRequest("log options are valid only for logs")
    return SidecarRequest(request.operation, request.target, request.since, request.tail)
