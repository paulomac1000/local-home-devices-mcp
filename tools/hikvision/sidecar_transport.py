from __future__ import annotations

import http.client
import json
import os
import time
from typing import Final

from pydantic import TypeAdapter, ValidationError

from docker_sidecar.contract import MonotonicDeadline
from docker_sidecar.engine import UnixHTTPConnection
from local_home_devices_mcp.policy import InvocationContext, current_context

SIDECAR_SOCKET_PATH: Final = "/run/hikvision-sidecar/sidecar.sock"
SIDECAR_PATH: Final = "/v1/operation"
TARGET_ID: Final = "hikvision-doorbell"
MAX_RESPONSE_BYTES: Final = 65536
type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]

_JSON_OBJECT_ADAPTER: Final[TypeAdapter[JsonObject]] = TypeAdapter(JsonObject)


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


def _call(operation: str, **arguments: str | int) -> JsonObject:
    """Use authorized private IPC while preserving the original read deadline."""
    token, context = _authorized(operation)
    deadline = MonotonicDeadline(context.deadline)
    payload: dict[str, str | int | float] = {
        "operation": operation,
        "target": TARGET_ID,
        "deadline": float(deadline),
    }
    payload.update(arguments)

    def remaining_time() -> float:
        remaining = context.deadline - time.monotonic()
        if context.cancel_event.is_set() or remaining <= 0:
            raise TimeoutError("Docker sidecar invocation deadline expired")
        return remaining

    connection: http.client.HTTPConnection | None = None
    response: http.client.HTTPResponse | None = None
    try:
        remaining_time()
        body = json.dumps(payload, separators=(",", ":"))
        remaining_time()
        connection = UnixHTTPConnection(
            SIDECAR_SOCKET_PATH,
            deadline=deadline,
            cancellation_check=context.cancel_event.is_set,
        )
        connection.request(
            "POST",
            SIDECAR_PATH,
            body=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        remaining_time()
        response = connection.getresponse()
        remaining_time()
        if response.status == 504:
            raise SidecarDeadlineExceeded("Docker sidecar operation exceeded its deadline")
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
        remaining_time()
        body_bytes = bytearray()
        while True:
            remaining_time()
            chunk = response.read(min(8192, MAX_RESPONSE_BYTES + 1 - len(body_bytes)))
            remaining_time()
            if not chunk:
                break
            body_bytes.extend(chunk)
            if len(body_bytes) > MAX_RESPONSE_BYTES:
                raise SidecarProtocolError("sidecar response exceeded the size limit")
        try:
            result = _JSON_OBJECT_ADAPTER.validate_python(json.loads(body_bytes), strict=True)
        except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
            raise SidecarProtocolError("sidecar returned an invalid response") from exc
        remaining_time()
        return result
    except TimeoutError as exc:
        raise SidecarDeadlineExceeded("Docker sidecar request exceeded its deadline") from exc
    except (http.client.HTTPException, OSError) as exc:
        raise SidecarUnavailable("Docker sidecar request failed") from exc
    finally:
        if response is not None:
            try:
                response.close()
            finally:
                if connection is not None:
                    connection.close()
        elif connection is not None:
            connection.close()
