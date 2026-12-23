"""Durable, non-secret state for unresolved side effects.

A mutation may reach the device and still lose its response. Without a durable
record the next call would re-dispatch the same effect. This ledger records the
intent before dispatch and keeps the effect replay-blocking until an authorized
reconciliation decides the outcome; it is never removed by cleanup, retention
expiry, a new grant, a new request id, or a process/container restart.

The store follows the pilot-grant ledger pattern: one exclusive ``flock`` per
mutation, atomic ``os.replace`` plus ``fsync``, ``0600`` files, and fail-closed
behaviour for corrupt or unavailable state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .authority import RECONCILE_SCOPE, OperatorAuthority

LEDGER_VERSION = 1
LOCK_TIMEOUT_SECONDS = 2.0
MAX_ENTRIES = 10_000

# Durable operation states form a strictly forward-moving table: transitions
# are validated atomically under the ledger lock, and reconciled records are
# immutable.
_ALL_STATES = frozenset({"intent", "dispatched", "unresolved", "resolved", "reconciled"})
ALLOWED_TRANSITIONS = {
    "intent": frozenset({"dispatched", "unresolved", "resolved"}),
    "dispatched": frozenset({"unresolved", "resolved"}),
    "unresolved": frozenset({"resolved"}),
    "resolved": frozenset(),
    "reconciled": frozenset(),
}


def _require_attempt(attempt: str) -> str:
    if not isinstance(attempt, str) or not attempt.strip():
        raise OperationLedgerError("attempt is required for every operation transition")
    return attempt


BLOCKING_STATES = frozenset({"intent", "dispatched", "unresolved"})
KNOWN_STATES = frozenset({"intent", "dispatched", "unresolved", "resolved", "reconciled"})


class OperationLedgerError(Exception):
    """The ledger cannot be used; callers must fail closed."""


def effect_identity(target_id: str, operation: str, payload_sha256: str | None) -> str:
    """Return the canonical identity of one logical side effect.

    The identity deliberately excludes the grant, request id, correlation id and
    principal, so a new grant or a fresh request cannot bypass an unresolved
    effect for the same target, operation and payload.
    """
    canonical = json.dumps(
        {"target_id": target_id, "operation": operation, "payload_sha256": payload_sha256},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OperationRecord:
    state: str
    target_id: str
    operation: str
    principal: str
    request_id: str
    updated_at: str
    detail_ref: str | None = None
    reconciliation: dict[str, str] | None = None

    @property
    def blocks_replay(self) -> bool:
        return self.state in BLOCKING_STATES


class OperationLedger:
    """Persistent replay-blocking state keyed by effect identity."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.initialized_path = self.path.with_name(self.path.name + ".initialized")

    # -- plumbing ---------------------------------------------------------
    @contextlib.contextmanager
    def _exclusive(self, deadline: float | None = None) -> Iterator[None]:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:  # pragma: no cover - defensive
            raise OperationLedgerError(f"cannot open operation ledger lock: {exc}") from exc
        try:
            import fcntl
            import time as _time

            now = _time.monotonic()
            if deadline is not None and now >= deadline:
                raise OperationLedgerError(
                    "invocation deadline expired before durable state could be updated"
                )
            give_up = now + LOCK_TIMEOUT_SECONDS
            if deadline is not None:
                give_up = min(give_up, deadline)
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if deadline is not None and _time.monotonic() >= deadline:
                        raise OperationLedgerError(
                            "invocation deadline expired while acquiring the ledger lock"
                        )
                    break
                except BlockingIOError:
                    if _time.monotonic() >= give_up:
                        raise OperationLedgerError(
                            "operation ledger lock is held by another transaction"
                        ) from None
                    _time.sleep(0.005)
            yield
        finally:
            with contextlib.suppress(OSError):
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)

    def _load(self) -> dict[str, dict[str, object]]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            if self.initialized_path.exists():
                raise OperationLedgerError(
                    "operation ledger is missing after it was initialized; "
                    "refusing to treat it as empty"
                ) from None
            return {}
        except OSError as exc:
            raise OperationLedgerError(f"operation ledger is unreadable: {exc}") from exc
        try:
            document = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise OperationLedgerError(f"operation ledger is corrupt: {exc}") from exc
        if not isinstance(document, dict) or document.get("version") != LEDGER_VERSION:
            raise OperationLedgerError("operation ledger has an unsupported format")
        entries = document.get("entries")
        if not isinstance(entries, dict):
            raise OperationLedgerError("operation ledger entries are not an object")
        for identity, entry in entries.items():
            if not isinstance(identity, str) or not isinstance(entry, dict):
                raise OperationLedgerError("operation ledger holds a malformed entry")
            state = entry.get("state")
            if not isinstance(state, str) or state not in KNOWN_STATES:
                raise OperationLedgerError(
                    f"operation ledger holds an unknown state for {identity!r}"
                )
            for field in ("target_id", "operation", "principal", "request_id", "updated_at"):
                if not isinstance(entry.get(field), str) or not entry[field]:
                    raise OperationLedgerError(
                        f"operation ledger entry {identity!r} is missing {field}"
                    )
            detail_ref = entry.get("detail_ref")
            if detail_ref is not None and not isinstance(detail_ref, str):
                raise OperationLedgerError(
                    f"operation ledger entry {identity!r} has a malformed detail_ref"
                )
            reconciliation = entry.get("reconciliation")
            if reconciliation is not None and not (
                isinstance(reconciliation, dict)
                and all(
                    isinstance(key, str) and isinstance(value, str)
                    for key, value in reconciliation.items()
                )
            ):
                raise OperationLedgerError(
                    f"operation ledger entry {identity!r} has malformed reconciliation"
                )
        return entries

    def _store(self, entries: dict[str, dict[str, object]]) -> None:
        payload = json.dumps(
            {"version": LEDGER_VERSION, "entries": entries}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor, temporary = tempfile.mkstemp(dir=str(self.path.parent), prefix=".ops-")
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.path)
                if not self.initialized_path.exists():
                    marker = os.open(
                        self.initialized_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                    )
                    os.close(marker)
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
                raise
        except OSError as exc:
            raise OperationLedgerError(f"operation ledger is not writable: {exc}") from exc

    @staticmethod
    def _record(entry: dict[str, object]) -> OperationRecord:
        raw_detail = entry.get("detail_ref")
        raw_reconciliation = entry.get("reconciliation")
        reconciliation: dict[str, str] | None = None
        if isinstance(raw_reconciliation, dict):
            reconciliation = {str(key): str(value) for key, value in raw_reconciliation.items()}
        return OperationRecord(
            state=str(entry.get("state", "")),
            target_id=str(entry.get("target_id", "")),
            operation=str(entry.get("operation", "")),
            principal=str(entry.get("principal", "")),
            request_id=str(entry.get("request_id", "")),
            updated_at=str(entry.get("updated_at", "")),
            detail_ref=raw_detail if isinstance(raw_detail, str) else None,
            reconciliation=reconciliation,
        )

    # -- operations -------------------------------------------------------
    def record_intent(
        self,
        identity: str,
        *,
        target_id: str,
        operation: str,
        principal: str,
        request_id: str,
        attempt: str,
        deadline: float | None = None,
    ) -> None:
        """Persist the intent before dispatch; refuse when the effect is blocking.

        The attempt is mandatory: every later transition is fenced against it,
        so no caller can mutate an operation it does not own by omitting the
        identity token.
        """
        attempt = _require_attempt(attempt)
        with self._exclusive(deadline):
            entries = self._load()
            existing = entries.get(identity)
            if isinstance(existing, dict) and self._record(existing).blocks_replay:
                raise OperationLedgerError(
                    "effect identity already has an unresolved operation; reconcile it first"
                )
            if identity not in entries and len(entries) >= MAX_ENTRIES:
                raise OperationLedgerError("operation ledger is full; refusing a new intent")
            entries[identity] = {
                "state": "intent",
                "target_id": target_id,
                "operation": operation,
                "principal": principal,
                "request_id": request_id,
                "attempt": attempt,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self._store(entries)

    def mark_dispatched(
        self, identity: str, *, attempt: str, deadline: float | None = None
    ) -> None:
        self._transition(identity, "dispatched", attempt=attempt, deadline=deadline)

    def mark_unresolved(
        self,
        identity: str,
        *,
        detail_ref: str | None = None,
        attempt: str,
        deadline: float | None = None,
    ) -> None:
        self._transition(
            identity, "unresolved", detail_ref=detail_ref, attempt=attempt, deadline=deadline
        )

    def resolve(self, identity: str, *, attempt: str, deadline: float | None = None) -> None:
        self._transition(identity, "resolved", attempt=attempt, deadline=deadline)

    def _transition(
        self,
        identity: str,
        state: str,
        *,
        detail_ref: str | None = None,
        attempt: str,
        deadline: float | None = None,
    ) -> None:
        # Attempt fencing is unconditional: the owner token is always present
        # (record_intent stores it) and transitions cannot bypass the check by
        # omitting the attempt, so a late update from an earlier attempt can
        # never change a record a later attempt owns.
        attempt = _require_attempt(attempt)
        allowed = ALLOWED_TRANSITIONS.get(state)
        if allowed is None or state not in _ALL_STATES:
            raise OperationLedgerError(f"unknown operation state: {state!r}")
        with self._exclusive(deadline):
            entries = self._load()
            entry = entries.get(identity)
            if not isinstance(entry, dict):
                raise OperationLedgerError("unknown effect identity")
            owner = entry.get("attempt")
            if owner != attempt:
                raise OperationLedgerError(
                    "stale attempt cannot change an operation owned by a later attempt"
                )
            current = self._record(entry).state
            if current == "reconciled":
                raise OperationLedgerError("reconciled effects are immutable")
            if state not in ALLOWED_TRANSITIONS.get(current, frozenset()):
                raise OperationLedgerError(
                    f"operation transition {current!r} -> {state!r} is not allowed"
                )
            entry["state"] = state
            entry["updated_at"] = datetime.now(UTC).isoformat()
            if detail_ref is not None:
                entry["detail_ref"] = detail_ref
            self._store(entries)

    def get(self, identity: str, *, deadline: float | None = None) -> OperationRecord | None:
        with self._exclusive(deadline):
            entry = self._load().get(identity)
            return self._record(entry) if isinstance(entry, dict) else None

    def blocks_replay(self, identity: str, *, deadline: float | None = None) -> bool:
        record = self.get(identity, deadline=deadline)
        return bool(record and record.blocks_replay)

    def reconcile(
        self,
        identity: str,
        *,
        authority: OperatorAuthority,
        decision: str,
        evidence_ref: str,
    ) -> None:
        """Authorized reconciliation: only a scoped operator authority may decide."""
        if not isinstance(authority, OperatorAuthority) or not authority.allows(RECONCILE_SCOPE):
            raise OperationLedgerError("reconciliation requires explicit operator authority")
        if decision not in {"confirmed-applied", "confirmed-not-applied"}:
            raise OperationLedgerError("reconciliation decision is not supported")
        with self._exclusive():
            entries = self._load()
            entry = entries.get(identity)
            if not isinstance(entry, dict):
                raise OperationLedgerError("unknown effect identity")
            entry["state"] = "reconciled"
            entry["updated_at"] = datetime.now(UTC).isoformat()
            entry["reconciliation"] = {
                "authority": authority.subject,
                "decision": decision,
                "evidence_ref": evidence_ref,
                "at": datetime.now(UTC).isoformat(),
            }
            self._store(entries)
