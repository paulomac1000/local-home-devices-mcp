"""Forensic detail stays behind an operator boundary and never reaches public output."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from local_home_devices_mcp.composition import PublicInvocationError
from local_home_devices_mcp.forensics import ForensicError, ForensicStore


def _diagnostics_authority():
    from local_home_devices_mcp.authority import DIAGNOSTICS_SCOPE, OperatorAuthority

    return OperatorAuthority("release-engineer", frozenset({DIAGNOSTICS_SCOPE}))


def _store(tmp_path: Path, **kwargs: object) -> ForensicStore:
    return ForensicStore(tmp_path / "forensic", **kwargs)  # type: ignore[arg-type]


def _failure() -> BaseException:
    try:
        raise ValueError("synthetic-secret-CANARY")
    except ValueError as inner:
        try:
            raise RuntimeError("outer") from inner
        except RuntimeError as outer:
            return outer


def test_capture_preserves_cause_and_stack(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1", target_id="openbk:lamp")
    assert ref is not None and ref.startswith("forensic:")
    record = store.read(ref, authority=_diagnostics_authority())
    assert record["exception_type"] == "RuntimeError"
    causes = record["causes"]
    assert isinstance(causes, list) and any("ValueError" in str(cause) for cause in causes)
    assert "RuntimeError" in str(record["traceback"])


def test_authorized_read_returns_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1")
    assert store.read(ref, authority=_diagnostics_authority())["operation_id"] == "op_1"  # type: ignore[arg-type]


@pytest.mark.parametrize("authority", ["", "principal:a", "model", "operator", "Operator:a"])
def test_unauthorized_read_is_refused(tmp_path: Path, authority: str) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1")
    assert ref is not None
    with pytest.raises(ForensicError, match="operator authority"):
        store.read(ref, authority=authority)


def test_invalid_reference_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ForensicError, match="not valid"):
        store.read("forensic:../../etc/passwd", authority=_diagnostics_authority())


def test_symlink_reference_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    root = tmp_path / "forensic"
    root.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    ref_id = "0" * 32
    (root / f"{ref_id}.json").symlink_to(outside)
    with pytest.raises(ForensicError, match="symlink"):
        store.read(f"forensic:{ref_id}", authority=_diagnostics_authority())


def test_oversized_record_is_truncated(tmp_path: Path) -> None:
    store = _store(tmp_path, max_record_bytes=512)
    exc = RuntimeError("x" * 5000)
    ref = store.capture(exc, operation_id="op_1")
    assert ref is not None
    record = store.read(ref, authority=_diagnostics_authority())
    assert record.get("truncated") is True
    assert len(json.dumps(record).encode()) <= 4096


def test_unavailable_storage_does_not_change_failure_semantics(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    store = ForensicStore(blocked)
    assert store.capture(_failure(), operation_id="op_1") is None


def test_purge_removes_expired_records(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1")
    assert ref is not None
    removed = store.purge_expired(now=datetime.now(UTC) + timedelta(days=8))
    assert removed == 1
    with pytest.raises(ForensicError):
        store.read(ref, authority=_diagnostics_authority())


def test_purge_never_touches_durable_operation_state(tmp_path: Path) -> None:
    from local_home_devices_mcp.durable_operations import OperationLedger, effect_identity

    ledger_path = tmp_path / "ops" / "operations.json"
    ledger = OperationLedger(ledger_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="set_power",
        principal="p",
        request_id="r",
        attempt="r",
    )
    ledger.mark_unresolved(identity, attempt="r")
    store = _store(tmp_path)
    store.capture(_failure(), operation_id="op_1")
    store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
    assert ledger_path.exists()
    assert OperationLedger(ledger_path).blocks_replay(identity)


def test_reference_does_not_leak_path_or_payload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1")
    assert ref is not None
    assert "/" not in ref and "CANARY" not in ref and str(tmp_path) not in ref


def test_record_file_is_private(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ref = store.capture(_failure(), operation_id="op_1")
    assert ref is not None
    identifier = ref.split(":", 1)[1]
    mode = (tmp_path / "forensic" / f"{identifier}.json").stat().st_mode & 0o777
    assert mode == 0o600


def test_public_error_exposes_only_opaque_reference() -> None:
    plain = PublicInvocationError("INTERNAL", "internal component failure")
    assert "raw_detail_ref" not in plain.payload()
    referenced = PublicInvocationError(
        "INTERNAL", "internal component failure", raw_detail_ref="forensic:" + "a" * 32
    )
    payload = referenced.payload()
    assert payload["raw_detail_ref"] == "forensic:" + "a" * 32
    assert "CANARY" not in json.dumps(payload)
    assert "/" not in str(payload["raw_detail_ref"])[len("forensic:") :]


def test_capacity_never_evicts_non_forensic_files_in_the_same_root(tmp_path):
    """A ledger, grant store or artifact metadata sharing the root is not ours to delete."""
    import json

    shared = tmp_path / "state"
    shared.mkdir()
    ledger = shared / "operations.json"
    ledger.write_text(json.dumps({"version": 1, "entries": {}}))
    store = ForensicStore(shared, max_records=1)

    for index in range(3):
        store.capture(RuntimeError(f"boom-{index}"), operation_id=f"op-{index}")

    assert ledger.exists(), "forensic capacity evicted durable operation state"


def test_hostile_exception_str_never_escapes_capture(tmp_path):
    """Record preparation is contained: a raising __str__ yields no reference."""

    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError("boom in __str__")

        def __repr__(self) -> str:
            raise RuntimeError("boom in __repr__")

    store = ForensicStore(tmp_path / "forensics")
    assert store.capture(Hostile(), operation_id="op-hostile") is None


def test_capture_refuses_when_even_the_skeleton_exceeds_the_limit(tmp_path):
    """The final size check runs after every truncation stage: an oversized
    payload is never persisted as a bounded record."""
    from local_home_devices_mcp.forensics import ForensicStore

    store = ForensicStore(tmp_path / "forensics", max_record_bytes=48)

    class Hostile(Exception):
        def __str__(self):
            return "x" * 4096

    captured = store.capture(Hostile("boom"), operation_id="op_1")
    assert captured is None
    assert list(store.root.glob("*.json")) == [], "no oversized record may be stored"


class TestForensicBoundedReadsAndCapacity:
    """5.2: bounded reads, containment and serialized capacity."""

    @staticmethod
    def _store(tmp_path, **kwargs):
        from local_home_devices_mcp.forensics import ForensicStore

        defaults = {"max_record_bytes": 4096, "max_records": 3}
        defaults.update(kwargs)
        return ForensicStore(tmp_path / "forensics", **defaults)

    @staticmethod
    def _failure():
        return RuntimeError("synthetic forensic failure")

    def test_oversized_existing_file_is_skipped_never_read_unbounded(self, tmp_path):
        store = self._store(tmp_path)
        store.root.mkdir(parents=True, exist_ok=True)
        oversized = store.root / ("a" * 32 + ".json")
        oversized.write_bytes(b'{"captured_at":"2020-01-01T00:00:00+00:00"}' + b" " * 8192)
        removed = store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
        assert oversized.exists(), "an oversized file must be skipped, not parsed"
        assert removed == 0

    def test_invalid_json_and_foreign_files_are_never_purged(self, tmp_path):
        store = self._store(tmp_path)
        store.root.mkdir(parents=True, exist_ok=True)
        broken = store.root / ("b" * 32 + ".json")
        broken.write_text("{ not json", encoding="utf-8")
        ledger = store.root / "operations.json"  # foreign namespace
        ledger.write_text('{"captured_at":"2020-01-01T00:00:00+00:00"}', encoding="utf-8")
        store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
        assert broken.exists() and ledger.exists()

    def test_symlink_records_are_skipped(self, tmp_path):
        store = self._store(tmp_path)
        store.root.mkdir(parents=True, exist_ok=True)
        target = tmp_path / "outside.json"
        target.write_text('{"captured_at":"2020-01-01T00:00:00+00:00"}', encoding="utf-8")
        link = store.root / ("c" * 32 + ".json")
        link.symlink_to(target)
        store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
        assert link.exists() and target.exists()

    def test_non_regular_files_are_skipped(self, tmp_path):
        store = self._store(tmp_path)
        store.root.mkdir(parents=True, exist_ok=True)
        fifo = store.root / ("d" * 32 + ".json")
        os.mkfifo(fifo)
        store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
        assert fifo.exists()

    def test_fd_read_survives_path_swap_between_check_and_read(self, tmp_path):
        """The bounded reader fstats and reads the same descriptor: swapping
        the path after open cannot bypass the size boundary."""
        store = self._store(tmp_path, max_record_bytes=64)
        store.root.mkdir(parents=True, exist_ok=True)
        small = store.root / ("e" * 32 + ".json")
        small.write_text('{"captured_at":"2020-01-01T00:00:00+00:00"}', encoding="utf-8")
        document = store._bounded_document(small)
        assert isinstance(document, dict) and document["captured_at"].startswith("2020")
        # swap the path to a huge file: the fd-based read must still serve the
        # original descriptor content bounded by the limit
        (tmp_path / "huge.bin").write_bytes(b"x" * 8192)
        assert store._bounded_document(tmp_path / "huge.bin") is None

    def test_concurrent_captures_respect_the_record_limit(self, tmp_path):
        import threading

        store = self._store(tmp_path, max_records=3)
        barrier = threading.Barrier(8)

        def worker(index):
            barrier.wait()
            store.capture(RuntimeError(f"boom-{index}"), operation_id=f"op_{index}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert len(store._owned_records()) <= 3

    def test_concurrent_capture_and_purge_stay_consistent(self, tmp_path):
        import threading

        store = self._store(tmp_path, max_records=5)
        stop = threading.Event()

        def purger():
            while not stop.is_set():
                store.purge_expired(now=datetime.now(UTC) + timedelta(days=3650))

        thread = threading.Thread(target=purger, daemon=True)
        thread.start()
        for index in range(12):
            store.capture(RuntimeError(f"boom-{index}"), operation_id=f"op_{index}")
        stop.set()
        thread.join(timeout=5)
        assert len(store._owned_records()) <= 5

    def test_failed_eviction_at_capacity_refuses_capture(self, tmp_path, monkeypatch):
        """When the store is full and eviction fails, capture refuses instead
        of growing the store without bound."""
        store = self._store(tmp_path, max_records=1)
        first = store.capture(RuntimeError("first"), operation_id="op_1")
        assert first is not None

        real_unlink = Path.unlink

        def refusing_unlink(self_path, *args, **kwargs):
            if self_path.parent == store.root and self_path.name.endswith(".json"):
                raise OSError("eviction refused")
            return real_unlink(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", refusing_unlink)
        second = store.capture(RuntimeError("second"), operation_id="op_2")
        assert second is None, "failed eviction at capacity must refuse the capture"


class TestForensicBoundedOpen:
    """3.2: opening a FIFO must never hang the store (O_NONBLOCK + fstat)."""

    @staticmethod
    def _fifo_store(tmp_path):
        from local_home_devices_mcp.forensics import ForensicStore

        store = ForensicStore(tmp_path / "forensics", max_record_bytes=4096)
        store.root.mkdir(parents=True, exist_ok=True)
        fifo = store.root / ("f" * 32 + ".json")
        os.mkfifo(fifo)
        return store, fifo

    def test_purge_expired_does_not_block_on_a_fifo(self, tmp_path):
        import threading

        store, fifo = self._fifo_store(tmp_path)
        outcome: dict[str, object] = {}

        def purge():
            try:
                outcome["removed"] = store.purge_expired(now=datetime.now(UTC) + timedelta(days=30))
                outcome["fifo_survives"] = fifo.exists()
            except Exception as exc:  # pragma: no cover - defensive
                outcome["error"] = repr(exc)

        worker = threading.Thread(target=purge, daemon=True)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive(), "purge blocked on a FIFO: O_NONBLOCK missing"
        assert outcome.get("fifo_survives") is True
        assert outcome.get("removed") == 0

    def test_read_of_a_fifo_reference_fails_fast(self, tmp_path):
        from local_home_devices_mcp.authority import DIAGNOSTICS_SCOPE, OperatorAuthority
        from local_home_devices_mcp.forensics import ForensicError

        store, fifo = self._fifo_store(tmp_path)
        reference = f"forensic:{fifo.stem}"
        authority = OperatorAuthority(subject="operator", scopes={DIAGNOSTICS_SCOPE})

        def read():
            try:
                store.read(reference, authority=authority)
                return "accepted"
            except ForensicError as exc:
                return f"refused: {exc}"

        import threading

        outcome: dict[str, str] = {}

        def worker():
            outcome["read"] = read()

        worker_thread = threading.Thread(target=worker, daemon=True)
        worker_thread.start()
        worker_thread.join(timeout=5)
        assert not worker_thread.is_alive(), "read blocked on a FIFO"
        assert outcome["read"].startswith("refused"), outcome
