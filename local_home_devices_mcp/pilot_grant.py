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

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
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
    if type(max_operations) is not int or max_operations != 1:
        raise ValueError(
            f"{env_name} max_operations must be the integer 1: one grant "
            "authorizes exactly one operation"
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
    the bearer token. Consumption is atomic: one exclusive flock is held
    across load -> check -> record -> fsync/replace, so concurrent
    consumers (including across processes) see exactly one winner. The
    file is created with 0600 permissions and any failure is fail-closed:
    an unusable or corrupt ledger refuses consumption instead of allowing
    an unrecorded mutation.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def _locked(self) -> int:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            return os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise LedgerUnavailableError(f"cannot open pilot grant ledger: {exc}") from exc

    @staticmethod
    def _validate_entry(entry: object, fingerprint: str) -> int:
        if not isinstance(entry, dict):
            raise LedgerUnavailableError(
                f"pilot grant ledger entry for {fingerprint[:12]}... is not an object"
            )
        consumed = entry.get("consumed")
        if type(consumed) is not int:
            raise LedgerUnavailableError(
                f"pilot grant ledger entry for {fingerprint[:12]}... has a "
                "non-integer consumed count"
            )
        if consumed < 0:
            # A negative count would let the next call record 0 and run
            # again, defeating the one-shot budget (review thread
            # PRRT_kwDOSSqfeM6-GH_J). A present invalid record fails
            # closed; only a genuinely absent key allows first use.
            raise LedgerUnavailableError(
                f"pilot grant ledger entry for {fingerprint[:12]}... has a negative consumed count"
            )
        return consumed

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

    def _write_tmp(self, data: dict[str, object]) -> str:
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".pilot-ledger-", suffix=".tmp"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            return tmp_name
        except OSError as exc:
            raise LedgerUnavailableError(f"cannot write pilot grant ledger: {exc}") from exc

    def consumed_count(self, fingerprint: str) -> int:
        handle = self._locked()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            grants = self._load()["grants"]
            entry = grants.get(fingerprint) if isinstance(grants, dict) else None
            return self._validate_entry(entry, fingerprint) if entry is not None else 0
        finally:
            os.close(handle)

    def consume_once(
        self,
        fingerprint: str,
        now: str,
        *,
        deadline: float | None = None,
        expires_at: datetime | None = None,
    ) -> int:
        """Atomically consume one operation under a single exclusive lock.

        Holds the flock across load -> check -> record -> fsync/replace so
        two concurrent consumers (same or different processes) cannot both
        succeed. Returns the consumed count (always 1 for a valid grant).

        The lock acquisition is bounded by ``deadline`` (a monotonic
        timestamp): contention is retried with a short sleep until the
        deadline passes, so a contended consumer can never wait forever, and
        the acquisition loop runs only inside a worker thread (the caller
        hops off the event loop). ``deadline=None`` keeps a single
        blocking attempt for direct operator tooling.

        Raises:
            GrantConsumedError: The grant's operation is already consumed.
            LedgerUnavailableError: The ledger is unusable or corrupt.
            GrantExpiredError: The grant expired while the lock was contended.
        """
        handle = self._locked()
        tmp_name: str | None = None
        try:
            _acquire_exclusive(handle, deadline)
            # Authority may lapse while the lock was contended: the expiry
            # check runs INSIDE the critical section, so an expired grant can
            # never be recorded as consumed.
            if expires_at is not None and datetime.now(UTC) >= expires_at:
                raise ValidationError("pilot grant has expired; request a fresh operator grant")
            data = self._load()
            grants = data["grants"]
            if not isinstance(grants, dict):
                raise LedgerUnavailableError("pilot grant ledger has an invalid structure")
            entry = grants.get(fingerprint)
            consumed = self._validate_entry(entry, fingerprint) if entry is not None else 0
            if consumed >= 1:
                raise GrantConsumedError(
                    f"pilot grant operation already consumed "
                    f"({consumed}/1; fingerprint {fingerprint[:12]}...)"
                )
            grants[fingerprint] = {"consumed": consumed + 1, "updated_at": now}
            data["version"] = _LEDGER_VERSION
            tmp_name = self._write_tmp(data)
            try:
                os.replace(tmp_name, self.path)
            except OSError as exc:
                raise LedgerUnavailableError(f"cannot write pilot grant ledger: {exc}") from exc
            tmp_name = None
            os.chmod(self.path, 0o600)
            return consumed + 1
        finally:
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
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


LOCK_MAX_WAIT_SECONDS = 2.0
LOCK_RETRY_SLEEP_SECONDS = 0.05


def _acquire_exclusive(handle: int, deadline: float | None) -> None:
    """Acquire LOCK_EX without blocking the caller indefinitely.

    ``deadline=None`` performs one blocking acquisition (operator tooling).
    Otherwise contention is retried until the monotonic deadline; the caller
    must also re-check grant expiry inside the lock, so a consumer that
    contended past its authority fails closed instead of burning the slot.
    """
    if deadline is None:
        fcntl.flock(handle, fcntl.LOCK_EX)
        return
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise LedgerUnavailableError(
                    "pilot grant ledger is contended; consumption window expired"
                ) from None
            time.sleep(LOCK_RETRY_SLEEP_SECONDS)


def consume_operation(
    grant: PilotMutationGrant,
    ledger_path: Path | None,
    *,
    now: datetime | None = None,
    wait_deadline: float | None = None,
) -> int:
    """Consume the grant's single operation and return the consumed count.

    Consumption is atomic under one exclusive flock and persisted in the
    operator-controlled ledger so the refusal survives restarts. A missing
    or unusable ledger is fail-closed. The wait for a contended ledger is
    bounded by the grant's remaining authority (at most
    ``LOCK_MAX_WAIT_SECONDS``), and expiry is re-checked inside the lock:
    a grant that expires while the consumer waits is refused, never recorded.

    Raises:
        GrantConsumedError: The grant's operation is already consumed.
        LedgerUnavailableError: The ledger cannot be used or stayed contended.
    """
    if ledger_path is None:
        raise LedgerUnavailableError(
            "no pilot grant ledger is configured; refusing to consume the grant "
            "without a persistent record"
        )
    reference = now if now is not None else datetime.now(UTC)
    expires = datetime.fromisoformat(grant.expires_at)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    remaining = (expires - reference).total_seconds()
    deadline = time.monotonic() + max(0.0, min(LOCK_MAX_WAIT_SECONDS, remaining))
    if wait_deadline is not None:
        # The invocation deadline is an absolute monotonic timestamp: a
        # caller whose budget is shorter than the grant's remaining
        # authority must not wait longer than its own deadline.
        deadline = min(deadline, float(wait_deadline))
    return GrantLedger(Path(ledger_path)).consume_once(
        grant.fingerprint,
        reference.isoformat(),
        deadline=deadline,
        expires_at=expires,
    )
