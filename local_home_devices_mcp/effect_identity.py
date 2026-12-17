"""Canonical identity of one logical side effect.

The identity must not change when execution metadata changes: a new pilot grant,
a fresh request id, correlation/trace fields, a timeout or an equivalent
representation of the same effect cannot create a different key, otherwise an
unresolved effect could be replayed. Only the normalized target and the
operation's own payload take part.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

METADATA_KEYS = frozenset(
    {
        "operation_id",
        "idempotency_key",
        "correlation_id",
        "causation_id",
        "trace_id",
        "request_id",
        "client_request_id",
        "grant",
        "grant_token",
        "pilot_grant",
        "timeout",
        "timeout_seconds",
        "deadline",
        "retry",
        "attempt",
    }
)


def _normalize(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _normalize(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in METADATA_KEYS
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_normalize(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value.strip()
    return value


def canonical_payload_digest(arguments: Mapping[str, Any] | None) -> str:
    payload = _normalize(dict(arguments or {}))
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def canonical_effect_identity(
    target_id: str | None,
    capability_name: str,
    arguments: Mapping[str, Any] | None,
) -> str:
    canonical = json.dumps(
        {
            "target_id": (target_id or "").strip(),
            "capability": capability_name.strip(),
            "payload": canonical_payload_digest(arguments),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
