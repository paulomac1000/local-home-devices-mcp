"""Unit tests for the bound pilot mutation grants (MCP-04)."""

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from local_home_devices_mcp.pilot_grant import (
    GrantConsumedError,
    GrantLedger,
    LedgerUnavailableError,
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
        "expected_before_sha256": "a" * 64,
        "max_operations": 1,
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
        assert grant.expected_before_sha256 == "a" * 64

    def test_fingerprint_excludes_token(self):
        grant = parse_grant(_grant_json(), "TEST")
        other = parse_grant(_grant_json(token="z" * 32), "TEST")
        assert grant.fingerprint == other.fingerprint
        assert len(grant.fingerprint) == 64

    def test_fingerprint_changes_with_binds(self):
        grant = parse_grant(_grant_json(), "TEST")
        other = parse_grant(_grant_json(target_id="dev_other"), "TEST")
        assert grant.fingerprint != other.fingerprint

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

    def test_budget_larger_than_one_rejected(self):
        with pytest.raises(ValueError, match="must be the integer 1"):
            parse_grant(_grant_json(max_operations=2), "TEST")
        with pytest.raises(ValueError, match="must be the integer 1"):
            parse_grant(_grant_json(max_operations=5), "TEST")

    def test_missing_expected_before_rejected(self):
        with pytest.raises(ValueError, match="missing binds"):
            parse_grant(_grant_json(expected_before_sha256=""), "TEST")

    def test_invalid_expected_before_digest_rejected(self):
        with pytest.raises(ValidationError, match="SHA-256"):
            parse_grant(_grant_json(expected_before_sha256="not-a-digest"), "TEST")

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
        arguments = {"expected_current_sha256": "a" * 64, "command": "new command"}
        check_argument_bind(
            grant,
            arguments,
            expected_before_argument="expected_current_sha256",
            payload_argument="command",
        )
        with pytest.raises(ValidationError, match="payload bind"):
            check_argument_bind(
                grant,
                {**arguments, "command": "other"},
                expected_before_argument="expected_current_sha256",
                payload_argument="command",
            )

    def test_operation_budget_persisted(self, tmp_path):
        import json

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        assert consume_operation(grant, ledger_path) == 1
        with pytest.raises(GrantConsumedError, match="already consumed"):
            consume_operation(grant, ledger_path)
        data = json.loads(ledger_path.read_text())
        entry = data["grants"][grant.fingerprint]
        assert entry["consumed"] == 1
        assert grant.token not in ledger_path.read_text()

    def test_consumption_refused_without_ledger(self):
        grant = self._grant()
        with pytest.raises(LedgerUnavailableError, match="no pilot grant ledger"):
            consume_operation(grant, None)

    def test_fail_closed_on_unusable_ledger(self, tmp_path):
        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        ledger_path.write_text("{corrupt")
        ledger_path.chmod(0o644)
        with pytest.raises(LedgerUnavailableError):
            consume_operation(grant, ledger_path)

    def test_ledger_restrictive_permissions(self, tmp_path):

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        consume_operation(grant, ledger_path)
        assert oct(ledger_path.stat().st_mode & 0o777) == "0o600"
        assert oct(ledger_path.with_suffix(".json.lock").stat().st_mode & 0o777) == "0o600"

    def test_distinct_grants_have_distinct_budgets(self, tmp_path):
        grant_a = self._grant()
        grant_b = self._grant(target_id="dev_other")
        ledger_path = tmp_path / "ledger.json"
        assert consume_operation(grant_a, ledger_path) == 1
        with pytest.raises(GrantConsumedError):
            consume_operation(grant_a, ledger_path)
        assert consume_operation(grant_b, ledger_path) == 1


class TestAtomicCrossProcessConsumption:
    """MAJOR finding: one exclusive flock across load->check->record->replace."""

    def _grant(self, **overrides):
        return parse_grant(_grant_json(**overrides), "TEST")

    def test_consume_once_is_atomic_under_single_lock(self, tmp_path):
        grant = self._grant()
        ledger = GrantLedger(tmp_path / "ledger.json")
        assert ledger.consume_once(grant.fingerprint, "now") == 1
        with pytest.raises(GrantConsumedError):
            ledger.consume_once(grant.fingerprint, "now")

    def test_cross_process_exactly_one_winner(self, tmp_path):
        """Two synchronized processes race for one grant: exactly one succeeds."""
        import multiprocessing as mp

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        grant_json = _grant_json()
        context = mp.get_context("fork")
        barrier = context.Barrier(2)
        result_queue = context.Queue()

        def worker(start_barrier, results):
            try:
                start_barrier.wait(timeout=30)
                # Each process parses its own grant from the operator JSON,
                # exactly like two independent MCP processes would.
                local_grant = parse_grant(grant_json, "WORKER")
                try:
                    consume_operation(local_grant, ledger_path)
                    results.put("consumed-ok")
                except GrantConsumedError:
                    results.put("consumed-refused")
            except Exception as exc:  # pragma: no cover - surfaced via queue
                results.put(f"error:{type(exc).__name__}:{exc}")

        workers = [context.Process(target=worker, args=(barrier, result_queue)) for _ in range(2)]
        for worker_process in workers:
            worker_process.start()
        results = sorted(result_queue.get(timeout=30) for _ in range(2))
        for worker_process in workers:
            worker_process.join(timeout=30)
            assert worker_process.exitcode == 0

        assert results == ["consumed-ok", "consumed-refused"]
        ledger = GrantLedger(ledger_path)
        assert ledger.consumed_count(grant.fingerprint) == 1

    def test_no_orphaned_temp_files_when_replace_fails(self, tmp_path, monkeypatch):
        import os

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        real_replace = os.replace

        def failing_replace(src, dst, **kwargs):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(os, "replace", failing_replace)
        with pytest.raises(LedgerUnavailableError, match="cannot write"):
            consume_operation(grant, ledger_path)
        monkeypatch.setattr(os, "replace", real_replace)

        leftovers = list(tmp_path.glob(".pilot-ledger-*.tmp"))
        assert leftovers == []

    def test_corrupt_grants_section_fails_closed(self, tmp_path):
        import json

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        ledger_path.write_text(json.dumps({"version": 1, "grants": ["not", "a", "dict"]}))
        with pytest.raises(LedgerUnavailableError, match="invalid structure"):
            consume_operation(grant, ledger_path)

    def test_corrupt_entry_not_object_fails_closed(self, tmp_path):
        import json

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        ledger_path.write_text(json.dumps({"version": 1, "grants": {grant.fingerprint: "bogus"}}))
        with pytest.raises(LedgerUnavailableError, match="not an object"):
            consume_operation(grant, ledger_path)

    def test_corrupt_consumed_not_strict_int_fails_closed(self, tmp_path):
        import json

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        for bad_consumed in ("1", 1.0, True, None):
            ledger_path.write_text(
                json.dumps(
                    {"version": 1, "grants": {grant.fingerprint: {"consumed": bad_consumed}}}
                )
            )
            with pytest.raises(LedgerUnavailableError, match="non-integer"):
                consume_operation(grant, ledger_path)

    def test_negative_consumed_count_fails_closed(self, tmp_path):
        """A negative ledger count must not let the grant run again (GH_J)."""
        import json

        grant = self._grant()
        ledger_path = tmp_path / "ledger.json"
        ledger_path.write_text(
            json.dumps({"version": 1, "grants": {grant.fingerprint: {"consumed": -1}}})
        )
        with pytest.raises(LedgerUnavailableError, match="negative consumed count"):
            consume_operation(grant, ledger_path)

    def test_unwritable_ledger_directory_fails_closed(self, tmp_path):
        """A ledger path that is a directory cannot be opened or replaced."""
        grant = self._grant()
        ledger_path = tmp_path / "ledger-dir"
        ledger_path.mkdir()
        with pytest.raises(LedgerUnavailableError):
            consume_operation(grant, ledger_path)

    def test_strict_max_operations_parsing(self):
        for bad in (2, 0, True, 1.0, "1", 1.5):
            with pytest.raises(ValueError, match="must be the integer 1"):
                parse_grant(_grant_json(max_operations=bad), "TEST")
        assert parse_grant(_grant_json(max_operations=1), "TEST") is not None
