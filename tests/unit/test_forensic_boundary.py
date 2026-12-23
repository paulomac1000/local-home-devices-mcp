"""Forensic detail stays behind an operator boundary and never reaches public output."""

from __future__ import annotations

import json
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
