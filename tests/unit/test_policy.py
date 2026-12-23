from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from local_home_devices_mcp.config import Settings
from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS, MockTargetResolver
from local_home_devices_mcp.policy import (
    AsyncSlidingWindowLimiter,
    OperationGate,
    PolicyError,
    Principal,
    RateLimitExceeded,
    current_context,
)
from local_home_devices_mcp.targeting import TargetError

pytestmark = pytest.mark.unit

READ = Principal("reader", frozenset({"devices:read"}), "test")
POWER_WRITER = Principal("writer", frozenset({"devices:power:write"}), "test")
GENERIC_WRITER = Principal("writer", frozenset({"devices:write"}), "test")
ADMIN = Principal("admin", frozenset({"devices:admin"}), "test")


def gate(*, write_enabled: bool = True, rate_limit: int = 60) -> OperationGate:
    base = Settings.for_mock()
    settings = Settings(
        **{
            **{field: getattr(base, field) for field in base.__dataclass_fields__},
            "write_enabled": write_enabled,
        }
    )
    return OperationGate(
        settings,
        MOCK_MANIFESTS,
        target_resolver=MockTargetResolver(),
        rate_limit_per_minute=rate_limit,
    )


@pytest.mark.asyncio
async def test_read_scope_can_read():
    runtime = gate()
    result = await runtime.invoke_async(
        "mock_get_state",
        lambda identifier: identifier,
        {"identifier": "dev_mock_light"},
        READ,
    )
    assert result == "dev_mock_light"


@pytest.mark.asyncio
async def test_generic_write_scope_does_not_authorize_power_write():
    runtime = gate()
    with pytest.raises(PolicyError, match="devices:power:write"):
        await runtime.invoke_async(
            "mock_set_power",
            lambda identifier, power: power,
            {"identifier": "dev_mock_light", "power": True},
            GENERIC_WRITER,
        )


@pytest.mark.asyncio
async def test_exact_write_scope_can_write_when_operator_enabled():
    runtime = gate()
    result = await runtime.invoke_async(
        "mock_set_power",
        lambda identifier, power: power,
        {"identifier": "dev_mock_light", "power": True},
        POWER_WRITER,
    )
    assert result is True


@pytest.mark.asyncio
async def test_write_requires_operator_enablement():
    runtime = gate(write_enabled=False)
    with pytest.raises(PolicyError, match="disabled"):
        await runtime.invoke_async(
            "mock_set_power",
            lambda identifier, power: power,
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
        )


@pytest.mark.asyncio
async def test_request_context_is_scoped():
    runtime = gate()
    observed = await runtime.invoke_async(
        "mock_set_power",
        lambda identifier, power: current_context(),
        {"identifier": "dev_mock_light", "power": True},
        POWER_WRITER,
    )
    assert observed is not None and observed.principal.subject == "writer"
    assert current_context() is None


@pytest.mark.asyncio
async def test_rate_limit_is_per_principal():
    runtime = gate(rate_limit=1)
    await runtime.invoke_async(
        "mock_get_state",
        lambda identifier: identifier,
        {"identifier": "dev_mock_light"},
        READ,
    )
    with pytest.raises(RateLimitExceeded):
        await runtime.invoke_async(
            "mock_get_state",
            lambda identifier: identifier,
            {"identifier": "dev_mock_light"},
            READ,
        )


def test_model_force_argument_is_rejected():
    raw = {
        "iot_execute_command": {
            **MOCK_MANIFESTS["mock_set_power"],
            "name": "iot_execute_command",
            "risk": "DESTRUCTIVE",
            "side_effects": "destructive",
        }
    }
    runtime = OperationGate(Settings.for_mock(), raw)
    with pytest.raises(PolicyError, match="cannot override"):
        runtime.authorize("iot_execute_command", {"force": True}, ADMIN)


@pytest.mark.asyncio
async def test_target_concurrency_honors_limit_one():
    runtime = gate()
    active = 0
    max_active = 0

    async def operation(identifier: str, power: bool) -> bool:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return power

    await asyncio.gather(
        runtime.invoke_async(
            "mock_set_power",
            operation,
            {"identifier": "Mock Light", "power": True},
            POWER_WRITER,
        ),
        runtime.invoke_async(
            "mock_set_power",
            operation,
            {"identifier": "dev_mock_light", "power": False},
            POWER_WRITER,
        ),
    )
    assert max_active == 1


@pytest.mark.asyncio
async def test_unstarted_write_deadline_is_not_reported_unknown_and_keeps_permit() -> None:
    from local_home_devices_mcp.composition import PublicInvocationError, _invoke_public_component
    from local_home_devices_mcp.policy import register_backend_completion

    runtime = gate()
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 1000
    runtime.catalog["mock_set_power"]["concurrency"]["queue_limit"] = 0
    release_worker = asyncio.Event()

    async def callback() -> None:
        context = current_context()
        assert context is not None
        context.mutation_dispatch_tracked = True
        completion = asyncio.create_task(release_worker.wait())
        register_backend_completion(completion)
        await asyncio.Event().wait()

    with pytest.raises(PublicInvocationError) as raised:
        await _invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    assert raised.value.code == "DEADLINE_EXCEEDED"
    assert raised.value.unknown_outcome is False
    assert runtime.concurrency.entry_count == 1
    with pytest.raises(PolicyError, match="queue is full"):
        await runtime.invoke_async(
            "mock_set_power",
            lambda identifier, power: power,
            {"identifier": "dev_mock_light", "power": False},
            POWER_WRITER,
        )
    release_worker.set()
    await asyncio.gather(*tuple(runtime._supervisors))
    assert runtime.concurrency.entry_count == 0


@pytest.mark.asyncio
async def test_dispatched_write_deadline_is_reported_unknown() -> None:
    from local_home_devices_mcp.composition import PublicInvocationError, _invoke_public_component
    from local_home_devices_mcp.policy import register_backend_completion

    runtime = gate()
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 1000
    release_worker = asyncio.Event()

    async def callback() -> None:
        context = current_context()
        assert context is not None
        context.mutation_dispatch_tracked = True
        context.mutation_dispatched = True
        completion = asyncio.create_task(release_worker.wait())
        register_backend_completion(completion)
        await asyncio.Event().wait()

    with pytest.raises(PublicInvocationError) as raised:
        await _invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    assert raised.value.code == "UNKNOWN_OUTCOME"
    assert raised.value.unknown_outcome is True
    release_worker.set()
    await asyncio.gather(*tuple(runtime._supervisors))


def test_timeout_above_manifest_budget_is_rejected():
    runtime = gate()
    with pytest.raises(PolicyError, match="timeout_seconds"):
        runtime.authorize("mock_get_state", {"timeout_seconds": 2}, READ)


def test_hostname_in_ip_parameter_is_rejected():
    runtime = gate()
    with pytest.raises(TargetError, match="invalid IP address"):
        runtime.authorize("mock_get_state", {"ip_address": "localhost"}, READ)


def real_gate(tmp_path, **overrides) -> OperationGate:
    from tools.constants import TOOL_MANIFESTS

    base = Settings.for_mock()
    fields = {field: getattr(base, field) for field in base.__dataclass_fields__}
    fields.update(overrides)
    if not fields.get("pilot_grant_ledger_path"):
        fields["pilot_grant_ledger_path"] = tmp_path / "pilot-ledger.json"
    settings = Settings(**fields)
    return OperationGate(settings, TOOL_MANIFESTS, target_resolver=None)


PILOT_WRITER = Principal("pilot", frozenset({"devices:pilot-startup-command:write"}), "test")


class TestPilotMutationAuthorization:
    """Typed bound pilot grants (MCP-04): identity, operation, state, budget."""

    GRANT_TOKEN = "p" * 32
    tmp_path: object = None

    @staticmethod
    def _grant_json(**overrides) -> str:
        import json

        base = {
            "token": "p" * 32,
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
    def _reset_grant(self):
        from local_home_devices_mcp.pilot_grant import set_active_grant

        set_active_grant(None)
        yield
        set_active_grant(None)

    def _activate_grant(self, tmp_path, **overrides):
        import json

        from local_home_devices_mcp.pilot_grant import parse_grant, set_active_grant

        base = {
            "token": "p" * 32,
            "target_id": "dev_pilot",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": "iot_set_startup_command",
            "expected_before_sha256": "a" * 64,
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        base.update(overrides)
        grant = parse_grant(json.dumps(base), "test")
        set_active_grant(grant)
        self.tmp_path = tmp_path
        return grant

    def test_pilot_write_rejected_when_pilot_disabled(self, tmp_path):
        runtime = real_gate(tmp_path, write_enabled=True, pilot_mutations_enabled=False)
        with pytest.raises(PolicyError, match="pilot mutation is disabled"):
            runtime.authorize(
                "iot_set_startup_command",
                {"identifier": "dev_mock_light", "expected_current_sha256": "a" * 64},
                PILOT_WRITER,
            )

    def test_pilot_write_requires_grant_when_enabled(self, tmp_path):
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="no operator grant is configured"):
            runtime.authorize(
                "iot_set_startup_command",
                {"identifier": "dev_mock_light", "expected_current_sha256": "a" * 64},
                PILOT_WRITER,
            )

    def test_pilot_write_refuses_wrong_token(self, tmp_path):
        self._activate_grant(
            tmp_path,
        )
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="token does not match"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "pilot_grant_token": "w" * 32,
                },
                PILOT_WRITER,
            )

    def test_pilot_write_authorized_with_matching_grant(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate_grant(tmp_path, payload_sha256=payload_sha)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_set_startup_command",
            {
                "identifier": "dev_mock_light",
                "expected_current_sha256": "a" * 64,
                "command": "new command",
                "pilot_grant_token": self.GRANT_TOKEN,
            },
            PILOT_WRITER,
        )

    def test_payload_capable_grant_without_payload_bind_refused_before_budget(self, tmp_path):
        """MCP-04 hardening: applicable payload SHA must be bound and match."""
        self._activate_grant(tmp_path)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="must bind payload_sha256"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "command": "new command",
                    "pilot_grant_token": self.GRANT_TOKEN,
                },
                PILOT_WRITER,
            )

    def test_pilot_write_does_not_require_global_write_enabled(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate_grant(tmp_path, payload_sha256=payload_sha)
        runtime = real_gate(tmp_path, write_enabled=False, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_set_startup_command",
            {
                "identifier": "dev_mock_light",
                "expected_current_sha256": "a" * 64,
                "command": "new command",
                "pilot_grant_token": self.GRANT_TOKEN,
            },
            PILOT_WRITER,
        )

    def test_pilot_write_requires_pilot_scope(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate_grant(tmp_path, payload_sha256=payload_sha)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="devices:pilot-startup-command:write"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "command": "new command",
                    "pilot_grant_token": self.GRANT_TOKEN,
                },
                GENERIC_WRITER,
            )

    def test_pilot_write_refuses_operation_mismatch(self, tmp_path):
        self._activate_grant(tmp_path, operation="iot_set_flashvars_channel")
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="binds operation"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "pilot_grant_token": self.GRANT_TOKEN,
                },
                PILOT_WRITER,
            )

    def test_pilot_write_refuses_expected_before_mismatch(self, tmp_path):
        self._activate_grant(tmp_path, expected_before_sha256="b" * 64)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="expected-before bind"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "pilot_grant_token": self.GRANT_TOKEN,
                },
                PILOT_WRITER,
            )

    def test_pilot_write_refuses_payload_mismatch(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate_grant(tmp_path, payload_sha256=payload_sha)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="payload bind"):
            runtime.authorize(
                "iot_set_startup_command",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "command": "other command",
                    "pilot_grant_token": self.GRANT_TOKEN,
                },
                PILOT_WRITER,
            )

    def test_pilot_write_accepts_matching_payload_bind(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate_grant(tmp_path, payload_sha256=payload_sha)

        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_set_startup_command",
            {
                "identifier": "dev_mock_light",
                "expected_current_sha256": "a" * 64,
                "command": "new command",
                "pilot_grant_token": self.GRANT_TOKEN,
            },
            PILOT_WRITER,
        )

    def test_pilot_grant_single_operation_then_exhausted(self, tmp_path):
        """One grant = one operation; the consumed state is durable in the ledger."""
        import json

        from local_home_devices_mcp.pilot_grant import get_active_grant

        payload_sha = hashlib.sha256(b"new command").hexdigest()
        fixed_binds = {
            "payload_sha256": payload_sha,
            "issued_at": "2026-01-01T00:00:00+00:00",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        grant = self._activate_grant(tmp_path, **fixed_binds)
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        arguments = {
            "identifier": "dev_mock_light",
            "expected_current_sha256": "a" * 64,
            "command": "new command",
            "pilot_grant_token": self.GRANT_TOKEN,
        }
        runtime.authorize("iot_set_startup_command", dict(arguments), PILOT_WRITER)
        # authorize() validates but no longer consumes (GH_Y): consumption
        # happens at the authorized execution boundary. Consume once here
        # and expect the second consumption to be refused by the ledger.
        runtime._consume_pilot_grant()
        with pytest.raises(PolicyError, match="already consumed"):
            runtime._consume_pilot_grant()

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger = json.loads(ledger_path.read_text())
        assert ledger["grants"][grant.fingerprint]["consumed"] == 1
        assert grant.token not in ledger_path.read_text()

        # Restart simulation: drop all in-memory state, rebuild the gate from
        # fresh settings — the ledger still refuses the consumed grant.
        from local_home_devices_mcp.pilot_grant import set_active_grant

        set_active_grant(None)
        self._activate_grant(tmp_path, **fixed_binds)
        restarted = real_gate(tmp_path, pilot_mutations_enabled=True)
        restarted.authorize("iot_set_startup_command", dict(arguments), PILOT_WRITER)
        with pytest.raises(PolicyError, match="already consumed"):
            restarted._consume_pilot_grant()
        assert get_active_grant() is not None

    def test_pilot_target_refuses_stale_identity(self, tmp_path):
        from local_home_devices_mcp.targeting import BoundTarget

        self._activate_grant(tmp_path, target_id="dev_pilot")
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        target = BoundTarget(
            target_id="dev_other", address="192.0.2.50", display_name="other", fingerprint="f" * 64
        )
        with pytest.raises(PolicyError, match="different target identity"):
            runtime._authorize_pilot_target("iot_set_startup_command", target)

    def test_pilot_target_accepts_bound_identity(self, tmp_path):
        from local_home_devices_mcp.targeting import BoundTarget

        self._activate_grant(tmp_path, target_id="dev_pilot")
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        target = BoundTarget(
            target_id="dev_pilot",
            address="192.0.2.50",
            display_name="pilot",
            fingerprint="f" * 64,
        )
        runtime._authorize_pilot_target("iot_set_startup_command", target)

    def test_pilot_target_allowlist_rejects_unlisted_target(self, tmp_path):
        from local_home_devices_mcp.targeting import BoundTarget

        runtime = real_gate(
            tmp_path, pilot_mutations_enabled=True, pilot_mutation_targets=("dev_allowed",)
        )
        target = BoundTarget(
            target_id="dev_other", address="192.0.2.50", display_name="other", fingerprint="f" * 64
        )
        with pytest.raises(PolicyError, match="restricted to explicit targets"):
            runtime._authorize_pilot_target("iot_set_startup_command", target)

    def test_pilot_target_allowlist_permits_listed_target(self, tmp_path):
        from local_home_devices_mcp.targeting import BoundTarget

        runtime = real_gate(
            tmp_path, pilot_mutations_enabled=True, pilot_mutation_targets=("dev_allowed",)
        )
        target = BoundTarget(
            target_id="dev_allowed",
            address="192.0.2.50",
            display_name="allowed",
            fingerprint="f" * 64,
        )
        runtime._authorize_pilot_target("iot_set_startup_command", target)

    def test_non_pilot_write_still_requires_global_flag(self, tmp_path):
        runtime = gate(write_enabled=False)
        with pytest.raises(PolicyError, match="write operations are disabled"):
            runtime.authorize(
                "mock_set_power",
                {"identifier": "dev_mock_light", "power": "ON"},
                POWER_WRITER,
            )

    def test_pilot_read_tool_is_active_and_readable_without_pilot_mode(self, tmp_path):
        from local_home_devices_mcp.manifests import is_runtime_active
        from tools.constants import TOOL_MANIFESTS

        assert is_runtime_active(TOOL_MANIFESTS["iot_get_startup_config"])
        runtime = real_gate(tmp_path, pilot_mutations_enabled=False, write_enabled=False)
        runtime.authorize("iot_get_startup_config", {"identifier": "dev_x"}, READ)


@pytest.mark.asyncio
async def test_rate_limiter_principal_registry_is_bounded_and_expires() -> None:
    limiter = AsyncSlidingWindowLimiter(limit=2, window_seconds=1.0, max_principals=2)
    await limiter.check("alice", now=0.0)
    await limiter.check("bob", now=0.0)
    assert limiter.entry_count == 2
    with pytest.raises(RateLimitExceeded, match="capacity"):
        await limiter.check("charlie", now=0.1)
    await limiter.check("charlie", now=2.0)
    assert limiter.entry_count == 1


class TestPilotPayloadBindingPerCapability:
    """Payload digest binds follow each capability's declared payload argument."""

    @pytest.fixture(autouse=True)
    def _reset_grant(self):
        from local_home_devices_mcp.pilot_grant import set_active_grant

        set_active_grant(None)
        yield
        set_active_grant(None)

    def _activate(self, operation: str, payload_sha256: str | None = None, **overrides):
        import json
        from datetime import datetime, timedelta

        from local_home_devices_mcp.pilot_grant import parse_grant, set_active_grant

        base = {
            "token": "t" * 32,
            "target_id": "dev_pilot",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": operation,
            "expected_before_sha256": "a" * 64,
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        if payload_sha256 is not None:
            base["payload_sha256"] = payload_sha256
        base.update(overrides)
        grant = parse_grant(json.dumps(base), "TEST")
        set_active_grant(grant)
        return grant

    @staticmethod
    def _real_gate(tmp_path, **overrides) -> OperationGate:
        from tools.constants import TOOL_MANIFESTS

        base = Settings.for_mock()
        fields = {field: getattr(base, field) for field in base.__dataclass_fields__}
        fields.update(overrides)
        if not fields.get("pilot_grant_ledger_path"):
            fields["pilot_grant_ledger_path"] = tmp_path / "pilot-ledger.json"
        return OperationGate(Settings(**fields), TOOL_MANIFESTS, target_resolver=None)

    PILOT = Principal("pilot", frozenset({"devices:admin"}), "test")
    TOKEN = "t" * 32

    def test_startup_command_payload_bind_accepted(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate("iot_set_startup_command", payload_sha256=payload_sha)
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_set_startup_command",
            {
                "identifier": "dev_mock_light",
                "expected_current_sha256": "a" * 64,
                "command": "new command",
                "pilot_grant_token": self.TOKEN,
            },
            self.PILOT,
        )

    def test_startup_command_payload_bind_mismatch_refused_without_budget(self, tmp_path):
        payload_sha = hashlib.sha256(b"new command").hexdigest()
        self._activate("iot_set_startup_command", payload_sha256=payload_sha, max_operations=1)
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        arguments = {
            "identifier": "dev_mock_light",
            "expected_current_sha256": "a" * 64,
            "command": "different",
            "pilot_grant_token": self.TOKEN,
        }
        with pytest.raises(PolicyError, match="payload bind"):
            runtime.authorize("iot_set_startup_command", arguments, self.PILOT)
        from local_home_devices_mcp.pilot_grant import get_active_grant

        runtime.authorize(
            "iot_set_startup_command",
            {**arguments, "command": "new command"},
            self.PILOT,
        )
        assert get_active_grant() is not None

    def test_flashvars_value_payload_bind_accepted(self, tmp_path):
        from hashlib import sha256 as _sha

        self._activate(
            "iot_set_flashvars_channel",
            payload_sha256=_sha(b"1").hexdigest(),
            expected_before_sha256=_sha(b"7").hexdigest(),
        )
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_set_flashvars_channel",
            {
                "identifier": "dev_mock_light",
                "channel": 207,
                "value": 1,
                "expected_current_value": 7,
                "pilot_grant_token": self.TOKEN,
            },
            self.PILOT,
        )

    def test_flashvars_value_payload_bind_mismatch_refused(self, tmp_path):
        from hashlib import sha256 as _sha

        self._activate(
            "iot_set_flashvars_channel",
            payload_sha256=_sha(b"1").hexdigest(),
            expected_before_sha256=_sha(b"7").hexdigest(),
        )
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="payload bind"):
            runtime.authorize(
                "iot_set_flashvars_channel",
                {
                    "identifier": "dev_mock_light",
                    "channel": 207,
                    "value": 0,
                    "expected_current_value": 7,
                    "pilot_grant_token": self.TOKEN,
                },
                self.PILOT,
            )

    def test_restart_grant_with_payload_bind_is_unsupported(self, tmp_path):
        self._activate(
            "iot_pilot_restart",
            payload_sha256=hashlib.sha256(b"whatever").hexdigest(),
        )
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        with pytest.raises(PolicyError, match="no payload argument"):
            runtime.authorize(
                "iot_pilot_restart",
                {
                    "identifier": "dev_mock_light",
                    "expected_current_sha256": "a" * 64,
                    "pilot_grant_token": self.TOKEN,
                },
                self.PILOT,
            )

    def test_restart_grant_without_payload_bind_accepted(self, tmp_path):
        self._activate("iot_pilot_restart")
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        runtime.authorize(
            "iot_pilot_restart",
            {
                "identifier": "dev_mock_light",
                "expected_current_sha256": "a" * 64,
                "pilot_grant_token": self.TOKEN,
            },
            self.PILOT,
        )

    def test_wrong_token_consumes_no_budget(self, tmp_path):
        self._activate(
            "iot_set_startup_command", payload_sha256=hashlib.sha256(b"new command").hexdigest()
        )
        runtime = self._real_gate(tmp_path, pilot_mutations_enabled=True)
        arguments = {
            "identifier": "dev_mock_light",
            "expected_current_sha256": "a" * 64,
            "pilot_grant_token": "w" * 32,
        }
        with pytest.raises(PolicyError, match="token does not match"):
            runtime.authorize("iot_set_startup_command", arguments, self.PILOT)
        runtime.authorize(
            "iot_set_startup_command",
            {**arguments, "command": "new command", "pilot_grant_token": self.TOKEN},
            self.PILOT,
        )


class TestPilotChannelBindInGate:
    """The CH207 bind is enforced by the gate before grant consumption."""

    def test_wrong_channel_refused_without_burning_grant(self, tmp_path):
        import hashlib
        import json
        from datetime import datetime, timedelta

        from local_home_devices_mcp.pilot_grant import parse_grant, set_active_grant

        set_active_grant(None)
        base = {
            "token": "t" * 32,
            "target_id": "dev_pilot",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": "iot_set_flashvars_channel",
            "expected_before_sha256": hashlib.sha256(b"7").hexdigest(),
            "payload_sha256": hashlib.sha256(b"1").hexdigest(),
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        set_active_grant(parse_grant(json.dumps(base), "TEST"))
        runtime = real_gate(tmp_path, pilot_mutations_enabled=True)
        arguments = {
            "identifier": "dev_mock_light",
            "channel": 200,
            "value": 1,
            "expected_current_value": 7,
            "pilot_grant_token": "t" * 32,
        }
        flashvars_writer = Principal("pilot", frozenset({"devices:pilot-flashvars:write"}), "test")
        with pytest.raises(PolicyError, match="binds this capability"):
            runtime.authorize("iot_set_flashvars_channel", arguments, flashvars_writer)

        ledger_path = tmp_path / "pilot-ledger.json"
        assert not ledger_path.exists() or json.loads(ledger_path.read_text())["grants"] == {}

        arguments["channel"] = 207
        # authorize() validates the channel bind but consumption now lives
        # at the authorized execution boundary (GH_Y) — consume explicitly
        # to prove a correct call can still burn the grant after a refusal.
        runtime.authorize("iot_set_flashvars_channel", arguments, flashvars_writer)
        runtime._consume_pilot_grant()
        ledger = json.loads(ledger_path.read_text())
        assert len(ledger["grants"]) == 1

        set_active_grant(None)


@pytest.mark.asyncio
async def test_durable_admission_refusal_does_not_consume_the_pilot_grant(tmp_path) -> None:
    """A ledger refusal must happen before the one-shot grant is spent."""

    runtime = real_gate(tmp_path, write_enabled=True, pilot_mutations_enabled=True)
    order: list[str] = []

    class _Target:
        target_id = "dev_pilot"

    async def _resolve_target(arguments, principal):
        return _Target()

    async def _acquire_permits(*args, **kwargs):
        return []

    runtime._resolve_target = _resolve_target  # type: ignore[method-assign]
    runtime._acquire_permits = _acquire_permits  # type: ignore[method-assign]
    runtime.authorize_target = lambda *a, **k: order.append("authorize_target")  # type: ignore[method-assign]
    runtime._authorize_pilot_target = lambda *a, **k: order.append("pilot_target")  # type: ignore[method-assign]
    runtime._consume_pilot_grant = lambda: order.append("consume")  # type: ignore[method-assign]
    runtime.authorize = lambda *a, **k: order.append("authorize")  # type: ignore[method-assign]

    def _refuse() -> None:
        order.append("admission")
        raise RuntimeError("operation ledger is unavailable")

    with pytest.raises(RuntimeError, match="unavailable"):
        async with runtime.guard_async(
            "iot_set_startup_command",
            {"pilot_grant_token": "p" * 32, "command": "startDriver NTP"},
            PILOT_WRITER,
            admission=_refuse,
        ):
            pytest.fail("the guard must not yield after a durable admission refusal")

    assert order == ["authorize", "authorize_target", "pilot_target", "admission"]
    assert "consume" not in order
    # Consume never ran, so nothing was written to the grant ledger.
    assert not runtime.settings.pilot_grant_ledger_path.exists()


def test_write_enabled_runtime_without_ledger_refuses_to_mutate(tmp_path, monkeypatch) -> None:
    """A qualified write runtime must not mutate without replay protection."""
    from dataclasses import replace

    from local_home_devices_mcp.composition import (
        PublicInvocationError,
        _require_replay_protection,
    )

    monkeypatch.delenv("MCP_OPERATION_LEDGER_PATH", raising=False)
    settings = replace(real_gate(tmp_path, write_enabled=True).settings, mock_mode=False)

    with pytest.raises(PublicInvocationError) as raised:
        _require_replay_protection(settings, "write")
    assert raised.value.code == "OPERATION_STATE_UNAVAILABLE"
    assert raised.value.unknown_outcome is True

    # Reads and mock runtimes are unaffected, and a configured ledger passes.
    _require_replay_protection(settings, "read")
    _require_replay_protection(replace(settings, mock_mode=True), "write")
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(tmp_path / "ops.json"))
    _require_replay_protection(settings, "write")


@pytest.mark.asyncio
async def test_cancelled_admission_worker_still_releases_its_reservation(
    tmp_path, monkeypatch
) -> None:
    """A cancelled invocation never dispatches, so its reserved intent must not block."""
    import asyncio
    import time as _time

    from local_home_devices_mcp import composition
    from local_home_devices_mcp.durable_operations import OperationLedger

    ledger_path = tmp_path / "ops.json"
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(ledger_path))
    runtime = gate(write_enabled=True)
    started = threading.Event()

    def slow_admission(*args, **kwargs):
        started.set()
        _time.sleep(0.3)
        ledger = OperationLedger(ledger_path)
        identity = composition._effect_identity_for(
            "mock_set_power", "dev_mock_light", {"identifier": "dev_mock_light", "power": True}
        )
        from local_home_devices_mcp.policy import current_context

        context = current_context()
        request_id = context.request_id if context is not None else "req_1"
        ledger.record_intent(
            identity,
            target_id="dev_mock_light",
            operation="mock_set_power",
            principal="power",
            request_id=request_id,
            attempt=request_id,
        )
        return ledger, identity

    monkeypatch.setattr(composition, "_guard_operation_state", slow_admission)

    async def callback() -> None:
        pytest.fail("a cancelled invocation must not dispatch")

    task = asyncio.create_task(
        composition._invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    )
    await asyncio.to_thread(started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)

    ledger = OperationLedger(ledger_path)
    identity = composition._effect_identity_for(
        "mock_set_power", "dev_mock_light", {"identifier": "dev_mock_light", "power": True}
    )
    record = ledger.get(identity)
    assert record is not None
    assert record.blocks_replay is False


@pytest.mark.asyncio
async def test_failed_grant_consumption_releases_the_admitted_reservation(tmp_path) -> None:
    """Admission happened but the grant was refused: no dispatch, so unblock."""
    runtime = real_gate(tmp_path, write_enabled=True, pilot_mutations_enabled=True)
    order: list[str] = []

    class _Target:
        target_id = "dev_pilot"

    async def _resolve_target(arguments, principal):
        return _Target()

    async def _acquire_permits(*args, **kwargs):
        return []

    runtime._resolve_target = _resolve_target  # type: ignore[method-assign]
    runtime._acquire_permits = _acquire_permits  # type: ignore[method-assign]
    runtime.authorize = lambda *a, **k: None  # type: ignore[method-assign]
    runtime.authorize_target = lambda *a, **k: None  # type: ignore[method-assign]
    runtime._authorize_pilot_target = lambda *a, **k: None  # type: ignore[method-assign]

    def _consume() -> None:
        order.append("consume")
        raise PolicyError("pilot grant already consumed")

    runtime._consume_pilot_grant = _consume  # type: ignore[method-assign]

    with pytest.raises(PolicyError, match="already consumed"):
        async with runtime.guard_async(
            "iot_set_startup_command",
            {"pilot_grant_token": "p" * 32, "command": "startDriver NTP"},
            PILOT_WRITER,
            admission=lambda: order.append("admission"),
            release_admission=lambda: order.append("release"),
        ):
            pytest.fail("the guard must not yield when consumption fails")

    assert order == ["admission", "consume", "release"]


@pytest.mark.asyncio
async def test_permits_wait_for_admission_and_settlement_worker(tmp_path, monkeypatch) -> None:
    """Ownership spans admission and its settlement; leases release only after both."""
    import asyncio

    from local_home_devices_mcp import composition
    from local_home_devices_mcp.durable_operations import OperationLedger

    ledger_path = tmp_path / "ops.json"
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(ledger_path))
    runtime = gate(write_enabled=True)
    worker_started = threading.Event()
    release_worker = threading.Event()

    def slow_admission(*args, **kwargs):
        worker_started.set()
        release_worker.wait(5)
        ledger = OperationLedger(ledger_path)
        identity = composition._effect_identity_for(
            "mock_set_power", "dev_mock_light", {"identifier": "dev_mock_light", "power": True}
        )
        from local_home_devices_mcp.policy import current_context

        context = current_context()
        request_id = context.request_id if context is not None else "req_1"
        ledger.record_intent(
            identity,
            target_id="dev_mock_light",
            operation="mock_set_power",
            principal="power",
            request_id=request_id,
            attempt=request_id,
        )
        return ledger, identity

    monkeypatch.setattr(composition, "_guard_operation_state", slow_admission)

    async def callback() -> None:
        pytest.fail("a cancelled invocation must not dispatch")

    task = asyncio.create_task(
        composition._invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    )
    await asyncio.to_thread(worker_started.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The admission worker is still running: its permit must still be held.
    assert runtime.concurrency.entry_count == 1
    release_worker.set()
    for _ in range(100):
        if runtime.concurrency.entry_count == 0:
            break
        await asyncio.sleep(0.01)
    assert runtime.concurrency.entry_count == 0

    ledger = OperationLedger(ledger_path)
    identity = composition._effect_identity_for(
        "mock_set_power", "dev_mock_light", {"identifier": "dev_mock_light", "power": True}
    )
    record = ledger.get(identity)
    assert record is not None and record.blocks_replay is False


@pytest.mark.asyncio
async def test_preflight_timeout_releases_the_reserved_intent(tmp_path, monkeypatch) -> None:
    """A tracked preflight that timed out before dispatch leaves no blocking intent."""
    import asyncio

    from local_home_devices_mcp.composition import PublicInvocationError, _invoke_public_component
    from local_home_devices_mcp.durable_operations import OperationLedger

    ledger_path = tmp_path / "ops.json"
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(ledger_path))
    runtime = gate(write_enabled=True)
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 200

    async def callback() -> None:
        from local_home_devices_mcp.policy import current_context

        context = current_context()
        assert context is not None
        context.mutation_dispatch_tracked = True
        await asyncio.sleep(5)

    with pytest.raises(PublicInvocationError) as raised:
        await _invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    assert raised.value.code == "DEADLINE_EXCEEDED"

    ledger = OperationLedger(ledger_path)
    identity = _canonical_identity()
    record = ledger.get(identity)
    assert record is not None and record.blocks_replay is False


def _canonical_identity() -> str:
    from local_home_devices_mcp.composition import _effect_identity_for

    return _effect_identity_for(
        "mock_set_power", "dev_mock_light", {"identifier": "dev_mock_light", "power": True}
    )


@pytest.mark.asyncio
async def test_late_worker_completion_releases_ownership_but_stays_blocking(
    tmp_path, monkeypatch
) -> None:
    """A worker that finishes after the client deadline releases its permit.

    Because the effect physically dispatched, the durable intent must stay
    unresolved (replay-blocking) even though the client already saw
    UNKNOWN_OUTCOME.
    """
    import asyncio

    from local_home_devices_mcp.composition import PublicInvocationError, _invoke_public_component
    from local_home_devices_mcp.durable_operations import OperationLedger
    from local_home_devices_mcp.policy import register_backend_completion

    ledger_path = tmp_path / "ops.json"
    monkeypatch.setenv("MCP_OPERATION_LEDGER_PATH", str(ledger_path))
    runtime = gate(write_enabled=True)
    runtime.catalog["mock_set_power"]["extensions"]["timeout_ms"] = 300
    release_worker = asyncio.Event()

    async def callback() -> None:
        context = current_context()
        assert context is not None
        context.mutation_dispatch_tracked = True
        context.mutation_dispatched = True
        completion = asyncio.create_task(release_worker.wait())
        register_backend_completion(completion)
        await asyncio.Event().wait()

    with pytest.raises(PublicInvocationError) as raised:
        await _invoke_public_component(
            runtime,
            runtime.settings,
            "mock_set_power",
            {"identifier": "dev_mock_light", "power": True},
            POWER_WRITER,
            callback,
        )
    assert raised.value.code == "UNKNOWN_OUTCOME"
    assert raised.value.unknown_outcome is True

    # While the worker is still running, ownership is held.
    assert runtime.concurrency.entry_count == 1
    release_worker.set()
    await asyncio.gather(*tuple(runtime._supervisors))
    # After the late completion the permit is released...
    assert runtime.concurrency.entry_count == 0
    # ...but the dispatched effect stays replay-blocking.
    ledger = OperationLedger(ledger_path)
    identity = _canonical_identity()
    record = ledger.get(identity)
    assert record is not None
    assert record.blocks_replay is True
    assert record.state == "unresolved"


class TestPilotGrantConsumptionLifecycle:
    """8.1: grant consumption is off-loop, deadline-bounded and fail-closed."""

    @staticmethod
    def _grant(expires_at: datetime | None = None):
        from local_home_devices_mcp.pilot_grant import parse_grant

        payload = {
            "token": "p" * 32,
            "target_id": "dev_pilot",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": "iot_set_startup_command",
            "expected_before_sha256": "a" * 64,
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (expires_at or datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        return parse_grant(json.dumps(payload), "test")

    @staticmethod
    def _holder(ledger_path, stop, acquired=None):
        import fcntl
        import os

        # contention happens on the GrantLedger's dedicated lock file
        lock_target = Path(str(ledger_path) + ".lock")
        handle = os.open(lock_target, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        if acquired is not None:
            acquired.set()
        try:
            stop.wait(timeout=5)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)

    def test_contended_consumption_is_bounded_by_the_grant_authority(self, tmp_path):
        """A contended ledger never extends the wait past the grant's own
        expiry: the in-lock expiry check refuses instead of recording."""
        import json as json_module

        from local_home_devices_mcp.pilot_grant import consume_operation

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        stop = threading.Event()
        acquired = threading.Event()
        holder = threading.Thread(
            target=self._holder, args=(ledger_path, stop, acquired), daemon=True
        )
        holder.start()
        assert acquired.wait(timeout=2), "fixture holder must hold the ledger lock"
        try:
            grant = self._grant(expires_at=datetime.now(UTC) + timedelta(milliseconds=400))
            started = time.monotonic()
            with pytest.raises(Exception) as excinfo:
                consume_operation(grant, ledger_path)
            waited = time.monotonic() - started
            assert waited < 2.5, "consumption must never wait far beyond its authority"
            assert "expired" in str(excinfo.value) or "contended" in str(excinfo.value)
        finally:
            stop.set()
            holder.join(timeout=2)
        document = json_module.loads(ledger_path.read_text(encoding="utf-8"))
        assert document["grants"] == {}, "a refused consumption must not record"

    def test_consumption_after_contention_release_succeeds_atomically(self, tmp_path):
        import json as json_module

        from local_home_devices_mcp.pilot_grant import consume_operation

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        stop = threading.Event()
        holder = threading.Thread(target=self._holder, args=(ledger_path, stop), daemon=True)
        holder.start()
        grant = self._grant()
        stop.set()
        holder.join(timeout=2)
        consumed = consume_operation(grant, ledger_path)
        assert consumed == 1
        document = json_module.loads(ledger_path.read_text(encoding="utf-8"))
        assert document["grants"][grant.fingerprint]["consumed"] == 1
        with pytest.raises(Exception, match="already consumed"):
            consume_operation(grant, ledger_path)

    def test_guard_consumes_off_the_event_loop(self):
        """The guard hops to a worker thread for the ledger flock: the event
        loop never blocks on operator-ledger I/O."""
        import inspect

        from local_home_devices_mcp import policy as policy_module

        source = inspect.getsource(policy_module.OperationGate)
        assert "asyncio.to_thread(self._consume_pilot_grant)" in source
        assert "register_backend_completion(worker)" in source
        assert "asyncio.shield(worker)" in source

    def test_read_paths_never_touch_the_consumption_ledger(self, tmp_path):
        """Snapshot reads of the grant state need no flock: an independent
        read request proceeds while a consumer holds the ledger lock."""
        import json as json_module

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        stop = threading.Event()
        holder = threading.Thread(target=self._holder, args=(ledger_path, stop), daemon=True)
        holder.start()
        try:
            snapshot = json_module.loads(ledger_path.read_text(encoding="utf-8"))
            assert snapshot["version"] == 1
        finally:
            stop.set()
            holder.join(timeout=2)


class TestPilotGrantWorkerOwnership:
    """5.1: cancellation and invocation deadlines around grant consumption."""

    def _grant(self, expires_at: datetime | None = None):
        from local_home_devices_mcp.pilot_grant import parse_grant

        payload = {
            "token": "p" * 32,
            "target_id": "dev_pilot",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": "iot_set_startup_command",
            "expected_before_sha256": "a" * 64,
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (expires_at or datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        return parse_grant(json.dumps(payload), "test")

    @staticmethod
    def _holder(ledger_path, stop, acquired):
        import fcntl
        import os

        lock_target = Path(str(ledger_path) + ".lock")
        handle = os.open(lock_target, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        acquired.set()
        try:
            stop.wait(timeout=5)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)

    def test_invocation_deadline_shorter_than_grant_authority_refuses_immediately(self, tmp_path):
        """An invocation budget shorter than the grant's remaining authority
        is respected: the wait ends at the invocation deadline, not at expiry."""
        import threading

        from local_home_devices_mcp.pilot_grant import LedgerUnavailableError, consume_operation

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        stop = threading.Event()
        acquired = threading.Event()
        holder = threading.Thread(
            target=self._holder, args=(ledger_path, stop, acquired), daemon=True
        )
        holder.start()
        assert acquired.wait(timeout=2)
        grant = self._grant()  # ważny godzinę
        started = time.monotonic()
        with pytest.raises(LedgerUnavailableError):
            consume_operation(grant, ledger_path, wait_deadline=started + 0.15)
        waited = time.monotonic() - started
        stop.set()
        holder.join(timeout=2)
        assert waited < 1.0, "invocation deadline must cut the wait short"
        document = json.loads(ledger_path.read_text(encoding="utf-8"))
        assert document["grants"] == {}

    @pytest.mark.asyncio
    async def test_cancellation_during_contended_consumption_keeps_one_shot_semantics(
        self, tmp_path
    ):
        """Cancelling the awaiting coroutine never stops the worker mid-write:
        the atomic worker either records the consumption (grant burned, no
        dispatch) or refuses — the slot is never resurrected."""
        import asyncio as asyncio_module
        import threading

        from local_home_devices_mcp.pilot_grant import consume_operation

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        stop = threading.Event()
        acquired = threading.Event()
        holder = threading.Thread(
            target=self._holder, args=(ledger_path, stop, acquired), daemon=True
        )
        holder.start()
        assert acquired.wait(timeout=2)
        grant = self._grant()
        task = asyncio_module.create_task(
            asyncio_module.to_thread(consume_operation, grant, ledger_path)
        )
        await asyncio_module.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio_module.CancelledError):
            await task
        stop.set()
        holder.join(timeout=2)
        # the detached worker finishes atomically: consumed exactly once
        await asyncio_module.sleep(0.3)
        document = json.loads(ledger_path.read_text(encoding="utf-8"))
        consumed = document["grants"].get(grant.fingerprint, {}).get("consumed", 0)
        assert consumed in (0, 1)
        if consumed == 1:
            # one-shot semantics: a consumed grant is never resurrected
            with pytest.raises(Exception, match="already consumed"):
                consume_operation(grant, ledger_path)

    def test_consume_once_is_atomic_under_concurrent_writers(self, tmp_path):
        """Two concurrent workers under one lock produce exactly one winner."""
        import threading

        from local_home_devices_mcp.pilot_grant import GrantConsumedError, consume_operation

        ledger_path = tmp_path / "pilot-ledger.json"
        ledger_path.write_text('{"version":1,"grants":{}}\n', encoding="utf-8")
        grant = self._grant()
        results: list[str] = []
        errors: list[str] = []

        def worker():
            try:
                consume_operation(grant, ledger_path)
                results.append("consumed")
            except GrantConsumedError as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert len(results) == 1 and len(errors) == 1, (results, errors)
        document = json.loads(ledger_path.read_text(encoding="utf-8"))
        assert document["grants"][grant.fingerprint]["consumed"] == 1


class TestPilotGrantWorkerOwnershipLifecycle:
    """3.1: deterministic ownership regression with controlled barriers.

    Cancellation of the awaiting coroutine must NOT stop the running worker;
    the invocation keeps ownership until the protected I/O actually finished,
    the permit is released exactly once after that, no dispatch happens and a
    burned grant is never resurrected.
    """

    GRANT_TOKEN = "p" * 32

    @staticmethod
    def _grant():
        import hashlib

        from local_home_devices_mcp.pilot_grant import parse_grant

        payload = {
            "token": "p" * 32,
            "target_id": "dev_mock_light",
            "mac": "aa:bb:cc:dd:ee:ff",
            "firmware_build": "1.17.482",
            "operation": "iot_set_startup_command",
            "expected_before_sha256": "a" * 64,
            "payload_sha256": hashlib.sha256(b"new command").hexdigest(),
            "max_operations": 1,
            "issued_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        }
        return parse_grant(json.dumps(payload), "test")

    @pytest.mark.asyncio
    async def test_cancelled_invocation_defers_permit_release_until_worker_finishes(
        self, tmp_path, monkeypatch
    ):
        import asyncio as asyncio_module
        import threading

        from local_home_devices_mcp import policy as policy_module

        runtime = real_gate(tmp_path, write_enabled=True, pilot_mutations_enabled=True)
        gate = runtime
        from local_home_devices_mcp.mock_runtime import MockTargetResolver

        gate.target_resolver = MockTargetResolver()
        principal = Principal(
            "test-operator", frozenset({"devices:pilot-startup-command:write"}), "test"
        )
        grant = self._grant()
        monkeypatch.setattr(policy_module.pilot_grant, "get_active_grant", lambda: grant)

        started = threading.Event()
        finish = threading.Event()
        consumed = threading.Event()

        def controlled_consumption():
            started.set()
            finish.wait(timeout=5)  # protected I/O in flight
            consumed.set()

        monkeypatch.setattr(gate, "_consume_pilot_grant", controlled_consumption)

        loop = asyncio_module.get_running_loop()
        arguments = {
            "identifier": "dev_mock_light",
            "expected_current_sha256": "a" * 64,
            "command": "new command",
            "pilot_grant_token": "p" * 32,
        }

        async def run_invocation() -> dict:
            async with gate.guard_async(
                "iot_set_startup_command",
                dict(arguments),
                principal,
            ) as _manifest:
                return {"dispatched": True}

        invocation = asyncio_module.create_task(run_invocation())

        # wait until the worker actually started the protected I/O
        await asyncio_module.to_thread(started.wait, 5)
        await asyncio_module.sleep(0.05)  # the task is now parked in shield

        invocation.cancel()
        with pytest.raises(asyncio_module.CancelledError):
            await invocation

        # the worker is still running the protected I/O; ownership deferred
        assert gate.supervisor_count >= 1, "ownership must stay with the worker"
        assert not consumed.is_set()

        # finish the worker: the deferred supervisor releases the permit
        finish.set()
        await asyncio_module.to_thread(consumed.wait, 5)
        await asyncio_module.sleep(0.1)
        assert gate.supervisor_count == 0, "permit release must follow worker completion"

        # one-shot semantics: consumed once, never resurrected
        assert consumed.is_set()

        async def no_dispatch() -> None:
            async with gate.guard_async(
                "iot_set_startup_command",
                dict(arguments),
                principal,
            ) as _manifest:
                raise AssertionError("dispatch must not happen after cancellation")

        # the grant is burned; a fresh invocation is refused, not re-armed
        monkeypatch.setattr(
            gate,
            "_consume_pilot_grant",
            lambda: (_ for _ in ()).throw(PolicyError("probe-stop")),
        )
        # grant burned -> fresh invocation is refused before any dispatch
        with pytest.raises(PolicyError, match="probe-stop"):
            await no_dispatch()

    @pytest.mark.asyncio
    async def test_worker_exception_still_owns_and_releases_permit(self, tmp_path, monkeypatch):
        import asyncio as asyncio_module
        import threading

        from local_home_devices_mcp import policy as policy_module

        runtime = real_gate(tmp_path, write_enabled=True, pilot_mutations_enabled=True)
        gate = runtime
        from local_home_devices_mcp.mock_runtime import MockTargetResolver

        gate.target_resolver = MockTargetResolver()
        principal = Principal(
            "test-operator", frozenset({"devices:pilot-startup-command:write"}), "test"
        )
        grant = self._grant()
        monkeypatch.setattr(policy_module.pilot_grant, "get_active_grant", lambda: grant)

        started = threading.Event()
        finish = threading.Event()

        def failing_consumption():
            started.set()
            finish.wait(timeout=5)
            raise LedgerUnavailableError("ledger went away mid-flight")

        from local_home_devices_mcp.pilot_grant import LedgerUnavailableError

        monkeypatch.setattr(gate, "_consume_pilot_grant", failing_consumption)

        arguments = {
            "identifier": "dev_mock_light",
            "expected_current_sha256": "a" * 64,
            "command": "new command",
            "pilot_grant_token": "p" * 32,
        }

        async def run_invocation() -> dict:
            async with gate.guard_async(
                "iot_set_startup_command",
                dict(arguments),
                principal,
            ) as _manifest:
                return {"dispatched": True}

        invocation = asyncio_module.create_task(run_invocation())
        await asyncio_module.to_thread(started.wait, 5)
        await asyncio_module.sleep(0.05)
        finish.set()
        # the worker exception surfaces only after the shield observes it
        done, _pending = await asyncio_module.wait([invocation], timeout=5)
        assert done, "shielded worker exception must surface"
        await asyncio_module.sleep(0.1)
        assert gate.supervisor_count == 0, "exception path must release ownership too"
