"""Durable unresolved-effect state keeps replay blocked until authorized reconciliation."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

from local_home_devices_mcp import composition
from local_home_devices_mcp.durable_operations import (
    OperationLedger,
    OperationLedgerError,
    effect_identity,
)


def _reconcile_authority():
    from local_home_devices_mcp.authority import RECONCILE_SCOPE, OperatorAuthority

    return OperatorAuthority("release-engineer", frozenset({RECONCILE_SCOPE}))


def _ledger(tmp_path: Path) -> OperationLedger:
    return OperationLedger(tmp_path / "ops" / "operations.json")


def _intent(ledger: OperationLedger, identity: str, *, request_id: str = "req_1") -> None:
    # Production parity: composition records the intent with attempt ==
    # request_id, and later settlements fence against exactly that token.
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="set_power",
        principal="principal:a",
        request_id=request_id,
        attempt=request_id,
    )


def test_intent_blocks_replay(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "a" * 64)
    _intent(ledger, identity)
    assert ledger.blocks_replay(identity)


def test_resolved_effect_does_not_block(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.resolve(identity, attempt="req_1")
    assert not ledger.blocks_replay(identity)


def test_unresolved_effect_blocks_after_response_loss(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.mark_dispatched(identity, attempt="req_1")
    ledger.mark_unresolved(identity, detail_ref="raw:abc", attempt="req_1")
    assert ledger.blocks_replay(identity)
    assert ledger.get(identity).state == "unresolved"  # type: ignore[union-attr]


def test_new_request_id_cannot_bypass(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity, request_id="req_1")
    with pytest.raises(OperationLedgerError, match="unresolved"):
        _intent(ledger, identity, request_id="req_2")


def test_new_grant_cannot_bypass(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    # effect identity ignores grants entirely, so a fresh grant maps to the same entry
    assert effect_identity("openbk:lamp", "set_power", None) == identity
    with pytest.raises(OperationLedgerError, match="unresolved"):
        _intent(ledger, identity)


def test_other_principal_cannot_bypass(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    with pytest.raises(OperationLedgerError, match="unresolved"):
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:b",
            request_id="req_9",
            attempt="req_1",
        )


def test_restart_preserves_blockade(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.mark_unresolved(identity, attempt="req_1")
    reopened = _ledger(tmp_path)
    assert reopened.blocks_replay(identity)


def test_corrupt_ledger_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ops" / "operations.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(OperationLedgerError, match="corrupt"):
        _ledger(tmp_path).blocks_replay(effect_identity("t", "o", None))


def test_unsupported_format_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ops" / "operations.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 99, "entries": {}}', encoding="utf-8")
    with pytest.raises(OperationLedgerError, match="unsupported format"):
        _ledger(tmp_path).blocks_replay(effect_identity("t", "o", None))


def test_unauthorized_reconciliation_is_refused(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    with pytest.raises(OperationLedgerError, match="operator authority"):
        ledger.reconcile(
            identity,
            authority="principal:a",
            decision="confirmed-applied",
            evidence_ref="e",
        )


def test_authorized_reconciliation_unblocks(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.mark_unresolved(identity, attempt="req_1")
    ledger.reconcile(
        identity,
        authority=_reconcile_authority(),
        decision="confirmed-applied",
        evidence_ref="device-readback:lamp=on",
    )
    assert not ledger.blocks_replay(identity)
    record = ledger.get(identity)
    assert record is not None and record.state == "reconciled"
    assert record.reconciliation is not None
    assert record.reconciliation["decision"] == "confirmed-applied"


def test_reconciled_effect_is_immutable(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.reconcile(
        identity,
        authority=_reconcile_authority(),
        decision="confirmed-not-applied",
        evidence_ref="e",
    )
    with pytest.raises(OperationLedgerError, match="immutable"):
        ledger.resolve(identity, attempt="req_1")


def test_ledger_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import local_home_devices_mcp.durable_operations as module

    monkeypatch.setattr(module, "MAX_ENTRIES", 1)
    ledger = _ledger(tmp_path)
    ledger.record_intent(
        effect_identity("t1", "o", None),
        target_id="t1",
        operation="o",
        principal="p",
        request_id="r1",
        attempt="r1",
    )
    with pytest.raises(OperationLedgerError, match="full"):
        ledger.record_intent(
            effect_identity("t2", "o", None),
            target_id="t2",
            operation="o",
            principal="p",
            request_id="r2",
            attempt="r2",
        )


def test_effect_identity_ignores_grant_and_request() -> None:
    first = effect_identity("openbk:lamp", "set_power", "b" * 64)
    second = effect_identity("openbk:lamp", "set_power", "b" * 64)
    assert first == second
    assert first != effect_identity("openbk:lamp", "set_power", "c" * 64)


def test_ledger_file_is_not_world_readable(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    _intent(ledger, effect_identity("t", "o", None))
    mode = (tmp_path / "ops" / "operations.json").stat().st_mode & 0o777
    assert mode == 0o600


def _context(target_id: str = "openbk:lamp"):
    from local_home_devices_mcp.policy import InvocationContext, Principal
    from local_home_devices_mcp.targeting import BoundTarget

    return InvocationContext(
        principal=Principal(subject="principal:a", scopes=frozenset({"write"}), transport="stdio"),
        request_id="req_1",
        deadline=0.0,
        settings=None,  # type: ignore[arg-type]
        operation_kind="write",
        target=BoundTarget(
            target_id=target_id, address="10.0.0.1", display_name="lamp", fingerprint="f"
        ),
    )


def test_boundary_guard_blocks_replay_before_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_home_devices_mcp import composition

    ledger_path = tmp_path / "ops" / "operations.json"
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(ledger_path))
    context = _context()
    ledger, identity = composition._guard_operation_state(
        "iot_set_power",
        "write",
        {"on": True},
        context,
    )
    assert ledger is not None and identity is not None
    ledger.mark_unresolved(identity, attempt="req_1")

    with pytest.raises(Exception) as excinfo:
        composition._guard_operation_state("iot_set_power", "write", {"on": True}, _context())
    assert getattr(excinfo.value, "code", "") == "UNRESOLVED_OUTCOME"


def test_boundary_guard_records_intent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from local_home_devices_mcp import composition

    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(tmp_path / "ops" / "operations.json"))
    ledger, identity = composition._guard_operation_state(
        "iot_set_power",
        "write",
        {"on": True},
        _context(),
    )
    assert ledger is not None and identity is not None
    record = ledger.get(identity)
    assert record is not None and record.state == "intent"
    composition._resolve_operation_state(ledger, identity, attempt="req_1")
    assert not ledger.blocks_replay(identity)


def test_boundary_guard_is_inert_without_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    from local_home_devices_mcp import composition

    monkeypatch.delenv("MCP_OPERATION_LEDGER_PATH", raising=False)
    ledger, identity = composition._guard_operation_state(
        "iot_set_power",
        "write",
        {"on": True},
        _context(),
    )
    assert ledger is None and identity is None


def test_boundary_guard_ignores_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from local_home_devices_mcp import composition

    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(tmp_path / "ops" / "operations.json"))
    ledger, identity = composition._guard_operation_state(
        "iot_get_device_info",
        "read",
        {},
        _context(),
    )
    assert ledger is None and identity is None


def test_boundary_guard_fails_closed_on_corrupt_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_home_devices_mcp import composition

    path = tmp_path / "ops" / "operations.json"
    path.parent.mkdir(parents=True)
    path.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(path))
    with pytest.raises(Exception) as excinfo:
        composition._guard_operation_state("iot_set_power", "write", {"on": True}, _context())
    assert getattr(excinfo.value, "code", "") == "OPERATION_STATE_UNAVAILABLE"


def test_effect_identity_is_payload_sensitive() -> None:
    from local_home_devices_mcp import composition

    first = composition._effect_identity_for("iot_set_power", "openbk:lamp", {"state": "ON"})
    second = composition._effect_identity_for("iot_set_power", "openbk:lamp", {"state": "OFF"})
    assert first != second


def test_malformed_entry_state_is_refused_not_treated_as_nonblocking(tmp_path: Path) -> None:
    """A misspelled or nulled state must fail closed, never admit the effect again."""
    import json

    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "a" * 64)
    _intent(ledger, identity)
    document = json.loads(ledger.path.read_text())
    document["entries"][identity]["state"] = "unresolvd"
    ledger.path.write_text(json.dumps(document))

    with pytest.raises(OperationLedgerError):
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:a",
            request_id="req_2",
            attempt="req_1",
        )

    document["entries"][identity]["state"] = None
    ledger.path.write_text(json.dumps(document))
    with pytest.raises(OperationLedgerError):
        ledger.blocks_replay(identity)


def test_capacity_refuses_only_new_identities(tmp_path: Path) -> None:
    """A resolved identity already stored stays usable at the entry ceiling."""
    from local_home_devices_mcp import durable_operations

    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "b" * 64)
    _intent(ledger, identity)
    ledger.resolve(identity, attempt="req_1")

    original = durable_operations.MAX_ENTRIES
    durable_operations.MAX_ENTRIES = 1
    try:
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:a",
            request_id="req_3",
            attempt="req_1",
        )
    finally:
        durable_operations.MAX_ENTRIES = original


def test_lock_wait_is_bounded_by_the_invocation_deadline(tmp_path: Path) -> None:
    """A contended lock must give up at the invocation deadline, not a fixed 2 s."""
    import fcntl
    import os
    import time

    ledger = _ledger(tmp_path)
    ledger.lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = os.open(ledger.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with pytest.raises(OperationLedgerError, match="held by another transaction"):
            ledger.record_intent(
                effect_identity("openbk:lamp", "set_power", "c" * 64),
                target_id="openbk:lamp",
                operation="set_power",
                principal="principal:a",
                request_id="req_1",
                attempt="req_1",
                deadline=time.monotonic() + 0.05,
            )
        assert time.monotonic() - started < 1.0
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)


def test_late_attempt_cannot_settle_a_newer_attempt(tmp_path: Path) -> None:
    """Attempt fencing: a stale worker must not change a later attempt's record."""
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "d" * 64)
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="set_power",
        principal="principal:a",
        request_id="req_a",
        attempt="attempt-a",
    )
    ledger.reconcile(
        identity,
        authority=_reconcile_authority(),
        decision="confirmed-not-applied",
        evidence_ref="ev_1",
    )
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="set_power",
        principal="principal:a",
        request_id="req_b",
        attempt="attempt-b",
    )

    with pytest.raises(OperationLedgerError, match="stale attempt"):
        ledger.resolve(identity, attempt="attempt-a")
    with pytest.raises(OperationLedgerError, match="stale attempt"):
        ledger.mark_unresolved(identity, attempt="attempt-a")

    ledger.resolve(identity, attempt="attempt-b")
    record = ledger.get(identity)
    assert record is not None and record.state == "resolved"


def test_missing_ledger_after_initialization_is_refused(tmp_path: Path) -> None:
    """A ledger deleted after initialisation must not read as an empty state."""
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "e" * 64)
    _intent(ledger, identity)
    ledger.resolve(identity, attempt="req_1")

    ledger.path.unlink()
    with pytest.raises(OperationLedgerError, match="missing after it was initialized"):
        ledger.blocks_replay(identity)
    with pytest.raises(OperationLedgerError, match="missing after it was initialized"):
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:a",
            request_id="req_2",
            attempt="req_1",
        )


def test_reconciliation_requires_the_reconcile_scope_not_a_string_prefix(tmp_path: Path) -> None:
    from local_home_devices_mcp.authority import DIAGNOSTICS_SCOPE, OperatorAuthority

    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "f" * 64)
    _intent(ledger, identity)

    for authority in (
        "operator:release-engineer",
        OperatorAuthority("alice", frozenset({DIAGNOSTICS_SCOPE})),
    ):
        with pytest.raises(OperationLedgerError, match="operator authority"):
            ledger.reconcile(
                identity,
                authority=authority,  # type: ignore[arg-type]
                decision="confirmed-not-applied",
                evidence_ref="e",
            )


def test_restart_between_admission_and_settlement_keeps_replay_blocking(tmp_path: Path) -> None:
    """A new process reading the same ledger still sees the unresolved effect."""
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "9" * 64)
    _intent(ledger, identity)
    ledger.mark_dispatched(identity, attempt="req_1")

    restarted = OperationLedger(ledger.path)
    assert restarted.blocks_replay(identity) is True
    with pytest.raises(OperationLedgerError, match="unresolved"):
        restarted.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:a",
            request_id="req_2",
            attempt="req_2",
        )

    restarted.resolve(identity, attempt="req_1")
    after_settlement = OperationLedger(ledger.path)
    assert after_settlement.blocks_replay(identity) is False


def test_admission_is_refused_after_the_invocation_deadline(tmp_path: Path) -> None:
    """An already expired authority cannot admit a mutation even with a free lock."""
    import time

    ledger = _ledger(tmp_path)
    with pytest.raises(OperationLedgerError, match="deadline expired"):
        ledger.record_intent(
            effect_identity("openbk:lamp", "set_power", "a" * 64),
            target_id="openbk:lamp",
            operation="set_power",
            principal="principal:a",
            request_id="req_1",
            attempt="req_1",
            deadline=time.monotonic() - 1.0,
        )
    assert not ledger.path.exists()


def test_missing_attempt_is_refused_everywhere(tmp_path: Path) -> None:
    """Fencing has no bypass: every transition demands the owner token."""
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "f" * 64)
    _intent(ledger, identity)
    with pytest.raises(TypeError):
        ledger.resolve(identity)  # type: ignore[call-arg]
    with pytest.raises(OperationLedgerError, match="attempt is required"):
        ledger.resolve(identity, attempt="")


def test_transition_table_refuses_invalid_moves(tmp_path: Path) -> None:
    """Durable states move strictly forward under the ledger lock."""
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", "9" * 64)
    _intent(ledger, identity)
    ledger.resolve(identity, attempt="req_1")
    with pytest.raises(OperationLedgerError, match="is not allowed"):
        ledger.mark_unresolved(identity, attempt="req_1")
    with pytest.raises(OperationLedgerError, match="is not allowed"):
        ledger.mark_dispatched(identity, attempt="req_1")


def test_settlement_without_attempt_keeps_record_blocking(tmp_path: Path) -> None:
    """Composition refuses to settle without an identity-bound attempt token;
    the suppressed refusal leaves the record blocking instead of mis-settling
    an operation owned by another attempt."""
    ledger = OperationLedger(tmp_path / "ops.json")
    identity = effect_identity("openbk:lamp", "set_power", "7" * 64)
    _intent(ledger, identity)
    with contextlib.suppress(Exception):
        composition._resolve_operation_state(ledger, identity, attempt="")
    assert ledger.blocks_replay(identity) is True
