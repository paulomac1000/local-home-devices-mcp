"""Canonical effect identity and structured-receipt settlement."""

from __future__ import annotations

from pathlib import Path

import pytest

from local_home_devices_mcp.composition import _settlement_for_result
from local_home_devices_mcp.durable_operations import OperationLedger, OperationLedgerError
from local_home_devices_mcp.effect_identity import canonical_effect_identity


def test_metadata_does_not_change_identity() -> None:
    base = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    with_metadata = canonical_effect_identity(
        "openbk:lamp",
        "iot_set_power",
        {
            "identifier": "lamp",
            "state": "ON",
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
    first = canonical_effect_identity(
        "openbk:lamp",
        "iot_set_power",
        {"identifier": "lamp", "state": "ON", "pilot_grant_token": "g1"},
    )
    second = canonical_effect_identity(
        "openbk:lamp",
        "iot_set_power",
        {"identifier": "lamp", "state": "ON", "pilot_grant_token": "g2"},
    )
    assert first == second


def test_distinct_effects_stay_distinct() -> None:
    on = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    off = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "OFF"}
    )
    other_target = canonical_effect_identity(
        "openbk:fan", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    other_capability = canonical_effect_identity(
        "openbk:lamp", "iot_set_brightness", {"identifier": "lamp", "brightness": 50}
    )
    assert len({on, off, other_target, other_capability}) == 4


def test_whitespace_in_effect_payload_is_significant() -> None:
    padded = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": " ON "}
    )
    plain = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    assert padded != plain


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"success": True, "outcome": "APPLIED_VERIFIED"}, "resolved"),
        ({"success": False, "outcome": "REFUSED_NO_MUTATION"}, "resolved"),
        ({"success": False, "outcome": "APPLIED_UNVERIFIED"}, "unresolved"),
        ({"success": False, "outcome": "ACK_SCHEDULED"}, "unresolved"),
        ({"success": False, "outcome": "MUTATION_OUTCOME_UNKNOWN"}, "unresolved"),
        ({"success": True, "unknown_outcome": True}, "unresolved"),
        ({"success": False, "outcome": "READBACK_MISMATCH"}, "unresolved"),
        ({"success": False, "error": {"outcome": "MUTATION_OUTCOME_UNKNOWN"}}, "unresolved"),
        ({"success": True}, "unresolved"),
        (None, "unresolved"),
        ("ok", "unresolved"),
    ],
)
def test_structured_receipts_settle_correctly(result: object, expected: str) -> None:
    assert _settlement_for_result(result) == expected


def test_ambiguous_receipt_keeps_effect_blocking(tmp_path: Path) -> None:
    from local_home_devices_mcp.composition import _settle_operation_state

    ledger = OperationLedger(tmp_path / "ops.json")
    identity = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    ledger.record_intent(
        identity,
        target_id="openbk:lamp",
        operation="iot_set_power",
        principal="p",
        request_id="r",
        attempt="r",
    )
    _settle_operation_state(ledger, identity, {"outcome": "MUTATION_OUTCOME_UNKNOWN"}, attempt="r")
    assert ledger.blocks_replay(identity)
    with pytest.raises(OperationLedgerError, match="unresolved"):
        ledger.record_intent(
            identity,
            target_id="openbk:lamp",
            operation="iot_set_power",
            principal="p",
            request_id="r2",
            attempt="r",
        )


def test_fastmcp_toolresult_receipt_is_settled_from_structured_content() -> None:
    """The real FastMCP envelope carries the receipt in structured_content."""
    from fastmcp.tools.base import ToolResult

    verified = ToolResult(structured_content={"success": True, "outcome": "APPLIED_VERIFIED"})
    unresolved = ToolResult(structured_content={"success": False, "outcome": "ACK_SCHEDULED"})
    bare = ToolResult(content=[])

    assert _settlement_for_result(verified) == "resolved"
    assert _settlement_for_result(unresolved) == "unresolved"
    assert _settlement_for_result(bare) == "unresolved"


def test_receipt_normalization_handles_conflicts_and_nested_flags() -> None:
    from fastmcp.tools.base import ToolResult

    # A verified outcome contradicted by an explicit success=false is not proof.
    assert _settlement_for_result({"success": False, "outcome": "APPLIED_VERIFIED"}) == "unresolved"
    # Two different outcomes in one receipt are contradictory.
    assert (
        _settlement_for_result(
            {
                "success": True,
                "outcome": "APPLIED_VERIFIED",
                "error": {"outcome": "MUTATION_OUTCOME_UNKNOWN"},
            }
        )
        == "unresolved"
    )
    # unknown_outcome nested inside the FastMCP envelope or the error object blocks.
    assert (
        _settlement_for_result(
            ToolResult(structured_content={"success": True, "unknown_outcome": True})
        )
        == "unresolved"
    )
    assert (
        _settlement_for_result(
            {
                "success": True,
                "outcome": "APPLIED_VERIFIED",
                "error": {"unknown_outcome": True},
            }
        )
        == "unresolved"
    )
    # A confirmed refusal settles even though success is false.
    assert (
        _settlement_for_result({"success": False, "outcome": "REFUSED_NO_MUTATION"}) == "resolved"
    )
    assert (
        _settlement_for_result(
            ToolResult(structured_content={"success": True, "unknown_outcome": False})
        )
        == "unresolved"
    )


def test_omitted_default_and_explicit_default_share_identity() -> None:
    from local_home_devices_mcp.effect_identity import canonical_effect_identity

    omitted = canonical_effect_identity(
        "openbk:plug",
        "iot_set_startup_command",
        {"identifier": "plug", "command": "startDriver NTP"},
    )
    explicit = canonical_effect_identity(
        "openbk:plug",
        "iot_set_startup_command",
        {"identifier": "plug", "command": "startDriver NTP", "allow_empty_clear": False},
    )
    assert omitted == explicit

    power_default = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    power_channel = canonical_effect_identity(
        "openbk:lamp",
        "iot_set_power",
        {"identifier": "lamp", "state": "ON", "channel": 1},
    )
    assert power_default == power_channel


def test_preconditions_do_not_gate_effect_identity_but_effect_args_do() -> None:
    from local_home_devices_mcp.effect_identity import canonical_effect_identity

    base = canonical_effect_identity(
        "openbk:plug",
        "iot_set_startup_command",
        {
            "identifier": "plug",
            "command": "startDriver NTP",
            "expected_current_sha256": "a" * 64,
            "pilot_grant_token": "p" * 32,
        },
    )
    other_precondition = canonical_effect_identity(
        "openbk:plug",
        "iot_set_startup_command",
        {
            "identifier": "plug",
            "command": "startDriver NTP",
            "expected_current_sha256": "b" * 64,
            "pilot_grant_token": "q" * 32,
        },
    )
    different_command = canonical_effect_identity(
        "openbk:plug",
        "iot_set_startup_command",
        {"identifier": "plug", "command": "startDriver NTP ", "expected_current_sha256": "a" * 64},
    )
    assert base == other_precondition
    assert base != different_command


def test_identifier_alias_for_the_same_bound_target_shares_identity() -> None:
    from local_home_devices_mcp.effect_identity import canonical_effect_identity

    by_name = canonical_effect_identity(
        "openbk:plug", "iot_set_power", {"identifier": "kitchen-plug", "state": "ON"}
    )
    by_address = canonical_effect_identity(
        "openbk:plug", "iot_set_power", {"identifier": "192.168.0.42", "state": "ON"}
    )
    without_identifier = canonical_effect_identity("openbk:plug", "iot_set_power", {"state": "ON"})
    assert by_name == by_address == without_identifier


def test_contradictory_success_flags_in_one_receipt_stay_unresolved() -> None:
    from fastmcp.tools.base import ToolResult

    # Outer success=false with nested success=true is self-contradictory.
    outer = ToolResult(
        structured_content={
            "success": False,
            "outcome": "APPLIED_VERIFIED",
            "error": {"success": True, "outcome": "APPLIED_VERIFIED"},
        }
    )
    assert _settlement_for_result(outer) == "unresolved"
