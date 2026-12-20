"""Canonical identity of one logical side effect.

Identity is a projection of the *physical effect* only: the normalized target,
the capability and the effect-bearing arguments. Execution metadata (pilot grant
tokens, request/correlation/trace identities, timeouts, retry counters and
equivalent transport hints) never takes part, so rotating a grant or opening a
new request cannot make an unresolved effect replayable. Values keep their exact
bytes: whitespace is significant and is never stripped or reinterpreted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

# Execution/transport metadata that can never change a physical effect.
EXECUTION_METADATA = frozenset(
    {
        "pilot_grant_token",
        "grant",
        "grant_token",
        "pilot_grant",
        "request_id",
        "client_request_id",
        "operation_id",
        "idempotency_key",
        "correlation_id",
        "causation_id",
        "trace_id",
        "timeout_seconds",
        "timeout",
        "deadline",
        "retry",
        "attempt",
        "idempotent_retry",
    }
)

# Explicit effect-bearing arguments for the mutations this server exposes. A
# capability that is not listed falls back to "every non-metadata argument".
EFFECT_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "iot_set_power": ("identifier", "state", "channel"),
    "iot_set_brightness": ("identifier", "brightness", "channel"),
    "iot_set_color": ("identifier", "color", "channel"),
    "iot_set_color_temp": ("identifier", "kelvin", "channel"),
    "iot_set_switch": ("identifier", "state", "channel"),
    "iot_set_cover": ("identifier", "position", "channel"),
    "iot_tuya_set_power": ("identifier", "state", "channel"),
    "iot_tuya_set_brightness": ("identifier", "brightness", "channel"),
    "iot_hikvision_set_enabled": ("identifier", "enabled"),
    "iot_set_startup_command": ("identifier", "command", "allow_empty_clear"),
    "iot_set_flashvars_channel": ("identifier", "channel", "value"),
    "iot_pilot_restart": ("identifier",),
}

# Argument defaults declared by the real tool schemas. An omitted argument has
# the same effect as the explicit default, so identity must be identical.
CAPABILITY_DEFAULTS: dict[str, dict[str, Any]] = {
    "iot_set_startup_command": {"allow_empty_clear": False},
    "iot_set_power": {"channel": 1},
    "iot_set_brightness": {"channel": 1},
}


def _project(capability_name: str, arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    payload = dict(arguments or {})
    explicit = EFFECT_ARGUMENTS.get(capability_name)
    if explicit is not None:
        projected = {key: payload[key] for key in explicit if key in payload}
        for key, default in CAPABILITY_DEFAULTS.get(capability_name, {}).items():
            projected.setdefault(key, default)
        return projected
    return {key: value for key, value in payload.items() if key not in EXECUTION_METADATA}


def canonical_payload_digest(
    capability_name: str,
    arguments: Mapping[str, Any] | None,
) -> str:
    projected = _project(capability_name, arguments)
    canonical = json.dumps(projected, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_effect_identity(
    target_id: str | None,
    capability_name: str,
    arguments: Mapping[str, Any] | None,
) -> str:
    canonical = json.dumps(
        {
            "target_id": (target_id or "").strip(),
            "capability": capability_name,
            "payload": canonical_payload_digest(capability_name, arguments),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
