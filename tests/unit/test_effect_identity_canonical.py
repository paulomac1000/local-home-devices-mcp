"""Canonical effect identity and structured-receipt settlement."""

from __future__ import annotations

from pathlib import Path

import pytest

from local_home_devices_mcp.composition import _settlement_for_result
from local_home_devices_mcp.durable_operations import OperationLedger, OperationLedgerError
from local_home_devices_mcp.effect_identity import canonical_effect_identity


def test_metadata_does_not_change_identity() -> None:
    base = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": True})
    with_metadata = canonical_effect_identity(
        "openbk:lamp",
        "iot_set_power",
        {
            "on": True,
            "request_id": "req_9",
            "idempotency_key": "k",
            "trace_id": "t",
            "grant_token": "g",
            "timeout_seconds": 5,
            "operation_id": "op_x",
        },
    )
    assert base == with_metadata


def test_grant_rotation_cannot_replay_effect() -> None:
    first = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": True, "grant": "g1"})
    second = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": True, "grant": "g2"})
    assert first == second


def test_distinct_effects_stay_distinct() -> None:
    on = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": True})
    off = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": False})
    other_target = canonical_effect_identity("openbk:fan", "iot_set_power", {"on": True})
    other_capability = canonical_effect_identity("openbk:lamp", "iot_set_brightness", {"on": True})
    assert len({on, off, other_target, other_capability}) == 4


def test_whitespace_is_normalized() -> None:
    padded = canonical_effect_identity("openbk:lamp", "iot_set_power", {"name": " lamp "})
    plain = canonical_effect_identity("openbk:lamp", "iot_set_power", {"name": "lamp"})
    assert padded == plain


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"success": True, "outcome": "APPLIED_VERIFIED"}, "resolved"),
        ({"success": False, "outcome": "REFUSED_NO_MUTATION"}, "resolved"),
        ({"success": False, "outcome": "APPLIED_UNVERIFIED"}, "resolved"),
        ({"success": False, "outcome": "MUTATION_OUTCOME_UNKNOWN"}, "unresolved"),
        ({"success": True, "unknown_outcome": True}, "unresolved"),
        ({"success": False, "outcome": "READBACK_MISMATCH"}, "unresolved"),
        (None, "resolved"),
        ("ok", "resolved"),
    ],
)
def test_structured_receipts_settle_correctly(result: object, expected: str) -> None:
    assert _settlement_for_result(result) == expected


def test_ambiguous_receipt_keeps_effect_blocking(tmp_path: Path) -> None:
    from local_home_devices_mcp.composition import _settle_operation_state

    ledger = OperationLedger(tmp_path / "ops.json")
    identity = canonical_effect_identity("openbk:lamp", "iot_set_power", {"on": True})
    ledger.record_intent(
        identity, target_id="openbk:lamp", operation="iot_set_power", principal="p", request_id="r"
    )
    _settle_operation_state(ledger, identity, {"outcome": "MUTATION_OUTCOME_UNKNOWN"})
    assert ledger.blocks_replay(identity)
    with pytest.raises(OperationLedgerError, match="unresolved"):
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="iot_set_power",
            principal="p",
            request_id="r2",
        )
