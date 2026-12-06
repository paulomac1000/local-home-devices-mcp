from __future__ import annotations

import os
from typing import Final

from tools.hikvision.sidecar_client import (
    CallEvents,
    VmdEvents,
    get_container_logs,
    get_container_status,
    restart_container,
)
from tools.hikvision.sidecar_transport import (
    SidecarAuthorizationError,
    SidecarDeadlineExceeded,
    SidecarError,
    SidecarProtocolError,
    SidecarUnavailable,
    SidecarUnknownOutcome,
)

__all__ = [
    "SidecarAuthorizationError",
    "SidecarDeadlineExceeded",
    "SidecarError",
    "SidecarProtocolError",
    "SidecarUnavailable",
    "SidecarUnknownOutcome",
    "_docker_available",
    "count_call_events",
    "count_vmd_events",
    "get_container_logs",
    "get_container_status",
    "restart_container",
]


SIDECAR_ENABLED_ENV: Final = "HIKVISION_DOCKER_SIDECAR_ENABLED"


def _docker_available() -> bool:
    return os.getenv(SIDECAR_ENABLED_ENV, "0") == "1" and bool(
        os.getenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "")
    )


def count_vmd_events(since: str = "4h") -> VmdEvents:
    count = get_container_logs(since=since, tail=200).count("Motion detected from Gate")
    return {"vmd_count": count, "isapi_healthy": count > 0, "check_window": since}


def count_call_events(since: str = "4h") -> CallEvents:
    count = get_container_logs(since=since, tail=200).count("Doorbell ringing")
    return {"call_count": count, "has_calls": count > 0, "check_window": since}
