"""RED regressions for CR-02/CR-03: target identity isolation and normalization.

CR-02: an unidentifiable record in the inventory must not abort resolution of
valid devices (ACL filtering included).
CR-03: an explicit null target_id must never become the string "None".
"""

from __future__ import annotations

import ipaddress

import pytest

from local_home_devices_mcp.targeting import (
    AmbiguousTarget,
    BoundTarget,
    TargetError,
    TargetNotFound,
    resolve_exact_target,
    target_id_for,
)

pytestmark = pytest.mark.unit


class _Settings:
    allow_direct_ip_targets = False
    allowed_networks = (ipaddress.ip_network("192.168.0.0/16"),)


VALID = {
    "ip": "192.168.1.100",
    "name": "Tasmota_Test",
    "type": "tasmota",
    "mac": "AA:BB:CC:DD:EE:FF",
}
UNIDENTIFIABLE = {"ip": "192.168.1.102", "name": "OpenHASP_Test", "type": "openhasp"}


class TestUnidentifiableRecordIsolation:
    """CR-02: invalid identities fail closed individually."""

    def test_mixed_inventory_still_resolves_valid_by_name(self):
        target = resolve_exact_target("Tasmota_Test", [VALID, UNIDENTIFIABLE], _Settings())
        assert target.address == "192.168.1.100"

    def test_mixed_inventory_still_resolves_valid_by_generated_id(self):
        generated = target_id_for(VALID)
        target = resolve_exact_target(generated, [UNIDENTIFIABLE, VALID], _Settings())
        assert target.target_id == generated

    def test_acl_filter_isolates_unidentifiable_records(self):
        allowed = frozenset({target_id_for(VALID)})
        target = resolve_exact_target(
            "Tasmota_Test", [VALID, UNIDENTIFIABLE], _Settings(), allowed_target_ids=allowed
        )
        assert target.target_id == target_id_for(VALID)

    def test_unidentifiable_record_cannot_be_bound_even_when_named(self):
        """A name match on an identity-less record fails closed (typed error)."""
        with pytest.raises(TargetError):
            resolve_exact_target("OpenHASP_Test", [UNIDENTIFIABLE], _Settings())

    def test_unidentifiable_under_restricted_acl_not_found(self):
        with pytest.raises(TargetNotFound):
            resolve_exact_target(
                "Tasmota_Test",
                [UNIDENTIFIABLE],
                _Settings(),
                allowed_target_ids=frozenset({"dev_someone_else"}),
            )

    def test_duplicate_identity_is_ambiguous_not_silent(self):
        twin = dict(VALID)
        with pytest.raises(AmbiguousTarget):
            resolve_exact_target("Tasmota_Test", [VALID, twin], _Settings())


class TestExplicitNullTargetId:
    """CR-03: null must be absent, not the string 'None'."""

    def test_null_target_id_generates_stable_id(self):
        record = {"target_id": None, "name": "Tasmota_Test", "mac": "AA:BB:CC:DD:EE:FF"}
        generated = target_id_for(record)
        assert generated != "None"
        assert generated.startswith("dev_")

    def test_null_target_id_record_resolves_by_generated_id(self):
        record = {
            "target_id": None,
            "ip": "192.168.1.100",
            "name": "Tasmota_Test",
            "mac": "AA:BB:CC:DD:EE:FF",
        }
        generated = target_id_for(record)
        target = resolve_exact_target(generated, [record], _Settings())
        assert target.target_id == generated

    def test_null_and_absent_target_id_agree(self):
        with_null = {"target_id": None, "name": "Tasmota_Test", "mac": "AA:BB:CC:DD:EE:FF"}
        without = {"name": "Tasmota_Test", "mac": "AA:BB:CC:DD:EE:FF"}
        assert target_id_for(with_null) == target_id_for(without)

    def test_blank_and_null_target_id_agree(self):
        with_null = {"target_id": None, "name": "Tasmota_Test", "mac": "AA:BB:CC:DD:EE:FF"}
        with_blank = {"target_id": "   ", "name": "Tasmota_Test", "mac": "AA:BB:CC:DD:EE:FF"}
        assert target_id_for(with_null) == target_id_for(with_blank)


class TestIdentitySymmetry:
    """CR-03: one canonical identity contract across resolution and projection."""

    def test_target_id_for_matches_bound_target_id(self):
        target = resolve_exact_target("Tasmota_Test", [VALID], _Settings())
        assert isinstance(target, BoundTarget)
        assert target.target_id == target_id_for(VALID)

    def test_unidentifiable_record_raises_typed_error_directly(self):
        with pytest.raises(TargetError):
            target_id_for(UNIDENTIFIABLE)
