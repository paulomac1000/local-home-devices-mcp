from __future__ import annotations

import json

import pytest

from local_home_devices_mcp.legacy_compat import LegacyToolFailure, normalize_legacy_result

pytestmark = pytest.mark.unit


def test_legacy_success_becomes_typed_data():
    result = normalize_legacy_result(json.dumps({"success": True, "data": {"power": "ON"}}))
    assert result == {"power": "ON"}


def test_legacy_failure_becomes_exception():
    with pytest.raises(LegacyToolFailure, match="device missing") as caught:
        normalize_legacy_result(
            json.dumps(
                {
                    "success": False,
                    "error": {"code": "NOT_FOUND", "message": "device missing"},
                }
            )
        )
    assert caught.value.code == "NOT_FOUND"


@pytest.mark.asyncio
async def test_legacy_registration_proxy_wraps_sync_and_async_tools():
    from local_home_devices_mcp.legacy_compat import LegacyRegistrationProxy

    class Registry:
        def __init__(self):
            self.tools = {}

        def tool(self, function=None, **kwargs):
            def register(candidate):
                self.tools[candidate.__name__] = candidate
                return candidate

            return register(function) if callable(function) else register

    registry = Registry()
    proxy = LegacyRegistrationProxy(registry)

    @proxy.tool
    def sync_tool(value: int):
        return json.dumps({"success": True, "data": {"value": value}})

    @proxy.tool()
    async def async_tool(value: int):
        return json.dumps({"success": True, "data": {"value": value + 1}})

    assert await registry.tools["sync_tool"](3) == {"value": 3}
    assert await registry.tools["async_tool"](3) == {"value": 4}
    assert proxy.tools is registry.tools


def test_legacy_result_passthrough_and_default_failure():
    assert normalize_legacy_result(7) == 7
    assert normalize_legacy_result("plain text") == "plain text"
    assert normalize_legacy_result(json.dumps({"value": 1})) == {"value": 1}
    with pytest.raises(LegacyToolFailure) as caught:
        normalize_legacy_result(json.dumps({"success": False}))
    assert caught.value.code == "LEGACY_ERROR"


_CANONICAL_ACK = json.dumps(
    {
        "success": False,
        "error": {
            "code": "ACK_SCHEDULED",
            "outcome": "ACK_SCHEDULED",
            "write_performed": True,
            "verified": False,
        },
    }
)


class TestCanonicalPilotOutcomeNormalization:
    """Canonical pilot receipts are structured results, never generic exceptions."""

    @pytest.mark.parametrize(
        "outcome",
        [
            "NO_CHANGE_VERIFIED",
            "APPLIED_VERIFIED",
            "ACK_SCHEDULED",
            "REFUSED_NO_MUTATION",
            "APPLIED_UNVERIFIED",
            "MUTATION_OUTCOME_UNKNOWN",
            "READBACK_MISMATCH",
        ],
    )
    def test_recognized_outcomes_returned_structured(self, outcome):
        verified = outcome in {"NO_CHANGE_VERIFIED", "APPLIED_VERIFIED"}
        payload = {"success": verified, "outcome": outcome, "code": outcome}
        if not verified:
            payload = {"success": False, "error": {"code": outcome, "outcome": outcome}}
        result = normalize_legacy_result(json.dumps(payload))
        assert isinstance(result, dict)
        assert result.get("outcome") == outcome or result["error"]["outcome"] == outcome

    def test_ack_scheduled_receipt_is_not_raised(self):
        result = normalize_legacy_result(_CANONICAL_ACK)
        assert isinstance(result, dict)
        assert result["error"]["outcome"] == "ACK_SCHEDULED"

    def test_refusal_receipt_returned_structured(self):
        payload = {
            "success": False,
            "error": {"code": "REFUSED_NO_MUTATION", "outcome": "REFUSED_NO_MUTATION"},
        }
        result = normalize_legacy_result(json.dumps(payload))
        assert result["error"]["outcome"] == "REFUSED_NO_MUTATION"

    def test_success_true_with_unverified_outcome_is_contract_error(self):
        payload = {"success": True, "outcome": "ACK_SCHEDULED"}
        with pytest.raises(LegacyToolFailure) as caught:
            normalize_legacy_result(json.dumps(payload))
        assert caught.value.code == "INTERNAL_CONTRACT_ERROR"
        assert "ACK_SCHEDULED" in str(caught.value)

    def test_success_false_with_verified_outcome_is_contract_error(self):
        payload = {
            "success": False,
            "error": {"code": "APPLIED_VERIFIED", "outcome": "APPLIED_VERIFIED"},
        }
        with pytest.raises(LegacyToolFailure) as caught:
            normalize_legacy_result(json.dumps(payload))
        assert caught.value.code == "INTERNAL_CONTRACT_ERROR"

    def test_unrecognized_outcome_still_raises(self):
        payload = {
            "success": False,
            "error": {"code": "SOMETHING_ELSE", "outcome": "SOMETHING_ELSE"},
        }
        with pytest.raises(LegacyToolFailure) as caught:
            normalize_legacy_result(json.dumps(payload))
        assert caught.value.code == "SOMETHING_ELSE"

    def test_plain_legacy_error_still_raises(self):
        payload = {"success": False, "error": {"code": "NOT_FOUND", "message": "gone"}}
        with pytest.raises(LegacyToolFailure) as caught:
            normalize_legacy_result(json.dumps(payload))
        assert caught.value.code == "NOT_FOUND"
