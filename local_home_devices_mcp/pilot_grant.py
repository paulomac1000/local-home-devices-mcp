"""Operator-issued pilot mutation grants.

A grant is the typed, bounded authorization for pilot mutations
(MCP-04). It is configured by the operator as JSON in
``MCP_PILOT_MUTATION_GRANT`` and binds every mutation to an exact target
identity, device MAC, firmware build, operation, expected-before state
and payload digest, with a bounded lifetime and operation count.

This is optimistic-concurrency evidence, NOT an atomic compare-and-swap:
the device firmware exposes no compare-and-swap primitive, so a concurrent
external change between the pre-read and the write remains possible. The
grant refuses stale identity and stale state but cannot make the remote
write atomic.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from tools.validators import ValidationError, validate_required_string, validate_sha256_hex

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class PilotMutationGrant:
    token: str
    target_id: str
    mac: str
    firmware_build: str
    operation: str
    max_operations: int
    issued_at: str
    expires_at: str
    expected_before_sha256: str | None = None
    payload_sha256: str | None = None

    def is_expired(self, now: datetime) -> bool:
        try:
            expires = datetime.fromisoformat(self.expires_at)
        except ValueError:
            return True
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return now >= expires

    def token_matches(self, candidate: str) -> bool:
        return hmac.compare_digest(self.token, candidate)


_active_grant: PilotMutationGrant | None = None
_consumed_operations = 0
_counter_lock = threading.Lock()


def set_active_grant(grant: PilotMutationGrant | None) -> None:
    global _active_grant, _consumed_operations
    with _counter_lock:
        _active_grant = grant
        _consumed_operations = 0


def get_active_grant() -> PilotMutationGrant | None:
    return _active_grant


def parse_grant(raw: str | None, env_name: str) -> PilotMutationGrant | None:
    """Parse and validate the operator grant JSON.

    Raises:
        ValueError: When the JSON is malformed or a bind is missing/invalid.
    """
    if raw is None or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{env_name} must be valid grant JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{env_name} must be a JSON object")
    string_fields = (
        "token",
        "target_id",
        "mac",
        "firmware_build",
        "operation",
        "issued_at",
        "expires_at",
    )
    missing = [
        field for field in string_fields if not isinstance(data.get(field), str) or not data[field]
    ]
    if missing:
        raise ValueError(f"{env_name} is missing binds: {sorted(missing)}")
    token = data["token"]
    if len(token) < 32:
        raise ValueError(f"{env_name} token must contain at least 32 characters")
    max_operations = data.get("max_operations")
    if (
        not isinstance(max_operations, int)
        or isinstance(max_operations, bool)
        or max_operations < 1
    ):
        raise ValueError(f"{env_name} max_operations must be a positive integer")
    try:
        datetime.fromisoformat(data["issued_at"])
        datetime.fromisoformat(data["expires_at"])
    except ValueError as exc:
        raise ValueError(f"{env_name} issued_at/expires_at must be ISO datetimes") from exc
    expected_before = data.get("expected_before_sha256")
    if expected_before is not None:
        validate_sha256_hex(expected_before, f"{env_name} expected_before_sha256")
    payload_sha = data.get("payload_sha256")
    if payload_sha is not None:
        validate_sha256_hex(payload_sha, f"{env_name} payload_sha256")
    return PilotMutationGrant(
        token=token,
        target_id=validate_required_string(data["target_id"], f"{env_name} target_id"),
        mac=validate_required_string(data["mac"], f"{env_name} mac"),
        firmware_build=validate_required_string(
            data["firmware_build"], f"{env_name} firmware_build"
        ),
        operation=validate_required_string(data["operation"], f"{env_name} operation"),
        max_operations=max_operations,
        issued_at=data["issued_at"],
        expires_at=data["expires_at"],
        expected_before_sha256=expected_before,
        payload_sha256=payload_sha,
    )


class GrantConsumedError(Exception):
    pass


def check_token(candidate: object, grant: PilotMutationGrant) -> None:
    if not isinstance(candidate, str) or not grant.token_matches(candidate):
        raise ValidationError("pilot grant token does not match the operator-issued grant")


def check_not_expired(grant: PilotMutationGrant, now: datetime) -> None:
    if grant.is_expired(now):
        raise ValidationError("pilot grant has expired; request a fresh operator grant")


def check_argument_bind(
    grant: PilotMutationGrant,
    arguments: dict[str, object],
    *,
    expected_before_argument: str,
    payload_argument: str | None,
) -> None:
    if grant.expected_before_sha256 is not None:
        supplied = arguments.get(expected_before_argument)
        if isinstance(supplied, bool) or supplied is None:
            digest = None
        elif isinstance(supplied, int):
            digest = hashlib.sha256(str(supplied).encode("utf-8")).hexdigest()
        elif isinstance(supplied, str) and _SHA256_HEX_RE.match(supplied.strip().lower()):
            # Pre-computed digest arguments (expected_current_sha256) compare
            # digest-to-digest directly.
            digest = supplied.strip().lower()
        else:
            digest = hashlib.sha256(str(supplied).encode("utf-8")).hexdigest()
        if digest is None or digest != grant.expected_before_sha256:
            raise ValidationError(
                f"{expected_before_argument} does not match the grant's expected-before bind"
            )
    if grant.payload_sha256 is not None and payload_argument is not None:
        if payload_argument not in arguments:
            raise ValidationError(f"grant binds payload {payload_argument!r} which is missing")
        payload = arguments[payload_argument]
        if isinstance(payload, bool) or not isinstance(payload, (str, int)):
            raise ValidationError(f"{payload_argument} must be a string or integer")
        digest = hashlib.sha256(str(payload).encode("utf-8")).hexdigest()
        if digest != grant.payload_sha256:
            raise ValidationError(
                f"{payload_argument} digest does not match the grant's payload bind"
            )


def consume_operation(grant: PilotMutationGrant) -> int:
    """Consume one grant operation and return the remaining count.

    Raises:
        GrantConsumedError: When the grant's operation budget is exhausted.
    """
    global _consumed_operations
    with _counter_lock:
        if _consumed_operations >= grant.max_operations:
            raise GrantConsumedError(
                f"pilot grant operation budget exhausted "
                f"({_consumed_operations}/{grant.max_operations})"
            )
        _consumed_operations += 1
        return grant.max_operations - _consumed_operations
