"""Stable target selection, exact matching, and private-network confinement."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .config import Settings

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,127}$")


class TargetError(ValueError):
    pass


class TargetNotFound(TargetError):
    pass


class AmbiguousTarget(TargetError):
    pass


class TargetNotAuthorized(TargetError):
    pass


@dataclass(frozen=True, slots=True)
class BoundTarget:
    target_id: str
    address: str
    display_name: str
    fingerprint: str


class TargetResolver(Protocol):
    async def resolve(
        self,
        selector: str,
        *,
        allowed_target_ids: frozenset[str] | None = None,
    ) -> BoundTarget: ...

    async def revalidate(self, target: BoundTarget) -> None: ...

    async def readiness(self) -> Mapping[str, Any]: ...


def _normalized_identity_parts(device: Mapping[str, Any]) -> list[str]:
    parts: list[str] = []
    for key in ("device_id", "serial", "mac", "target_id"):
        raw = device.get(key)
        if raw is None:
            # Null identity attributes are absent, not the string "None"
            # (review thread PRRT_kwDOSSqfeM6-FvUp): a Tuya record with a
            # valid device_id and mac=None must not fail MAC normalization.
            continue
        value = str(raw).strip()
        if not value:
            continue
        if key == "mac":
            compact = re.sub(r"[^0-9A-Fa-f]", "", value).lower()
            if len(compact) != 12:
                raise TargetError("device MAC address is not a stable 48-bit identifier")
            value = compact
        else:
            value = value.casefold()
        parts.append(f"{key}:{value}")
    return parts


def _fingerprint(device: Mapping[str, Any]) -> str:
    parts = _normalized_identity_parts(device)
    if not parts:
        raise TargetError("device has no stable identity attributes")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _explicit_target_id(device: Mapping[str, Any]) -> str:
    """Return the declared target id, treating null/blank as absent (CR-03)."""
    raw = device.get("target_id")
    return "" if raw is None else str(raw).strip()


def _safe_target_id(device: Mapping[str, Any]) -> str | None:
    """Return the stable target id, or None for an unidentifiable record.

    CR-02: an invalid identity fails closed for that record only; it must
    never abort resolution of other valid devices.
    """
    try:
        return target_id_for(device)
    except TargetError:
        return None


def target_id_for(device: Mapping[str, Any]) -> str:
    explicit = _explicit_target_id(device)
    return explicit or f"dev_{_fingerprint(device)[:20]}"


def validate_address(address: str, settings: Settings) -> str:
    try:
        parsed = ipaddress.ip_address(address.strip())
    except ValueError as exc:
        raise TargetError(f"invalid IP address: {address!r}") from exc
    if not isinstance(parsed, ipaddress.IPv4Address):
        raise TargetError("only IPv4 device targets are supported")
    if parsed.is_multicast or parsed.is_unspecified or parsed.is_loopback:
        raise TargetNotAuthorized(f"target address {parsed} is not a device address")
    if not any(parsed in network for network in settings.allowed_networks):
        raise TargetNotAuthorized(f"target address {parsed} is outside allowed networks")
    return str(parsed)


def normalize_selector(selector: str) -> str:
    value = selector.strip()
    if not value:
        raise TargetError("target selector must not be empty")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        if not _SAFE_NAME.fullmatch(value):
            raise TargetError("target selector contains unsupported characters") from None
        return value.casefold()


def resolve_exact_target(
    selector: str,
    devices: Iterable[Mapping[str, Any]],
    settings: Settings,
    *,
    allowed_target_ids: frozenset[str] | None = None,
) -> BoundTarget:
    normalized = normalize_selector(selector)
    records = list(devices)
    if allowed_target_ids is not None:
        records = [
            record
            for record in records
            if (record_id := _safe_target_id(record)) is not None
            and record_id in allowed_target_ids
        ]

    try:
        parsed_selector = ipaddress.ip_address(normalized)
    except ValueError:
        parsed_selector = None

    if parsed_selector is not None:
        if not settings.allow_direct_ip_targets:
            raise TargetNotFound(f"{selector!r}: direct IP targets are disabled")
        matches = [
            device
            for device in records
            if str(device.get("ip", "")).strip() == str(parsed_selector)
        ]
    else:
        matches = []
        for device in records:
            candidates = {
                _explicit_target_id(device).casefold(),
                str(device.get("name", "")).strip().casefold(),
            }
            # Generated stable IDs (dev_<fingerprint>) must resolve the same
            # device as the name that produced them (review thread
            # PRRT_kwDOSSqfeM6-FvUh); unidentifiable records are skipped
            # instead of aborting the match (CR-02). Exact casefold
            # comparison only - no partial-name matching.
            device_id = _safe_target_id(device)
            if device_id is not None:
                candidates.add(device_id.casefold())
            candidates.discard("")
            if normalized in candidates:
                matches.append(device)

    # An unidentifiable record can never be bound: drop it BEFORE the
    # ambiguity check so a stale identity-less entry cannot shadow a valid
    # device of the same name, and cannot create a wrong bind (CR-02).
    matches = [device for device in matches if _safe_target_id(device) is not None]

    if not matches:
        if allowed_target_ids is not None:
            reason = "no exact target match in authorized namespace"
        elif parsed_selector is not None and not settings.allow_direct_ip_targets:
            reason = "direct IP targets are disabled"
        elif parsed_selector is not None:
            reason = "address is not bound to a discovered stable target"
        else:
            reason = "no exact target match"
        raise TargetNotFound(f"{selector!r}: {reason}")
    if len(matches) > 1:
        raise AmbiguousTarget(f"{selector!r} matched {len(matches)} devices")

    device = matches[0]
    address = validate_address(str(device.get("ip", "")), settings)
    return BoundTarget(
        target_id=target_id_for(device),
        address=address,
        display_name=str(device.get("name") or address),
        fingerprint=_fingerprint(device),
    )


def revalidate_binding(
    bound: BoundTarget,
    current: Mapping[str, Any],
    settings: Settings,
) -> None:
    address = validate_address(str(current.get("ip", "")), settings)
    if address != bound.address:
        raise TargetNotAuthorized("target address changed after authorization")
    try:
        current_id = target_id_for(current)
        current_fingerprint = _fingerprint(current)
    except TargetError as exc:
        # A bound target that lost its stable identity mid-invocation is an
        # authorization failure, not a generic invalid-target error.
        raise TargetNotAuthorized("target identity changed after authorization") from exc
    if current_id != bound.target_id or current_fingerprint != bound.fingerprint:
        raise TargetNotAuthorized("target identity changed after authorization")
