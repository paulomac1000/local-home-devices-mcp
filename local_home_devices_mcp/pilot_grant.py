"""Operator-issued pilot mutation grants.

A grant is the typed, bounded authorization for pilot mutations
(MCP-04). It is configured by the operator as JSON in
``MCP_PILOT_MUTATION_GRANT`` and binds every mutation to an exact target
identity, device MAC, firmware build, operation, expected-before state
and payload digest, with a bounded lifetime.

One grant authorizes exactly one operation: ``max_operations`` must be 1
and larger budgets are rejected at parse time. Every consumed operation is
recorded in an operator-controlled, non-secret ledger so the refusal
survives MCP process or container restarts.

This is optimistic-concurrency evidence, NOT an atomic compare-and-swap:
the device firmware exposes no compare-and-swap primitive, so a concurrent
external change between the pre-read and the write remains possible. The
grant refuses stale identity and stale state but cannot make the remote
write atomic.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from tools.validators import ValidationError, validate_required_string, validate_sha256_hex

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_LEDGER_VERSION = 1


@dataclass(frozen=True, slots=True)
class PilotMutationGrant:
    token: str
    target_id: str
    mac: str
    firmware_build: str
    operation: str
    issued_at: str
    expires_at: str
    expected_before_sha256: str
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

    @property
    def fingerprint(self) -> str:
        """Stable non-secret identifier of this grant's binds.

        The bearer token is deliberately excluded so the persisted ledger
        never contains secret material.
        """
        binds = {
            "target_id": self.target_id,
            "mac": self.mac,
            "firmware_build": self.firmware_build,
            "operation": self.operation,
            "expected_before_sha256": self.expected_before_sha256,
            "payload_sha256": self.payload_sha256,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }
        canonical = json.dumps(binds, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_active_grant: PilotMutationGrant | None = None


def set_active_grant(grant: PilotMutationGrant | None) -> None:
    global _active_grant
    _active_grant = grant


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
        "expected_before_sha256",
    )
    missing = [
        field for field in string_fields if not isinstance(data.get(field), str) or not data[field]
    ]
    if missing:
        raise ValueError(f"{env_name} is missing binds: {sorted(missing)}")
    token = data["token"]
    if len(token) < 32:
        raise ValueError(f"{env_name} token must contain at least 32 characters")
    max_operations = data.get("max_operations", 1)
    if max_operations != 1 or isinstance(max_operations, bool):
        raise ValueError(
            f"{env_name} max_operations must be exactly 1: one grant authorizes one operation"
        )
    try:
        datetime.fromisoformat(data["issued_at"])
        datetime.fromisoformat(data["expires_at"])
    except ValueError as exc:
        raise ValueError(f"{env_name} issued_at/expires_at must be ISO datetimes") from exc
    expected_before = data.get("expected_before_sha256")
    validate_sha256_hex(expected_before, f"{env_name} expected_before_sha256")
    assert isinstance(expected_before, str)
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
        issued_at=data["issued_at"],
        expires_at=data["expires_at"],
        expected_before_sha256=expected_before,
        payload_sha256=payload_sha,
    )


class GrantConsumedError(Exception):
    pass


class LedgerUnavailableError(Exception):
    pass


class GrantLedger:
    """Persistent, non-secret record of consumed pilot grant operations.

    The ledger stores only grant fingerprints and consumed counts — never
    the bearer token. Writes are atomic (temp file + rename) under an
    exclusive flock on a sidecar lock file, and the file is created with
    0600 permissions. Any I/O failure is fail-closed: consumption is
    refused rather than allowed without a persistent record.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def _locked(self) -> int:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise LedgerUnavailableError(f"cannot open pilot grant ledger: {exc}") from exc
        return handle

    def _load(self) -> dict[str, object]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": _LEDGER_VERSION, "grants": {}}
        except OSError as exc:
            raise LedgerUnavailableError(f"cannot read pilot grant ledger: {exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LedgerUnavailableError(f"pilot grant ledger is corrupt: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("grants"), dict):
            raise LedgerUnavailableError("pilot grant ledger has an invalid structure")
        return data

    def _store(self, data: dict[str, object]) -> None:
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".pilot-ledger-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            raise LedgerUnavailableError(f"cannot write pilot grant ledger: {exc}") from exc

    def consumed_count(self, fingerprint: str) -> int:
        handle = self._locked()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            grants = self._load()["grants"]
            entry = grants.get(fingerprint) if isinstance(grants, dict) else None
            if entry is None or not isinstance(entry, dict):
                return 0
            consumed = entry.get("consumed", 0)
            return consumed if isinstance(consumed, int) else 0
        finally:
            os.close(handle)

    def record_consumption(self, fingerprint: str, consumed: int, now: str) -> None:
        handle = self._locked()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = self._load()
            data["version"] = _LEDGER_VERSION
            grants = data["grants"]
            if isinstance(grants, dict):
                grants[fingerprint] = {"consumed": consumed, "updated_at": now}
            self._store(data)
        finally:
            os.close(handle)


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
    if payload_argument is not None:
        if grant.payload_sha256 is None:
            raise ValidationError(
                "this capability carries a payload argument, so the grant must bind payload_sha256"
            )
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


def consume_operation(grant: PilotMutationGrant, ledger_path: Path | None) -> int:
    """Consume the grant's single operation and return the remaining count.

    Consumption is persisted in the operator-controlled ledger so the
    refusal survives restarts. A missing or unusable ledger is fail-closed.

    Raises:
        GrantConsumedError: When the grant's operation is already consumed.
        LedgerUnavailableError: When the ledger cannot be used.
    """
    if ledger_path is None:
        raise LedgerUnavailableError(
            "no pilot grant ledger is configured; refusing to consume the grant "
            "without a persistent record"
        )
    ledger = GrantLedger(Path(ledger_path))
    fingerprint = grant.fingerprint
    consumed = ledger.consumed_count(fingerprint)
    if consumed >= 1:
        raise GrantConsumedError(
            f"pilot grant operation already consumed "
            f"({consumed}/1; fingerprint {fingerprint[:12]}...)"
        )
    ledger.record_consumption(fingerprint, 1, datetime.now(UTC).isoformat())
    return 0
