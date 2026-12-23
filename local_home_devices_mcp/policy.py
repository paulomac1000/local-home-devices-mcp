"""Transport-independent authorization, targeting, concurrency, and ownership."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import random
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

from tools.validators import ValidationError as ToolsValidationError

from . import pilot_grant
from .config import Settings
from .effect_identity import canonical_effect_identity
from .manifests import (
    ManifestError,
    is_runtime_active,
    manifest_availability,
    manifest_timeout_seconds,
    normalize_catalog,
)
from .targeting import (
    BoundTarget,
    TargetError,
    TargetResolver,
    normalize_selector,
    validate_address,
)

T = TypeVar("T")


class PolicyError(PermissionError):
    pass


class CapabilityUnavailable(PolicyError):
    pass


class RateLimitExceeded(PolicyError):
    pass


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    scopes: frozenset[str]
    transport: str
    target_ids: frozenset[str] | None = None


@dataclass(slots=True)
class BackendOwnership:
    """Backend work that may outlive the client response deadline."""

    completion: asyncio.Future[Any] | asyncio.Task[Any] | None = None


@dataclass(slots=True)
class InvocationContext:
    principal: Principal
    request_id: str
    deadline: float
    settings: Settings
    operation_kind: str
    target: BoundTarget | None
    ownership: BackendOwnership = field(default_factory=BackendOwnership)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    dispatch_lock: threading.Lock = field(default_factory=threading.Lock)
    mutation_dispatched: bool = False
    mutation_dispatch_tracked: bool = False
    trace_id: str = ""
    correlation_id: str = ""
    operation_id: str = ""
    idempotency_key: str | None = None
    causation_id: str | None = None


_current_context: ContextVar[InvocationContext | None] = ContextVar(
    "mcp_invocation_context",
    default=None,
)


def current_context() -> InvocationContext | None:
    return _current_context.get()


def register_backend_completion(
    completion: asyncio.Future[Any] | asyncio.Task[Any],
) -> None:
    """Keep concurrency ownership until detached backend work actually stops."""
    context = current_context()
    if context is None:
        raise RuntimeError("backend completion requires an invocation context")
    previous = context.ownership.completion
    if previous is completion:
        pass
    elif previous is not None and not previous.done():
        raise RuntimeError("invocation already owns another backend worker")
    # A finished worker no longer owns anything: the slot is free for the
    # next owned worker of the same invocation (e.g. admission worker ->
    # grant consumption worker).
    context.ownership.completion = completion


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("operation deadline exceeded")
    return remaining


class AsyncSlidingWindowLimiter:
    def __init__(
        self,
        limit: int = 60,
        window_seconds: float = 60.0,
        max_principals: int = 4096,
    ) -> None:
        if limit < 1 or window_seconds <= 0 or max_principals < 1:
            raise ValueError("rate limiter bounds must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_principals = max_principals
        self._events: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()
        self._next_prune_at = 0.0

    def _prune_locked(self, now: float, *, force: bool = False) -> None:
        if not force and now < self._next_prune_at:
            return
        cutoff = now - self.window_seconds
        for key in list(self._events):
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                del self._events[key]
        self._next_prune_at = now + min(5.0, self.window_seconds / 4)

    async def check(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        cutoff = now - self.window_seconds
        async with self._lock:
            self._prune_locked(now)
            events = self._events.get(key)
            if events is None:
                if len(self._events) >= self.max_principals:
                    self._prune_locked(now, force=True)
                if len(self._events) >= self.max_principals:
                    raise RateLimitExceeded("rate limiter principal capacity exceeded")
                events = deque()
                self._events[key] = events
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.limit:
                raise RateLimitExceeded("rate limit exceeded")
            events.append(now)

    @property
    def entry_count(self) -> int:
        return len(self._events)


@dataclass(slots=True)
class _PermitEntry:
    semaphore: asyncio.Semaphore
    limit: int
    users: int = 0


@dataclass(slots=True)
class _PermitLease:
    manager: AsyncConcurrencyManager
    key: str
    entry: _PermitEntry
    released: bool = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self.manager._release(self.key, self.entry)


class AsyncConcurrencyManager:
    """Bounded keyed semaphore registry implementing canonical scope + limit."""

    def __init__(self) -> None:
        self._entries: dict[str, _PermitEntry] = {}

    async def acquire(
        self,
        key: str,
        *,
        limit: int,
        timeout: float,
        queue_limit: int | None = None,
    ) -> _PermitLease:
        entry = self._entries.get(key)
        if entry is None:
            entry = _PermitEntry(asyncio.Semaphore(limit), limit)
            self._entries[key] = entry
        elif entry.limit != limit:
            raise PolicyError("concurrency contract changed while capability is active")
        if queue_limit is not None and entry.users >= limit + queue_limit:
            raise PolicyError("capability concurrency queue is full")

        entry.users += 1
        acquired = False
        try:
            await asyncio.wait_for(entry.semaphore.acquire(), timeout=timeout)
            acquired = True
            return _PermitLease(self, key, entry)
        except TimeoutError as exc:
            raise PolicyError("capability concurrency wait exceeded deadline") from exc
        finally:
            if not acquired:
                entry.users -= 1
                if entry.users == 0:
                    self._entries.pop(key, None)

    def _release(self, key: str, entry: _PermitEntry) -> None:
        entry.semaphore.release()
        entry.users -= 1
        if entry.users == 0 and self._entries.get(key) is entry:
            self._entries.pop(key, None)

    @property
    def entry_count(self) -> int:
        return len(self._entries)


def _stable_digest(*parts: object) -> str:
    canonical = "|".join(str(part) for part in parts)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_identities(
    *,
    principal: Principal,
    capability_name: str,
    arguments: Mapping[str, Any],
    target_id: str | None,
    operation_kind: str,
    request_id: str,
) -> dict[str, str | None]:
    """Return the server-owned identity set for one invocation.

    The model never supplies these values; any caller-provided copy inside
    ``arguments`` is ignored. Each identity keeps a distinct lifecycle:
    ``request_id`` is one call, ``operation_id`` is the logical operation
    (stable across retries of the same effect), ``idempotency_key`` is the
    dedup/replay key for mutations, ``correlation_id`` groups related events
    for one principal/target/capability, ``causation_id`` names the parent
    event (none for a top-level call) and ``trace_id`` is an independent
    observability context.
    """
    effect = canonical_effect_identity(target_id, capability_name, arguments)
    mutation = operation_kind in {"write", "destructive"}
    return {
        "trace_id": f"{random.getrandbits(128):032x}",
        "correlation_id": "cor_"
        + _stable_digest(principal.subject, target_id or "-", capability_name)[:32],
        "operation_id": ("op_" + effect[:32]) if mutation else f"op_{request_id}",
        "idempotency_key": effect if mutation else None,
        "causation_id": None,
    }


class OperationGate:
    def __init__(
        self,
        settings: Settings,
        raw_catalog: Mapping[str, Mapping[str, Any]],
        *,
        target_resolver: TargetResolver | None = None,
        rate_limit_per_minute: int = 60,
        rate_limit_max_principals: int = 4096,
    ) -> None:
        self.settings = settings
        self.catalog = normalize_catalog(raw_catalog)
        self.target_resolver = target_resolver
        self.rate_limiter = AsyncSlidingWindowLimiter(
            rate_limit_per_minute,
            max_principals=rate_limit_max_principals,
        )
        self.concurrency = AsyncConcurrencyManager()
        self.locks = self.concurrency
        self._supervisors: set[asyncio.Task[None]] = set()

    def manifest(self, capability_name: str) -> Mapping[str, Any]:
        try:
            return self.catalog[capability_name]
        except KeyError as exc:
            raise ManifestError(f"unclassified capability: {capability_name}") from exc

    def authorize(
        self,
        capability_name: str,
        arguments: Mapping[str, Any],
        principal: Principal,
    ) -> None:
        manifest = self.manifest(capability_name)
        if capability_name == "iot_execute_command" and "force" in arguments:
            raise PolicyError("model input cannot override dangerous-operation policy")
        if not is_runtime_active(manifest):
            raise CapabilityUnavailable(
                f"{capability_name} is {manifest['active_state']} "
                f"({manifest_availability(manifest)})"
            )

        operation = str(manifest["operation_kind"])
        extensions = manifest.get("extensions")
        is_pilot_mutation = isinstance(extensions, Mapping) and bool(
            extensions.get("pilot_mutation")
        )
        if is_pilot_mutation:
            self._authorize_pilot_grant(capability_name, arguments)
        elif operation in {"write", "destructive"} and not self.settings.write_enabled:
            raise PolicyError("write operations are disabled by the operator")
        if (
            operation == "destructive" or manifest["risk"] == "critical"
        ) and not self.settings.dangerous_enabled:
            raise PolicyError("dangerous operations are disabled by the operator")

        if "devices:admin" not in principal.scopes:
            required = {str(item) for item in manifest["authorization_scopes"]}
            missing = sorted(required - principal.scopes)
            if missing:
                raise PolicyError(f"missing required scopes: {', '.join(missing)}")

        if manifest["requires_confirmation"]:
            raise PolicyError(
                "capability requires a server-verified approval record and is not invokable"
            )

        if (
            capability_name == "iot_set_power"
            and str(arguments.get("state", "")).upper() == "TOGGLE"
        ):
            raise PolicyError("TOGGLE is non-idempotent; request explicit ON or OFF")
        if "timeout_seconds" in arguments:
            maximum = manifest_timeout_seconds(manifest)
            try:
                requested = float(arguments["timeout_seconds"])
            except (TypeError, ValueError) as exc:
                raise PolicyError("timeout_seconds must be numeric") from exc
            if requested <= 0 or requested > maximum:
                raise PolicyError(f"timeout_seconds must be between 0 and {maximum:g}")

        for key in ("target_id", "identifier", "ip", "ip_address"):
            value = arguments.get(key)
            if not isinstance(value, str):
                continue
            try:
                validated = validate_address(value, self.settings)
            except TargetError:
                if key in {"ip", "ip_address"}:
                    raise
                continue
            if validated and not self.settings.allow_direct_ip_targets:
                raise PolicyError(
                    "literal IP targets are disabled; use an exact target_id or device name"
                )

    @staticmethod
    def selector(arguments: Mapping[str, Any]) -> str | None:
        for key in ("target_id", "identifier", "ip_address", "ip"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    @staticmethod
    def authorize_selector(
        selector: str | None,
        principal: Principal,
    ) -> None:
        """Reject selectors provably outside the caller namespace before resolution."""
        if selector is None or "devices:admin" in principal.scopes or principal.target_ids is None:
            return
        normalized = normalize_selector(selector)
        allowed = {normalize_selector(item) for item in principal.target_ids}
        if normalized.startswith("dev_") and normalized not in allowed:
            raise PolicyError(f"principal is not authorized for target selector: {selector}")

    async def _resolve_target(
        self,
        arguments: Mapping[str, Any],
        principal: Principal,
    ) -> BoundTarget | None:
        selector = self.selector(arguments)
        if selector is None:
            return None
        self.authorize_selector(selector, principal)
        if self.target_resolver is None:
            raise PolicyError("target resolver is unavailable for a target-bearing capability")
        allowed = None if "devices:admin" in principal.scopes else principal.target_ids
        return await self.target_resolver.resolve(
            selector,
            allowed_target_ids=allowed,
        )

    @staticmethod
    def authorize_target(
        target: BoundTarget | None,
        principal: Principal,
    ) -> None:
        if target is None or "devices:admin" in principal.scopes:
            return
        if principal.target_ids is not None and target.target_id not in principal.target_ids:
            raise PolicyError(f"principal is not authorized for target: {target.target_id}")

    def _authorize_pilot_target(self, capability_name: str, target: BoundTarget | None) -> None:
        manifest = self.catalog.get(capability_name)
        if not manifest:
            return
        extensions = manifest.get("extensions")
        if not (isinstance(extensions, Mapping) and extensions.get("pilot_mutation")):
            return
        grant = pilot_grant.get_active_grant()
        if grant is not None:
            if target is None or target.target_id != grant.target_id:
                raise PolicyError(
                    "pilot grant binds a different target identity: "
                    f"grant={grant.target_id}, resolved="
                    f"{target.target_id if target else '<no target>'}"
                )
            return
        allowed = self.settings.pilot_mutation_targets
        if not allowed:
            return
        target_id = target.target_id if target else None
        if target_id is None or target_id not in allowed:
            raise PolicyError(
                "pilot mutations are restricted to explicit targets "
                f"(MCP_PILOT_MUTATION_TARGETS); "
                f"{target_id if target_id else '<no target>'} is not in the allowlist"
            )

    def _authorize_pilot_grant(self, capability_name: str, arguments: Mapping[str, Any]) -> None:
        from local_home_devices_mcp.pilot_grant import (
            GrantConsumedError,
            LedgerUnavailableError,
            check_argument_bind,
            check_not_expired,
            check_token,
        )

        if not self.settings.pilot_mutations_enabled:
            raise PolicyError(
                "pilot mutation is disabled by the operator "
                "(set MCP_PILOT_MUTATIONS_ENABLED=1 to authorize this capability)"
            )
        grant = pilot_grant.get_active_grant()
        if grant is None:
            raise PolicyError(
                "pilot mutation mode is enabled but no operator grant is configured "
                "(set MCP_PILOT_MUTATION_GRANT); refusing to mutate without a bound grant"
            )
        try:
            check_token(arguments.get("pilot_grant_token"), grant)
            check_not_expired(grant, datetime.now(UTC))
            if grant.operation != capability_name:
                raise PolicyError(
                    f"pilot grant binds operation {grant.operation!r}, not {capability_name!r}"
                )
            extensions = self.catalog[capability_name].get("extensions")
            extensions = extensions if isinstance(extensions, Mapping) else {}
            expected_argument = str(
                extensions.get("pilot_expected_before_argument") or "expected_current_sha256"
            )
            payload_argument: str | None = None
            payload_argument_value = extensions.get("pilot_payload_argument")
            if payload_argument_value:
                payload_argument = str(payload_argument_value)
            elif grant.payload_sha256 is not None:
                raise PolicyError(
                    "pilot grant binds a payload digest, but this capability carries "
                    "no payload argument; unsupported grant configuration"
                )
            check_argument_bind(
                grant,
                dict(arguments),
                expected_before_argument=expected_argument,
                payload_argument=payload_argument,
            )
            channel_argument = extensions.get("pilot_channel_argument")
            if channel_argument:
                channel_value = extensions.get("pilot_channel_value")
                supplied = arguments.get(str(channel_argument))
                if supplied != channel_value:
                    raise PolicyError(
                        f"pilot grant binds this capability to "
                        f"{channel_argument}={channel_value!r}; refusing "
                        f"{supplied!r} without consuming the grant"
                    )
            # Consumption intentionally does NOT happen here (review thread
            # PRRT_kwDOSSqfeM6-GH_Y): the grant is consumed only after
            # target resolution, target authorization, grant-target binding
            # and revalidation all succeed, so a refused call never burns
            # the one-shot grant. See _consume_pilot_grant().
        except GrantConsumedError as exc:
            raise PolicyError(str(exc)) from exc
        except (LedgerUnavailableError, ValueError, ToolsValidationError) as exc:
            raise PolicyError(str(exc)) from exc

    def _consume_pilot_grant(self) -> None:
        """Consume the active pilot grant at the authorized execution boundary.

        Called only after the full authorization chain (token, expiry,
        operation, argument binds, target resolution, ACL, grant-target
        binding, concurrency permits, revalidation) has succeeded, exactly
        once per invocation. The ledger's flock keeps concurrent consumers
        race-safe: the loser receives GrantConsumedError -> PolicyError.
        """
        from local_home_devices_mcp.pilot_grant import (
            GrantConsumedError,
            LedgerUnavailableError,
            consume_operation,
        )

        grant = pilot_grant.get_active_grant()
        if grant is None:
            # Validated moments ago in authorize(); a vanished grant is an
            # internal sequencing error and fails closed.
            raise PolicyError("pilot grant disappeared between validation and consumption")
        # The ledger wait is bounded by BOTH the grant's remaining authority
        # and this invocation's absolute deadline, whichever is shorter.
        context = current_context()
        wait_deadline = context.deadline if context is not None else None
        try:
            consume_operation(
                grant,
                self.settings.pilot_grant_ledger_path,
                wait_deadline=wait_deadline,
            )
        except GrantConsumedError as exc:
            raise PolicyError(str(exc)) from exc
        except (LedgerUnavailableError, ValueError) as exc:
            raise PolicyError(str(exc)) from exc

    @staticmethod
    def _concurrency_key(
        manifest: Mapping[str, Any],
        principal: Principal,
        target: BoundTarget | None,
        arguments: Mapping[str, Any],
    ) -> str:
        concurrency = manifest["concurrency"]
        scope = str(concurrency["scope"])
        capability_id = str(manifest["id"])
        if scope == "global":
            return "global"
        if scope == "capability":
            return f"capability:{capability_id}"
        if scope == "principal":
            return f"principal:{principal.subject}"
        if scope == "target":
            if target is None:
                raise PolicyError("target concurrency requires a bound target")
            return f"target:{target.target_id}"
        if scope == "principal-target":
            if target is None:
                raise PolicyError("principal-target concurrency requires a bound target")
            return f"principal-target:{principal.subject}:{target.target_id}"

        extensions = manifest.get("extensions")
        key_argument = (
            extensions.get("concurrency_key_argument") if isinstance(extensions, Mapping) else None
        )
        if scope in {"credential", "resource", "custom"}:
            if not isinstance(key_argument, str) or not key_argument:
                raise PolicyError(
                    f"{scope} concurrency requires extensions.concurrency_key_argument"
                )
            value = arguments.get(key_argument)
            if not isinstance(value, str | int) or str(value) == "":
                raise PolicyError(f"missing concurrency key argument: {key_argument}")
            return f"{scope}:{value}"
        raise PolicyError(f"unsupported concurrency scope: {scope}")

    async def _acquire_permits(
        self,
        manifest: Mapping[str, Any],
        principal: Principal,
        target: BoundTarget | None,
        arguments: Mapping[str, Any],
        deadline: float,
    ) -> list[_PermitLease]:
        concurrency = manifest["concurrency"]
        key = self._concurrency_key(manifest, principal, target, arguments)
        queue_limit = concurrency.get("queue_limit")
        primary = await self.concurrency.acquire(
            key,
            limit=int(concurrency["limit"]),
            timeout=_remaining(deadline),
            queue_limit=int(queue_limit) if queue_limit is not None else None,
        )
        leases = [primary]
        global_limit = concurrency.get("global_limit")
        if global_limit is None or concurrency["scope"] == "global":
            return leases
        try:
            leases.append(
                await self.concurrency.acquire(
                    f"global-capability:{manifest['id']}",
                    limit=int(global_limit),
                    timeout=_remaining(deadline),
                )
            )
        except BaseException:
            primary.release()
            raise
        return leases

    def _defer_release(
        self,
        completion: asyncio.Future[Any] | asyncio.Task[Any],
        leases: list[_PermitLease],
    ) -> None:
        async def release_after_backend() -> None:
            try:
                await asyncio.shield(completion)
            except BaseException:
                pass
            finally:
                for lease in reversed(leases):
                    lease.release()

        task = asyncio.create_task(release_after_backend())
        self._supervisors.add(task)
        task.add_done_callback(self._supervisors.discard)

    @property
    def supervisor_count(self) -> int:
        return len(self._supervisors)

    @asynccontextmanager
    async def guard_async(
        self,
        capability_name: str,
        arguments: Mapping[str, Any],
        principal: Principal,
        *,
        deadline: float | None = None,
        admission: Callable[[], Any] | None = None,
        release_admission: Callable[[], Any] | None = None,
    ) -> AsyncIterator[Mapping[str, Any]]:
        manifest = self.manifest(capability_name)
        budget = manifest_timeout_seconds(manifest)
        ingress_deadline = time.monotonic() + budget
        absolute_deadline = (
            ingress_deadline if deadline is None else min(deadline, ingress_deadline)
        )
        context = InvocationContext(
            principal=principal,
            request_id=f"req_{time.time_ns():x}",
            deadline=absolute_deadline,
            settings=self.settings,
            operation_kind=str(manifest["operation_kind"]),
            target=None,
        )
        token = _current_context.set(context)
        leases: list[_PermitLease] = []
        deferred = False
        try:
            async with asyncio.timeout_at(absolute_deadline):
                await self.rate_limiter.check(principal.subject)
                self.authorize(capability_name, arguments, principal)
                target = await self._resolve_target(arguments, principal)
                self.authorize_target(target, principal)
                self._authorize_pilot_target(capability_name, target)
                context.target = target
                for name, value in derive_identities(
                    principal=principal,
                    capability_name=capability_name,
                    arguments=arguments,
                    target_id=target.target_id if target else None,
                    operation_kind=context.operation_kind,
                    request_id=context.request_id,
                ).items():
                    setattr(context, name, value)
                leases = await self._acquire_permits(
                    manifest,
                    principal,
                    target,
                    arguments,
                    absolute_deadline,
                )
                if target and self.target_resolver:
                    await self.target_resolver.revalidate(target)
                # Durable admission precedes grant consumption: a ledger
                # refusal must not burn the operator's one-shot grant.
                if admission is not None:
                    outcome = admission()
                    if inspect.isawaitable(outcome):
                        await outcome
                # Consume the one-shot grant only now: every authorization
                # and target-validation step has succeeded (GH_Y). The
                # ledger flock makes concurrent consumption race-safe.
                manifest_extensions = manifest.get("extensions")
                if isinstance(manifest_extensions, Mapping) and bool(
                    manifest_extensions.get("pilot_mutation")
                ):
                    try:
                        # The ledger flock and file I/O run in a worker
                        # thread: a contended or slow operator ledger must
                        # never block the event loop. The wait is bounded by
                        # the grant's remaining authority (see
                        # pilot_grant.consume_operation), and if this task is
                        # cancelled mid-consumption the worker still finishes
                        # atomically: the grant may burn, but no dispatch
                        # ever happens after a cancellation.
                        #
                        # The worker is registered as this invocation's owned
                        # backend completion: cancelling the awaiting
                        # coroutine cannot cancel the running thread, so the
                        # deferred release path must hold the concurrency
                        # permits until the protected I/O actually finished.
                        worker = asyncio.create_task(asyncio.to_thread(self._consume_pilot_grant))
                        register_backend_completion(worker)
                        await asyncio.shield(worker)
                    except BaseException:
                        if release_admission is not None:
                            outcome = release_admission()
                            if inspect.isawaitable(outcome):
                                await outcome
                        raise
                yield manifest
        finally:
            _current_context.reset(token)
            completion = context.ownership.completion
            if completion is not None and not completion.done() and leases:
                with context.dispatch_lock:
                    context.cancel_event.set()
                deferred = True
                self._defer_release(completion, leases)
            if not deferred:
                for lease in reversed(leases):
                    lease.release()

    async def invoke_async(
        self,
        capability_name: str,
        function: Callable[..., T] | Callable[..., Awaitable[T]],
        arguments: Mapping[str, Any],
        principal: Principal,
        *,
        deadline: float | None = None,
    ) -> T:
        bounded = dict(arguments)
        signature = inspect.signature(function)
        manifest = self.manifest(capability_name)
        maximum = manifest_timeout_seconds(manifest)
        if "timeout_seconds" in signature.parameters:
            requested = float(bounded.get("timeout_seconds", maximum))
            bounded["timeout_seconds"] = max(0.1, min(requested, maximum))
        async with self.guard_async(
            capability_name,
            bounded,
            principal,
            deadline=deadline,
        ):
            result = function(**bounded)
            if inspect.isawaitable(result):
                return await result
            return result

    def invoke(
        self,
        capability_name: str,
        function: Callable[..., T],
        arguments: Mapping[str, Any],
        principal: Principal,
    ) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self.invoke_async(
                    capability_name,
                    function,
                    arguments,
                    principal,
                )
            )
        raise RuntimeError("invoke() cannot be used in an active event loop; use invoke_async()")
