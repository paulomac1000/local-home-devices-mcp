"""Unit tests for the bound pilot mutation grants (MCP-04)."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from local_home_devices_mcp.pilot_grant import (
    GrantConsumedError,
    check_argument_bind,
    check_not_expired,
    check_token,
    consume_operation,
    parse_grant,
    set_active_grant,
)
from tools.validators import ValidationError

pytestmark = pytest.mark.unit


def _grant_json(**overrides) -> str:
    import json

    base = {
        "token": "t" * 32,
        "target_id": "dev_pilot",
        "mac": "aa:bb:cc:dd:ee:ff",
        "firmware_build": "1.17.482",
        "operation": "iot_set_startup_command",
        "max_operations": 2,
        "issued_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
    }
    base.update(overrides)
    return json.dumps(base)


@pytest.fixture(autouse=True)
def _reset_grant():
    set_active_grant(None)
    yield
    set_active_grant(None)


class TestParseGrant:
    def test_valid_grant_parses(self):
        grant = parse_grant(_grant_json(), "TEST")
        assert grant.target_id == "dev_pilot"
        assert grant.mac == "aa:bb:cc:dd:ee:ff"
        assert grant.firmware_build == "1.17.482"
        assert grant.max_operations == 2

    def test_empty_env_yields_none(self):
        assert parse_grant(None, "TEST") is None
        assert parse_grant("  ", "TEST") is None

    def test_malformed_json_rejected(self):
        with pytest.raises(ValueError, match="valid grant JSON"):
            parse_grant("{not json", "TEST")

    def test_missing_binds_rejected(self):
        with pytest.raises(ValueError, match="missing binds"):
            parse_grant(_grant_json(target_id=""), "TEST")

    def test_short_token_rejected(self):
        with pytest.raises(ValueError, match="at least 32 characters"):
            parse_grant(_grant_json(token="short"), "TEST")

    def test_bad_operation_budget_rejected(self):
        with pytest.raises(ValueError, match="max_operations"):
            parse_grant(_grant_json(max_operations=0), "TEST")

    def test_bad_expiry_rejected(self):
        with pytest.raises(ValueError, match="ISO datetimes"):
            parse_grant(_grant_json(expires_at="not-a-date"), "TEST")

    def test_bad_sha_bind_rejected(self):
        with pytest.raises(ValidationError, match="SHA-256"):
            parse_grant(_grant_json(payload_sha256="nope"), "TEST")


class TestGrantChecks:
    def _grant(self, **overrides):
        return parse_grant(_grant_json(**overrides), "TEST")

    def test_token_check_constant_time_match(self):
        grant = self._grant()
        check_token("t" * 32, grant)

    def test_token_check_refuses_mismatch(self):
        grant = self._grant()
        with pytest.raises(ValidationError, match="token does not match"):
            check_token("w" * 32, grant)

    def test_expired_grant_refused(self):
        grant = self._grant(expires_at="2000-01-01T00:00:00+00:00")
        assert grant.is_expired(datetime.now(UTC)) is True
        with pytest.raises(ValidationError, match="expired"):
            check_not_expired(grant, datetime.now(UTC))

    def test_unexpired_grant_accepted(self):
        grant = self._grant(expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
        check_not_expired(grant, datetime.now(UTC))

    def test_expected_before_bind_string(self):
        grant = self._grant(expected_before_sha256=hashlib.sha256(b"old").hexdigest())
        check_argument_bind(
            grant,
            {"expected_current_sha256": hashlib.sha256(b"old").hexdigest()},
            expected_before_argument="expected_current_sha256",
            payload_argument=None,
        )
        with pytest.raises(ValidationError, match="expected-before bind"):
            check_argument_bind(
                grant,
                {"expected_current_sha256": hashlib.sha256(b"new").hexdigest()},
                expected_before_argument="expected_current_sha256",
                payload_argument=None,
            )

    def test_expected_before_bind_integer(self):
        digest = hashlib.sha256(b"7").hexdigest()
        grant = self._grant(expected_before_sha256=digest)
        check_argument_bind(
            grant,
            {"expected_current_value": 7},
            expected_before_argument="expected_current_value",
            payload_argument=None,
        )
        with pytest.raises(ValidationError, match="expected-before bind"):
            check_argument_bind(
                grant,
                {"expected_current_value": 8},
                expected_before_argument="expected_current_value",
                payload_argument=None,
            )

    def test_payload_bind(self):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        grant = self._grant(payload_sha256=payload_sha)
        check_argument_bind(
            grant,
            {"command": "new command"},
            expected_before_argument="expected_current_sha256",
            payload_argument="command",
        )
        with pytest.raises(ValidationError, match="payload bind"):
            check_argument_bind(
                grant,
                {"command": "other"},
                expected_before_argument="expected_current_sha256",
                payload_argument="command",
            )

    def test_operation_budget(self):
        grant = self._grant(max_operations=2)
        assert consume_operation(grant) == 1
        assert consume_operation(grant) == 0
        with pytest.raises(GrantConsumedError, match="budget exhausted"):
            consume_operation(grant)
