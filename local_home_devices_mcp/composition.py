"""FastMCP composition root with one canonical public-component policy kernel."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TypeVar

from .artifacts import ArtifactError, ArtifactStore
from .config import Settings, load_settings
from .durable_operations import OperationLedger, OperationLedgerError
from .effect_identity import canonical_effect_identity
from .forensics import ForensicStore
from .http_boundary import HttpBoundaryMiddleware, set_wire_response_limit
from .legacy_compat import (
    LegacyRegistrationProxy,
    LegacyTargetResolver,
    LegacyToolFailure,
)
from .manifests import (
    CATALOG_SCHEMA_VERSION,
    SERVER_HARD_MAX_RESPONSE_BYTES,
    ManifestError,
    is_runtime_active,
    manifest_timeout_seconds,
)
from .mock_runtime import MockTargetResolver
from .policy import (
    CapabilityUnavailable,
    InvocationContext,
    OperationGate,
    PolicyError,
    Principal,
    RateLimitExceeded,
    current_context,
)
from .public_catalog import (
    PUBLIC_RESOURCE_COMPONENTS,
    build_public_catalog,
    component_kind,
)
from .targeting import AmbiguousTarget, TargetError, TargetNotAuthorized, TargetNotFound

T = TypeVar("T")
SUPPORTED_PROTOCOL_REVISIONS = ["2025-11-25"]
ADOPTION_PROFILES = [
    "mcp-server-architect@1.2.0",
    "python-fastmcp-package@1.2.0",
]


class PublicInvocationError(RuntimeError):
    """Stable machine-readable error crossing a public MCP boundary."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        unknown_outcome: bool = False,
        raw_detail_ref: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.unknown_outcome = unknown_outcome
        self.raw_detail_ref = raw_detail_ref

    def payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "unknown_outcome": self.unknown_outcome,
        }
        if self.raw_detail_ref is not None:
            payload["raw_detail_ref"] = self.raw_detail_ref
        return payload

    def __str__(self) -> str:
        return json.dumps(self.payload(), sort_keys=True, separators=(",", ":"))


def package_version() -> str:
    try:
        return version("local-home-devices-mcp")
    except PackageNotFoundError:
        return "2.1.0"


def _build_auth(settings: Settings) -> Any | None:
    if settings.transport == "stdio":
        return None
    if settings.has_jwt_auth:
        from fastmcp.server.auth.providers.jwt import JWTVerifier

        assert settings.jwt_jwks_uri is not None
        assert settings.jwt_issuer is not None
        assert settings.jwt_audience is not None
        return JWTVerifier(
            jwks_uri=settings.jwt_jwks_uri,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            required_scopes=[],
            ssrf_safe=True,
        )

    tokens = settings.static_tokens()
    if not tokens:
        raise ValueError("HTTP authentication provider is not configured")
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    return StaticTokenVerifier(tokens=tokens, required_scopes=[])


def _principal_from_fastmcp(settings: Settings) -> Principal:
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except RuntimeError as exc:
        if settings.transport != "stdio":
            raise PolicyError("HTTP authentication context is unavailable") from exc
        token = None

    if token is None:
        if settings.transport == "stdio":
            return Principal(
                "trusted-local-process",
                frozenset({"devices:admin"}),
                "stdio",
            )
        raise PolicyError("HTTP authentication is required")

    raw_claims = getattr(token, "claims", None) or {}
    if not isinstance(raw_claims, Mapping):
        raise PolicyError("HTTP authentication claims must be an object")
    claims = raw_claims
    subject = str(
        getattr(token, "client_id", None)
        or claims.get("sub")
        or claims.get("client_id")
        or "authenticated"
    )
    raw_scopes = getattr(token, "scopes", None) or []
    if isinstance(raw_scopes, str) or not all(
        isinstance(item, str) and item.strip() for item in raw_scopes
    ):
        raise PolicyError("HTTP authentication scopes are malformed")
    scopes = frozenset(item.strip() for item in raw_scopes)
    raw_targets = claims.get("targets")
    if raw_targets is None or raw_targets == "*":
        target_ids = None
    elif isinstance(raw_targets, str):
        if not raw_targets.strip():
            raise PolicyError("HTTP target claim must not be empty")
        target_ids = frozenset({raw_targets.strip()})
    elif isinstance(raw_targets, list | tuple | set | frozenset):
        if not raw_targets or not all(
            isinstance(item, str) and item.strip() and item != "*" for item in raw_targets
        ):
            raise PolicyError("HTTP target claim is malformed")
        target_ids = frozenset(item.strip() for item in raw_targets)
    else:
        raise PolicyError("HTTP target claim is malformed")
    return Principal(subject, scopes, "http", target_ids)


def _component_manifest_name(component: Any, gate: OperationGate) -> str | None:
    """Map a FastMCP public component to the application-owned manifest identity."""
    name = getattr(component, "name", None)
    if isinstance(name, str) and name in gate.catalog:
        return name
    if name == "read_artifact" and "artifact_read" in gate.catalog:
        return "artifact_read"

    for attribute in ("uri", "uri_template"):
        value = getattr(component, attribute, None)
        if value is None:
            continue
        identity = str(value)
        mapped = PUBLIC_RESOURCE_COMPONENTS.get(identity)
        if mapped is not None and mapped in gate.catalog:
            return mapped
    return None


def _manifest_authorization_check(gate: OperationGate) -> Callable[[Any], bool]:
    """Filter discovery and direct access using canonical manifest scopes."""

    def authorize(context: Any) -> bool:
        token = getattr(context, "token", None)
        component = getattr(context, "component", None)
        if token is None or component is None:
            return False
        manifest_name = _component_manifest_name(component, gate)
        if manifest_name is None:
            return False
        manifest = gate.manifest(manifest_name)
        if not is_runtime_active(manifest):
            return False
        scopes = {str(item) for item in (getattr(token, "scopes", None) or [])}
        if "devices:admin" in scopes:
            return True
        required = {str(item) for item in manifest["authorization_scopes"]}
        return required.issubset(scopes)

    return authorize


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _jsonable(model_dump(mode="json"))
        except TypeError:
            return _jsonable(model_dump())
    if hasattr(value, "__dict__"):
        return _jsonable(vars(value))
    return str(value)


def encoded_response_bytes(value: Any) -> int:
    encoded = json.dumps(
        _jsonable(value),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return len(encoded)


def effective_response_limit(
    manifest: Mapping[str, Any],
    settings: Settings,
) -> int:
    return min(
        SERVER_HARD_MAX_RESPONSE_BYTES,
        settings.max_response_bytes,
        int(manifest["max_response_bytes"]),
    )


def _operation_ledger() -> OperationLedger | None:
    """Return the durable operation ledger when the operator configured one.

    The path is operator configuration (``MCP_OPERATION_LEDGER_PATH``), never
    model input. Without it the boundary keeps its previous behaviour; the
    qualified deployment sets it so unresolved effects stay replay-blocking.
    """
    raw = os.environ.get("MCP_OPERATION_LEDGER_PATH", "").strip()
    return OperationLedger(Path(raw)) if raw else None


def _require_replay_protection(settings: Settings, operation_kind: str) -> None:
    """A qualified write runtime must not mutate without a durable ledger."""
    if operation_kind not in {"write", "destructive"} or settings.mock_mode:
        return
    if os.environ.get("MCP_OPERATION_LEDGER_PATH", "").strip():
        return
    raise PublicInvocationError(
        "OPERATION_STATE_UNAVAILABLE",
        "this write-enabled runtime has no durable operation ledger configured; "
        "refusing to mutate without replay protection",
        unknown_outcome=True,
    )


async def _settle_abandoned_admission(
    worker: asyncio.Task[tuple[OperationLedger | None, str | None]],
    context: InvocationContext | None,
) -> None:
    """Wait for the owned admission worker and release the intent it reserved.

    The whole responsibility (waiting for the worker and settling) is one
    completion task; leases are held until it finishes, and the intent is
    resolved only when no dispatch could have happened.
    """
    try:
        ledger, identity = await worker
    except BaseException:
        return
    if ledger is None or identity is None:
        return
    if context is not None:
        with context.dispatch_lock:
            if context.mutation_dispatched or context.mutation_dispatch_tracked:
                return
    with contextlib.suppress(OperationLedgerError):
        await asyncio.to_thread(ledger.resolve, identity, attempt=_required_attempt(context))


def _effect_identity_for(
    capability_name: str,
    target_id: str,
    arguments: Mapping[str, Any],
) -> str:
    return canonical_effect_identity(target_id, capability_name, arguments)


def _guard_operation_state(
    capability_name: str,
    operation_kind: str,
    arguments: Mapping[str, Any],
    active_context: InvocationContext | None,
    deadline: float | None = None,
) -> tuple[OperationLedger | None, str | None]:
    """Refuse a replay before any backend I/O and persist the intent.

    A ledger that is configured but unusable fails closed: an unrecorded
    mutation would let a later call replay an unresolved effect.
    """
    ledger = _operation_ledger()
    if ledger is None or operation_kind not in {"write", "destructive"}:
        return None, None
    if active_context is None or active_context.target is None:
        return None, None
    identity = _effect_identity_for(capability_name, active_context.target.target_id, arguments)
    try:
        if ledger.blocks_replay(identity, deadline=deadline):
            raise PublicInvocationError(
                "UNRESOLVED_OUTCOME",
                "an earlier operation on this effect is unresolved; "
                "reconcile the device state before any retry",
                unknown_outcome=True,
            )
        ledger.record_intent(
            identity,
            target_id=active_context.target.target_id,
            operation=capability_name,
            principal=active_context.principal.subject,
            request_id=active_context.request_id,
            attempt=active_context.request_id,
            deadline=deadline,
        )
    except OperationLedgerError as exc:
        raise PublicInvocationError(
            "OPERATION_STATE_UNAVAILABLE",
            "durable operation state is unavailable; refusing to mutate",
        ) from exc
    return ledger, identity


def _required_attempt(context: InvocationContext | None) -> str:
    """The attempt token is identity-bound: settling without it must refuse
    (a suppressed refusal leaves the record blocking, never mis-settles)."""
    if context is None or not context.request_id:
        from local_home_devices_mcp.durable_operations import OperationLedgerError

        raise OperationLedgerError("attempt is required for every operation transition")
    return context.request_id


def _resolve_operation_state(
    ledger: OperationLedger | None, identity: str | None, *, attempt: str
) -> None:
    if ledger is None or identity is None:
        return
    try:
        ledger.resolve(identity, attempt=attempt)
    except OperationLedgerError as exc:  # pragma: no cover - defensive
        raise PublicInvocationError(
            "OPERATION_STATE_UNAVAILABLE",
            "durable operation state could not be updated after success",
        ) from exc


def _mark_operation_unresolved(
    ledger: OperationLedger | None, identity: str | None, *, attempt: str
) -> None:
    if ledger is None or identity is None:
        return
    with contextlib.suppress(OperationLedgerError):
        ledger.mark_unresolved(identity, attempt=attempt)


def _forensic_store() -> ForensicStore | None:
    raw = os.environ.get("MCP_FORENSIC_ROOT", "").strip()
    return ForensicStore(Path(raw)) if raw else None


def _active_target_id(active_context: InvocationContext | None) -> str | None:
    if active_context is None or active_context.target is None:
        return None
    return active_context.target.target_id


def _capture_forensic_detail(
    exc: BaseException,
    active_context: InvocationContext | None,
) -> str | None:
    store = _forensic_store()
    if store is None:
        return None
    return store.capture(
        exc,
        operation_id=getattr(active_context, "operation_id", "") or "-",
        target_id=_active_target_id(active_context),
    )


VERIFIED_OUTCOMES = frozenset({"APPLIED_VERIFIED", "NO_CHANGE_VERIFIED", "REFUSED_NO_MUTATION"})
UNRESOLVED_OUTCOMES = frozenset(
    {
        "MUTATION_OUTCOME_UNKNOWN",
        "READBACK_MISMATCH",
        "ACK_SCHEDULED",
        "APPLIED_UNVERIFIED",
        "DEADLINE_EXCEEDED",
        "CANCELLED",
    }
)


def _receipt_sources(result: Any) -> tuple[list[Mapping[str, Any]], Any]:
    """Return every canonical receipt mapping plus the bare envelope, if any."""
    if isinstance(result, Mapping):
        sources: list[Mapping[str, Any]] = [result]
        envelope = None
    else:
        structured = getattr(result, "structured_content", None)
        sources = [structured] if isinstance(structured, Mapping) else []
        envelope = result
    for source in list(sources):
        error = source.get("error")
        if isinstance(error, Mapping):
            sources.append(error)
    return sources, envelope


def _normalize_receipt(result: Any) -> tuple[set[str], bool, set[bool]]:
    """Collect outcomes, unknown flags and every success flag from one receipt."""
    sources, envelope = _receipt_sources(result)
    outcomes: set[str] = set()
    unknown = False
    successes: set[bool] = set()
    for source in sources:
        outcome = source.get("outcome")
        if isinstance(outcome, str):
            outcomes.add(outcome)
        if source.get("unknown_outcome") is True:
            unknown = True
        if isinstance(source.get("success"), bool):
            successes.add(source["success"])
    if envelope is not None:
        attribute = getattr(envelope, "outcome", None)
        if isinstance(attribute, str):
            outcomes.add(attribute)
        if getattr(envelope, "unknown_outcome", None) is True:
            unknown = True
    return outcomes, unknown, successes


def _settlement_for_result(result: Any, *, mutation: bool = True) -> str:
    """Map one callback result to a durable settlement decision, failing closed.

    A normal return is not proof of a confirmed physical effect. Only one
    unambiguous, non-contradictory verified outcome settles a mutation; nested
    unknown flags, conflicting receipts and acceptance/unverified outcomes keep
    replay blocking.
    """
    outcomes, unknown, successes = _normalize_receipt(result)
    if unknown or len(outcomes) > 1 or len(successes) > 1:
        return "unresolved"
    success = next(iter(successes), None)
    outcome = next(iter(outcomes), None)
    if outcome in UNRESOLVED_OUTCOMES:
        return "unresolved"
    if outcome in VERIFIED_OUTCOMES:
        if outcome in {"APPLIED_VERIFIED", "NO_CHANGE_VERIFIED"} and success is False:
            return "unresolved"
        return "resolved"
    if not mutation:
        return "resolved"
    return "unresolved"


def _settle_operation_state(
    ledger: OperationLedger | None,
    identity: str | None,
    result: Any,
    *,
    mutation: bool = True,
    attempt: str,
) -> None:
    if ledger is None or identity is None:
        return
    if _settlement_for_result(result, mutation=mutation) == "unresolved":
        _mark_operation_unresolved(ledger, identity, attempt=attempt)
        return
    _resolve_operation_state(ledger, identity, attempt=attempt)


async def _invoke_public_component[T](
    gate: OperationGate,
    settings: Settings,
    capability_name: str,
    arguments: Mapping[str, Any],
    principal: Principal,
    callback: Callable[[], Awaitable[T]],
) -> T:
    """Run every public MCP component through one typed governance boundary."""
    manifest = gate.manifest(capability_name)
    maximum = effective_response_limit(manifest, settings)
    set_wire_response_limit(maximum)
    deadline = time.monotonic() + manifest_timeout_seconds(manifest)
    operation_kind = str(manifest["operation_kind"])
    execution_started = False
    active_context: InvocationContext | None = None
    admitted: list[tuple[OperationLedger | None, str | None]] = []

    _require_replay_protection(settings, operation_kind)

    async def _admit() -> None:
        # Runs inside the guard after target resolution and identity derivation
        # but before the one-shot grant is consumed. Ledger I/O is blocking, so
        # it runs in a worker; the worker is owned by the invocation so a
        # cancellation cannot orphan its result.
        context = current_context()
        worker = asyncio.create_task(
            asyncio.to_thread(
                _guard_operation_state,
                capability_name,
                operation_kind,
                arguments,
                context,
                None if context is None else context.deadline,
            )
        )
        if context is not None:
            context.ownership.completion = worker
        try:
            # Shield: cancelling the invocation must not cancel the ledger worker
            # mid-write; ownership is kept and its result is settled on completion.
            admitted.append(await asyncio.shield(worker))
            if context is not None:
                context.ownership.completion = None
        except asyncio.CancelledError:
            settle = asyncio.create_task(_settle_abandoned_admission(worker, context))
            if context is not None:
                context.ownership.completion = settle

            def _clear(task: asyncio.Task[None], ctx: InvocationContext | None = context) -> None:
                if ctx is not None and ctx.ownership.completion is task:
                    ctx.ownership.completion = None

            settle.add_done_callback(_clear)
            raise

    async def _release_admission() -> None:
        if admitted and admitted[0][0] is not None and admitted[0][1] is not None:
            ledger, identity = admitted[0]
            assert ledger is not None and identity is not None
            context = current_context()
            await asyncio.to_thread(ledger.resolve, identity, attempt=_required_attempt(context))

    try:
        async with gate.guard_async(
            capability_name,
            arguments,
            principal,
            deadline=deadline,
            admission=_admit,
            release_admission=_release_admission,
        ):
            execution_started = True
            active_context = current_context()
            ledger, identity = admitted[0] if admitted else (None, None)
            result = await callback()
            await asyncio.to_thread(
                _settle_operation_state,
                ledger,
                identity,
                result,
                mutation=operation_kind in {"write", "destructive"},
                attempt=_required_attempt(active_context),
            )
            if encoded_response_bytes(result) > maximum:
                raise PublicInvocationError(
                    "RESPONSE_TOO_LARGE",
                    f"final response exceeds {maximum} bytes",
                )
            return result
    except TimeoutError as exc:
        tracked_dispatch = active_context is not None and active_context.mutation_dispatch_tracked
        may_have_dispatched = (
            active_context is None or not tracked_dispatch or (active_context.mutation_dispatched)
        )
        unknown = (
            execution_started and operation_kind in {"write", "destructive"} and may_have_dispatched
        )
        if (
            not unknown
            and execution_started
            and operation_kind in {"write", "destructive"}
            and active_context is not None
            and active_context.mutation_dispatch_tracked
            and not active_context.mutation_dispatched
        ):
            # Preflight ended without dispatch: the reserved intent can be released.
            ledger_value = locals().get("ledger")
            identity_value = locals().get("identity")
            if ledger_value is not None and identity_value is not None:
                with contextlib.suppress(OperationLedgerError):
                    await asyncio.to_thread(
                        ledger_value.resolve,
                        identity_value,
                        attempt=active_context.request_id,
                    )
        if unknown:
            await asyncio.to_thread(
                _mark_operation_unresolved,
                locals().get("ledger"),
                locals().get("identity"),
                attempt=_required_attempt(active_context),
            )
            raise PublicInvocationError(
                "UNKNOWN_OUTCOME",
                "operation deadline exceeded after mutation execution started; "
                "reconcile state before any retry",
                unknown_outcome=True,
            ) from exc
        raise PublicInvocationError("DEADLINE_EXCEEDED", "operation deadline exceeded") from exc
    except LegacyToolFailure as exc:
        raise PublicInvocationError(exc.code, str(exc)) from exc
    except PublicInvocationError:
        raise
    except CapabilityUnavailable as exc:
        raise PublicInvocationError("CAPABILITY_UNAVAILABLE", str(exc)) from exc
    except RateLimitExceeded as exc:
        raise PublicInvocationError("RATE_LIMITED", str(exc)) from exc
    except TargetNotFound as exc:
        raise PublicInvocationError("TARGET_NOT_FOUND", str(exc)) from exc
    except AmbiguousTarget as exc:
        raise PublicInvocationError("AMBIGUOUS_TARGET", str(exc)) from exc
    except TargetNotAuthorized as exc:
        raise PublicInvocationError("TARGET_NOT_AUTHORIZED", str(exc)) from exc
    except TargetError as exc:
        raise PublicInvocationError("INVALID_TARGET", str(exc)) from exc
    except ArtifactError as exc:
        raise PublicInvocationError("ARTIFACT_UNAVAILABLE", "artifact is unavailable") from exc
    except PolicyError as exc:
        raise PublicInvocationError("FORBIDDEN", str(exc)) from exc
    except ManifestError as exc:
        logging.getLogger(__name__).error(
            "capability contract failed for %s: %s", capability_name, type(exc).__name__
        )
        raise PublicInvocationError(
            "INTERNAL_CONTRACT_ERROR", "internal capability contract failure"
        ) from exc
    except Exception as exc:
        logging.getLogger(__name__).error(
            "public component failed for %s: %s",
            capability_name,
            type(exc).__name__,
        )
        detail_ref = _capture_forensic_detail(exc, active_context)
        raise PublicInvocationError(
            "INTERNAL",
            "internal component failure",
            raw_detail_ref=detail_ref,
        ) from exc


def _unwrap_legacy_failure(exc: BaseException) -> LegacyToolFailure | None:
    """Recover a typed LegacyToolFailure wrapped by FastMCP's ToolError.

    FastMCP re-raises tool-function exceptions as ``ToolError(...) from e``,
    so the original adapter failure survives as the exception cause. Walk a
    bounded cause/context chain to find it; generic ToolErrors with no typed
    legacy origin return None and keep their public masking semantics.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(5):
        if current is None or id(current) in seen:
            return None
        seen.add(id(current))
        if isinstance(current, LegacyToolFailure):
            return current
        current = current.__cause__ or current.__context__
    return None


def _install_policy_middleware(
    mcp: Any,
    gate: OperationGate,
    settings: Settings,
) -> None:
    from fastmcp.exceptions import ToolError
    from fastmcp.server.middleware import AuthMiddleware, Middleware

    from tools.validators import ValidationError

    # FastMCP's AuthMiddleware filters list responses and independently rejects
    # unauthorized direct execution. It is skipped by FastMCP for stdio.
    mcp.add_middleware(AuthMiddleware(auth=_manifest_authorization_check(gate)))

    class InvocationPolicyMiddleware(Middleware):
        async def on_call_tool(self, context: Any, call_next: Any) -> Any:
            name = str(context.message.name)
            arguments = dict(context.message.arguments or {})
            principal = _principal_from_fastmcp(settings)

            async def callback() -> Any:
                try:
                    return await call_next(context)
                except ValidationError as exc:
                    raise PublicInvocationError("INVALID_ARGUMENT", str(exc)) from exc
                except ToolError as exc:
                    # FastMCP wraps every tool-function exception into a
                    # generic ToolError before middleware sees it, which
                    # would strip the legacy adapter's stable error code
                    # (review thread PRRT_kwDOSSqfeM6-GH-_). Recover the
                    # typed LegacyToolFailure from the exception chain so
                    # the gate can map the machine-readable code through.
                    legacy = _unwrap_legacy_failure(exc)
                    if legacy is not None:
                        raise legacy from exc
                    raise

            try:
                return await _invoke_public_component(
                    gate,
                    settings,
                    name,
                    arguments,
                    principal,
                    callback,
                )
            except PublicInvocationError as exc:
                raise ToolError(str(exc)) from exc

    mcp.add_middleware(InvocationPolicyMiddleware())


def _register_legacy_tools(mcp: Any) -> None:
    from tools.iot_config import register_iot_config_tools
    from tools.iot_control import register_iot_control_tools
    from tools.iot_devices import register_iot_device_tools
    from tools.iot_discovery import register_iot_discovery_tools
    from tools.iot_hikvision import register_hikvision_tools
    from tools.iot_meta import register_iot_meta_tools
    from tools.iot_mqtt import register_iot_mqtt_tools
    from tools.iot_openhasp import register_openhasp_tools
    from tools.iot_tuya import register_iot_tuya_tools

    proxy = LegacyRegistrationProxy(mcp)
    register_iot_device_tools(proxy)
    register_iot_discovery_tools(proxy)
    register_iot_control_tools(proxy)
    register_iot_config_tools(proxy)
    register_iot_mqtt_tools(proxy)
    register_iot_meta_tools(proxy)
    register_iot_tuya_tools(proxy)
    register_openhasp_tools(proxy)
    register_hikvision_tools(proxy)


def _register_mock_tools(mcp: Any, artifact_store: ArtifactStore) -> None:
    state = {"power": False, "brightness": 50}

    @mcp.tool  # type: ignore[untyped-decorator]
    def mock_get_state(identifier: str = "dev_mock_light") -> dict[str, Any]:
        return {"identifier": identifier, **state}

    @mcp.tool  # type: ignore[untyped-decorator]
    def mock_set_power(identifier: str, power: bool) -> dict[str, Any]:
        state["power"] = power
        return {"identifier": identifier, **state}

    @mcp.tool  # type: ignore[untyped-decorator]
    async def mock_wait(
        identifier: str = "dev_mock_light",
        delay_seconds: float = 1.0,
    ) -> dict[str, Any]:
        import asyncio

        if delay_seconds < 0 or delay_seconds > 5:
            raise ValueError("delay_seconds must be between 0 and 5")
        await asyncio.sleep(delay_seconds)
        return {"identifier": identifier, "waited_seconds": delay_seconds}

    @mcp.tool  # type: ignore[untyped-decorator]
    def mock_capture_snapshot(
        identifier: str = "dev_mock_light",
    ) -> dict[str, Any]:
        context = current_context()
        if context is None or context.target is None:
            raise ArtifactError("artifact creation requires an authorized target context")
        metadata = artifact_store.save(
            b"\x89PNG\r\n\x1a\nmock-device-snapshot",
            "image/png",
            owner_subject=context.principal.subject,
            target_id=context.target.target_id,
            operation="mock_capture_snapshot",
        )
        return {
            "identifier": identifier,
            "artifact_id": metadata.artifact_id,
            "uri": f"artifact://{metadata.artifact_id}",
            "media_type": metadata.media_type,
            "size": metadata.size,
            "sha256": metadata.sha256,
            "expires_at": metadata.expires_at,
        }


def _register_artifact_resource(
    mcp: Any,
    artifact_store: ArtifactStore,
    gate: OperationGate,
    settings: Settings,
) -> None:
    @mcp.resource(  # type: ignore[untyped-decorator]
        "artifact://{artifact_id}",
        mime_type="application/octet-stream",
    )
    async def read_artifact(artifact_id: str) -> bytes:
        principal = _principal_from_fastmcp(settings)

        async def callback() -> bytes:
            _metadata, content = artifact_store.read(
                artifact_id,
                requester_subject=principal.subject,
                allow_admin="devices:admin" in principal.scopes,
            )
            return content

        try:
            return await _invoke_public_component(
                gate,
                settings,
                "artifact_read",
                {"artifact_id": artifact_id},
                principal,
                callback,
            )
        except PublicInvocationError as exc:
            raise ArtifactError(str(exc)) from exc


def build_server(
    settings: Settings | None = None,
) -> tuple[Any, OperationGate]:
    from fastmcp import FastMCP
    from starlette.responses import JSONResponse

    settings = settings or load_settings()
    from .targeting import TargetResolver

    target_resolver: TargetResolver
    if settings.mock_mode:
        from .mock_runtime import MOCK_MANIFESTS

        raw_tool_catalog = MOCK_MANIFESTS
        target_resolver = MockTargetResolver()
    else:
        from tools.constants import TOOL_MANIFESTS

        raw_tool_catalog = TOOL_MANIFESTS
        target_resolver = LegacyTargetResolver(settings)

    public_catalog = build_public_catalog(raw_tool_catalog)
    tool_catalog = {
        name: manifest
        for name, manifest in public_catalog.items()
        if component_kind(manifest) == "tool"
    }
    gate = OperationGate(
        settings,
        public_catalog,
        target_resolver=target_resolver,
    )
    artifact_store = ArtifactStore(
        settings.artifact_root,
        max_artifact_bytes=settings.max_artifact_bytes,
        max_store_bytes=settings.max_artifact_store_bytes,
        retention_seconds=settings.artifact_retention_seconds,
    )
    mcp = FastMCP(
        name="Local Home Devices",
        version=package_version(),
        auth=_build_auth(settings),
    )

    if settings.mock_mode:
        _register_mock_tools(mcp, artifact_store)
    else:
        from .legacy_compat import install_legacy_safety

        install_legacy_safety(settings)
        _register_legacy_tools(mcp)
    _register_artifact_resource(mcp, artifact_store, gate, settings)

    for name, manifest in tool_catalog.items():
        if not is_runtime_active(manifest):
            mcp.disable(keys={f"tool:{name}"})
    _install_policy_middleware(mcp, gate, settings)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Any) -> JSONResponse:
        return JSONResponse(
            {
                "status": "healthy",
                "service": "local-home-devices-mcp",
                "version": package_version(),
                "transport": settings.transport,
                "auth_profile": settings.auth_profile,
                "mock_mode": settings.mock_mode,
            }
        )

    @mcp.custom_route("/ready", methods=["GET"])
    async def ready(_request: Any) -> JSONResponse:
        # Operator readiness bypasses caller filtering but includes mandatory
        # local dependency state, not just registration counts.
        listed_tools = await mcp.list_tools(run_middleware=False)
        registered_tools = {str(getattr(tool, "name", tool)) for tool in listed_tools}
        active_tools = {
            name for name, manifest in tool_catalog.items() if is_runtime_active(manifest)
        }
        unexpected_tools = sorted(registered_tools - set(tool_catalog))
        missing_tools = sorted(active_tools - registered_tools)

        templates = await mcp.list_resource_templates(run_middleware=False)
        registered_templates = {str(key) for key in templates}
        artifact_registered = any("artifact://" in item for item in registered_templates)
        resource_ok = artifact_registered and "artifact_read" in gate.catalog

        resolver_report = await target_resolver.readiness()
        artifact_report = artifact_store.readiness()
        dependency_ok = (
            resolver_report.get("status") == "ready" and artifact_report.get("status") == "ready"
        )
        structural_ok = not unexpected_tools and not missing_tools and resource_ok
        status = "ready" if structural_ok and dependency_ok else "not-ready"
        return JSONResponse(
            {
                "status": status,
                "registered_tools": len(registered_tools),
                "governed_components": len(gate.catalog),
                "unexpected_registered_tools": unexpected_tools,
                "missing_active_tools": missing_tools,
                "artifact_resource_governed": resource_ok,
                "dependencies": {
                    "target_registry": resolver_report,
                    "artifact_store": artifact_report,
                },
            },
            status_code=200 if status == "ready" else 503,
        )

    return mcp, gate


def run(settings: Settings | None = None) -> None:
    settings = settings or load_settings()
    mcp, _gate = build_server(settings)
    if settings.transport == "stdio":
        mcp.run(transport="stdio")
        return

    import uvicorn

    app = HttpBoundaryMiddleware(
        mcp.http_app(
            path=settings.mcp_path,
            json_response=True,
            stateless_http=True,
        ),
        settings,
    )
    uvicorn.run(
        app,
        host=settings.bind_host,
        port=settings.port,
        limit_concurrency=settings.http_max_connections,
        backlog=max(1, settings.http_queue_limit),
        h11_max_incomplete_event_size=settings.http_max_header_bytes,
    )


def capability_document(settings: Settings | None = None) -> str:
    settings = settings or load_settings()
    if settings.mock_mode:
        from .mock_runtime import MOCK_MANIFESTS as raw
    else:
        from tools.constants import TOOL_MANIFESTS as raw

    catalog = build_public_catalog(raw)
    return json.dumps(
        {
            "schema_version": CATALOG_SCHEMA_VERSION,
            "server_version": package_version(),
            "sdk_family": "fastmcp",
            "sdk_version": "3.4.6",
            "profiles": ADOPTION_PROFILES,
            "protocol_revisions": SUPPORTED_PROTOCOL_REVISIONS,
            "supported_transports": ["stdio", "streamable-http"],
            "active_transport": settings.transport,
            "auth_profile": settings.auth_profile,
            "supported_count": len(catalog),
            "active_count": sum(1 for manifest in catalog.values() if is_runtime_active(manifest)),
            "active_capability_ids": sorted(
                name for name, manifest in catalog.items() if is_runtime_active(manifest)
            ),
            "capabilities": list(catalog.values()),
        },
        sort_keys=True,
    )
