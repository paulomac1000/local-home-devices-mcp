from __future__ import annotations

from copy import deepcopy

import pytest

from local_home_devices_mcp.manifests import (
    MANIFEST_SCHEMA_VERSION,
    ManifestError,
    manifest_availability,
    normalize_manifest,
)
from tools.constants import TOOL_MANIFESTS

pytestmark = pytest.mark.unit


def raw(name: str) -> dict[str, object]:
    return deepcopy(TOOL_MANIFESTS[name])


def test_normalization_adds_canonical_contract():
    manifest = normalize_manifest(
        "iot_get_device_power",
        raw("iot_get_device_power"),
    )
    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION == 2
    assert manifest["id"] == "iot_get_device_power"
    assert manifest["operation_kind"] == "read"
    assert manifest["risk"] == "low"
    assert manifest["active_state"] == "active"
    assert manifest["authorization_scopes"] == ["devices:read"]
    assert manifest["concurrency"] == {"scope": "target", "limit": 1, "queue_limit": 1}
    assert manifest["extensions"]["confidentiality"] == "public"
    assert manifest["extensions"]["target_binding"]["silent_fallback"] is False
    assert "side_effects" not in manifest
    assert "timeout_ms" not in manifest
    assert "concurrent_safe" not in manifest


def test_read_positive_mutation_claims_are_forced_fail_closed():
    manifest = normalize_manifest(
        "iot_get_device_power",
        raw("iot_get_device_power"),
    )
    assert manifest["idempotent"] is True
    assert manifest["retryable"] is False
    assert manifest["reversible"] is False
    assert manifest["idempotency_key_required"] is False


def test_legacy_write_is_inactive_until_typed_adapter_migration():
    manifest = normalize_manifest("iot_set_power", raw("iot_set_power"))
    assert manifest["operation_kind"] == "write"
    assert manifest["risk"] == "medium"
    assert manifest["active_state"] == "inactive"
    assert manifest["authorization_scopes"] == ["devices:power:write"]
    assert manifest["idempotent"] is False
    assert manifest["reversible"] is False
    assert manifest["retryable"] is False


def test_raw_command_is_critical_destructive_and_inactive():
    manifest = normalize_manifest(
        "iot_execute_command",
        raw("iot_execute_command"),
    )
    assert manifest["operation_kind"] == "destructive"
    assert manifest["risk"] == "critical"
    assert manifest["active_state"] == "inactive"
    assert manifest["requires_confirmation"] is True
    assert manifest["approval"]["enforcement"] == "server-side"


def test_canonical_manifest_rejects_invalid_risk():
    canonical = normalize_manifest(
        "iot_get_device_power",
        raw("iot_get_device_power"),
    )
    canonical["risk"] = "UNKNOWN"
    with pytest.raises(ManifestError, match="invalid risk"):
        normalize_manifest("iot_get_device_power", canonical)


def test_camera_snapshot_confidentiality_is_extension_and_scope_is_explicit():
    manifest = normalize_manifest(
        "hikvision_take_snapshot",
        raw("hikvision_take_snapshot"),
    )
    assert manifest["extensions"]["confidentiality"] == "personal"
    assert manifest["authorization_scopes"] == ["camera:snapshot:sensitive"]


def test_discovery_is_inactive_write_while_it_persists_cache():
    manifest = normalize_manifest(
        "iot_discover_devices",
        raw("iot_discover_devices"),
    )
    assert manifest["operation_kind"] == "write"
    assert manifest["risk"] == "medium"
    assert manifest["active_state"] == "inactive"


def test_runtime_availability_is_separate_from_lifecycle():
    legacy = raw("iot_get_device_power")
    legacy["active_state"] = "degraded"
    manifest = normalize_manifest("iot_get_device_power", legacy)
    assert manifest["active_state"] == "active"
    assert manifest_availability(manifest) == "degraded"


def test_unknown_legacy_capability_never_defaults_to_read():
    legacy = raw("iot_get_device_power")
    legacy["name"] = "new_unreviewed_capability"
    with pytest.raises(ManifestError, match="reviewed allowlist"):
        normalize_manifest("new_unreviewed_capability", legacy)


@pytest.mark.parametrize("field", ["risk", "side_effects"])
def test_missing_legacy_safety_classification_fails_registration(field: str):
    legacy = raw("iot_get_device_power")
    legacy.pop(field)
    with pytest.raises(ManifestError, match="required"):
        normalize_manifest("iot_get_device_power", legacy)


def test_changed_legacy_safety_classification_fails_registration():
    legacy = raw("iot_get_device_power")
    legacy["side_effects"] = "write"
    legacy["risk"] = "WRITE"
    with pytest.raises(ManifestError, match="classification changed"):
        normalize_manifest("iot_get_device_power", legacy)


def test_hikvision_sidecar_capabilities_stay_inactive_regardless_of_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Withdrawn surface (GH_2YUb): no env flag combination may activate it."""
    monkeypatch.delenv("HIKVISION_DOCKER_SIDECAR_ENABLED", raising=False)
    monkeypatch.delenv("HIKVISION_DOCKER_SIDECAR_TOKEN", raising=False)

    inactive = normalize_manifest("hikvision_container_status", raw("hikvision_container_status"))
    assert inactive["active_state"] == "inactive"

    monkeypatch.setenv("HIKVISION_DOCKER_SIDECAR_ENABLED", "1")
    monkeypatch.setenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "test-token")
    still_inactive = normalize_manifest(
        "hikvision_container_status", raw("hikvision_container_status")
    )
    assert still_inactive["active_state"] == "inactive"


def test_hikvision_restart_stays_inactive_when_sidecar_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HIKVISION_DOCKER_SIDECAR_ENABLED", "1")
    monkeypatch.setenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "test-token")

    manifest = normalize_manifest("hikvision_restart_container", raw("hikvision_restart_container"))

    assert manifest["active_state"] == "inactive"


def _valid_v2_manifest() -> dict:
    from copy import deepcopy

    from local_home_devices_mcp.manifests import normalize_manifest
    from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS

    return deepcopy(normalize_manifest("mock_get_state", MOCK_MANIFESTS["mock_get_state"]))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("idempotency", {}),
        ("reconciliation", None),
        ("result_bounded", "yes"),
        ("contract_revision", None),
        ("publication", {"model": "unknown", "implies_verification": False}),
        ("runtime_identity", {"supported": "no", "level": "none"}),
    ],
)
def test_v2_blocks_are_validated_semantically(field: str, value: object) -> None:
    from local_home_devices_mcp.manifests import ManifestError, validate_manifest

    manifest = _valid_v2_manifest()
    manifest[field] = value
    with pytest.raises(ManifestError):
        validate_manifest(manifest)


def test_missing_idempotent_is_rejected_before_upgrade() -> None:
    """A canonical read without idempotent is refused, not silently repaired."""
    from local_home_devices_mcp.manifests import ManifestError, normalize_manifest

    raw = _valid_v2_manifest()
    raw.pop("idempotent")
    raw["schema_version"] = 1
    with pytest.raises(ManifestError, match="idempotent"):
        normalize_manifest("mock_get_state", raw)


def test_snapshot_creation_declares_artifact_publication_without_fake_reconciliation() -> None:
    from local_home_devices_mcp.manifests import normalize_manifest
    from local_home_devices_mcp.mock_runtime import MOCK_MANIFESTS

    manifest = normalize_manifest("mock_capture_snapshot", MOCK_MANIFESTS["mock_capture_snapshot"])
    assert manifest["publication"] == {"model": "artifact", "implies_verification": False}
    assert manifest["reconciliation"] == {
        "supported": False,
        "required_after_ambiguous_dispatch": True,
        "method": "none",
    }
