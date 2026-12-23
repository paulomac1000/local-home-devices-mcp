"""Authorized forensic detail for unexpected exceptions.

The public MCP boundary must stay sanitized, but an operator needs the original
cause and stack to diagnose a failure. This store keeps that detail behind an
explicit operator-controlled root, returns only an opaque ``forensic:<id>``
reference to the caller, and refuses reads without operator authority.
Records are bounded, ``0600``, confined to the root, and never written to
public responses, logs, the durable operation ledger or CI evidence.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .authority import DIAGNOSTICS_SCOPE, OperatorAuthority

REFERENCE = re.compile(r"^forensic:([0-9a-f]{32})$")
_OWNED_NAME = re.compile(r"^[0-9a-f]{32}[.]json$")
MAX_RECORD_BYTES = 64 * 1024
MAX_RECORDS = 500
RETENTION = timedelta(days=7)


class ForensicError(Exception):
    """The forensic store cannot serve the request."""


def _cause_chain(exc: BaseException) -> list[str]:
    chain: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 8:
        chain.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return chain


class ForensicStore:
    def __init__(
        self,
        root: Path,
        *,
        max_record_bytes: int = MAX_RECORD_BYTES,
        max_records: int = MAX_RECORDS,
        retention: timedelta = RETENTION,
    ) -> None:
        self.root = Path(root)
        self.max_record_bytes = max_record_bytes
        self.max_records = max_records
        self.retention = retention
        # Capacity is a shared boundary between capture and purge: eviction,
        # the post-eviction recount and the final rename run serialized so a
        # failed eviction can never silently grow the store.
        self._capacity_lock = threading.Lock()

    def _path(self, identifier: str) -> Path:
        return self.root / f"{identifier}.json"

    def _bounded_document(self, path: Path) -> dict[str, object] | None:
        """Read one store file through its file descriptor with a hard bound.

        The size check runs on the open descriptor (fstat), not on the path,
        so a path swapped between check and read cannot bypass the limit, and
        no unbounded byte count is ever read. Non-regular files, symlinks and
        over-limit files yield ``None`` (skipped), never an unbounded read.
        """
        try:
            # O_NONBLOCK: opening a FIFO with O_RDONLY would block until a
            # writer appears; non-blocking open returns immediately for every
            # file type, and the regular-file fstat check below rejects FIFOs
            # and devices deterministically instead of hanging the store.
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > self.max_record_bytes:
                return None
            payload = os.read(descriptor, info.st_size + 1)
            if len(payload) > self.max_record_bytes:
                return None
            document: dict[str, object] | None = json.loads(payload)
            return document
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        finally:
            os.close(descriptor)

    def capture(
        self,
        exc: BaseException,
        *,
        operation_id: str,
        target_id: str | None = None,
    ) -> str | None:
        """Persist the original cause and stack; return an opaque reference.

        A failure to store cannot change the public failure semantics: the
        caller gets ``None`` and keeps its sanitized error.
        """
        # Record preparation is inside the containment boundary: a hostile
        # exception __str__ or an unencodable value must not escape the
        # forensic store and change the public failure semantics.
        try:
            identifier = os.urandom(16).hex()
            record: dict[str, object] = {
                "captured_at": datetime.now(UTC).isoformat(),
                "operation_id": operation_id,
                "target_id": target_id,
                "exception_type": type(exc).__name__,
                "causes": _cause_chain(exc),
                "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
            }
            payload = json.dumps(record, sort_keys=True, default=str).encode("utf-8")
            if len(payload) > self.max_record_bytes:
                # Truncate by shrinking fields and re-serializing so the stored
                # record stays valid JSON (never slice the encoded bytes).
                trace = str(record["traceback"])
                while len(payload) > self.max_record_bytes and trace:
                    trace = trace[: len(trace) // 2]
                    record["truncated"] = True
                    record["traceback"] = trace
                    payload = json.dumps(record, sort_keys=True, default=str).encode("utf-8")
                if len(payload) > self.max_record_bytes:
                    record["causes"] = []
                    payload = json.dumps(record, sort_keys=True, default=str).encode("utf-8")
                if len(payload) > self.max_record_bytes:
                    # Final bound: collapse to the minimal skeleton and, if
                    # even that exceeds the configured limit, refuse to store
                    # the record at all — an oversized payload is never
                    # persisted as a bounded record.
                    record = {
                        "captured_at": record.get("captured_at"),
                        "operation_id": record.get("operation_id"),
                        "exception_type": record.get("exception_type"),
                        "truncated": True,
                    }
                    payload = json.dumps(record, sort_keys=True, default=str).encode("utf-8")
                    if len(payload) > self.max_record_bytes:
                        return None
        except Exception:
            return None
        try:
            with self._capacity_lock:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                if not self._enforce_capacity():
                    # Eviction failed at capacity: storing another record
                    # would grow the store without bound, so refuse.
                    return None
                descriptor, temporary = tempfile.mkstemp(dir=str(self.root), prefix=".forensic-")
                try:
                    os.fchmod(descriptor, 0o600)
                    with os.fdopen(descriptor, "wb") as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, self._path(identifier))
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(temporary)
                    raise
        except OSError:
            return None
        return f"forensic:{identifier}"

    def _owned_records(self) -> list[Path]:
        """Only files in the forensic namespace may ever be evicted or purged.

        Durable operation ledgers, pilot grants and artifact metadata may live in
        the same directory; they are not forensic-owned and are never candidates.
        """
        return sorted(
            path
            for path in self.root.iterdir()
            if path.is_file() and not path.is_symlink() and _OWNED_NAME.fullmatch(path.name)
        )

    def _enforce_capacity(self) -> bool:
        """Evict the oldest owned records to make room for one more.

        Returns ``False`` when the store is at capacity and eviction failed:
        the caller must then refuse the capture instead of growing the store
        without bound.
        """
        entries = self._owned_records()
        overflow = max(0, len(entries) - self.max_records + 1)
        for stale in entries[:overflow]:
            try:
                stale.unlink()
            except OSError:
                return False
        return not (overflow == 0 and len(entries) >= self.max_records)

    def read(self, reference: str, *, authority: OperatorAuthority) -> dict[str, object]:
        if not isinstance(authority, OperatorAuthority) or not authority.allows(DIAGNOSTICS_SCOPE):
            raise ForensicError("forensic detail requires operator authority")
        match = REFERENCE.fullmatch(reference)
        if match is None:
            raise ForensicError("forensic reference is not valid")
        target = self._path(match.group(1))
        if target.is_symlink():
            raise ForensicError("forensic reference must not be a symlink")
        try:
            resolved = target.resolve(strict=True)
        except OSError as exc:
            raise ForensicError(f"forensic detail is unavailable: {exc}") from exc
        if not resolved.is_relative_to(self.root.resolve()):
            raise ForensicError("forensic reference escapes the store")
        document = self._bounded_document(resolved)
        if document is None:
            raise ForensicError("forensic detail is unavailable or exceeds the size limit")
        if not isinstance(document, dict):
            raise ForensicError("forensic detail is not an object")
        return document

    def purge_expired(self, *, now: datetime | None = None) -> int:
        """Remove only forensic records; durable operation state is untouched.

        Every candidate is read through the bounded descriptor reader: an
        oversized, irregular or unparsable file is skipped, never read
        without bound. Purging is serialized against capture so the capacity
        boundary stays consistent under concurrent runs.
        """
        moment = now or datetime.now(UTC)
        removed = 0
        with self._capacity_lock:
            for path in self._owned_records():
                document = self._bounded_document(path)
                if not isinstance(document, dict):
                    continue
                try:
                    captured = datetime.fromisoformat(str(document.get("captured_at")))
                except ValueError:
                    continue
                if moment - captured >= self.retention:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        continue
        return removed
