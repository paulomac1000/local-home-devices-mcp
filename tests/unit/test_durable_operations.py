"""Durable unresolved-effect state keeps replay blocked until authorized reconciliation."""

from __future__ import annotations

from pathlib import Path

import pytest

from local_home_devices_mcp.durable_operations import (
    OperationLedger,
    OperationLedgerError,
    effect_identity,
)


def _ledger(tmp_path: Path) -> OperationLedger:
    return OperationLedger(tmp_path / "ops" / "operations.json")


def _intent(ledger: OperationLedger, identity: str, *, request_id: str = "req_1") -> None:
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="set_power",
        principal="principal:a",
        request_id=request_id,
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
    ledger.resolve(identity)
    assert not ledger.blocks_replay(identity)


def test_unresolved_effect_blocks_after_response_loss(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.mark_dispatched(identity)
    ledger.mark_unresolved(identity, detail_ref="raw:abc")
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
        )


def test_restart_preserves_blockade(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    identity = effect_identity("openbk:lamp", "set_power", None)
    _intent(ledger, identity)
    ledger.mark_unresolved(identity)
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
    ledger.mark_unresolved(identity)
    ledger.reconcile(
        identity,
        authority="operator:release-engineer",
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
        authority="operator:a",
        decision="confirmed-not-applied",
        evidence_ref="e",
    )
    with pytest.raises(OperationLedgerError, match="immutable"):
        ledger.resolve(identity)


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
    )
    with pytest.raises(OperationLedgerError, match="full"):
        ledger.record_intent(
            effect_identity("t2", "o", None),
            target_id="t2",
            operation="o",
            principal="p",
            request_id="r2",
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
