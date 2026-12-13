"""RED regressions for CR-04: projection typing and untrusted omission names.

Synthetic canaries only.

- Allowlisted leaf values must be type-enforced; unexpected nested types are
  omitted, never copied through.
- Omitted-key NAMES are untrusted configuration: a key name carrying a secret
  canary must not reach the model, and diagnostics must stay bounded.
- Non-string legacy payloads must pass the canonical sanitizer, not bypass it.
"""

from __future__ import annotations

import json

import pytest

from tools.iot_openhasp import _project_safe_config

pytestmark = pytest.mark.unit

CANARY_NAME = "SYNTHETIC_CANARY_NAME_7f3a"
CANARY_VALUE = "SYNTHETIC_CANARY_VALUE_9c21"


class TestTypedLeafProjection:
    def test_non_int_gui_leaf_omitted(self):
        projection = _project_safe_config(
            {
                "gui": {
                    "bckl": 255,
                    "idle1": {"nested": CANARY_VALUE},
                    "idle2": ["list", CANARY_VALUE],
                },
            }
        )
        assert projection is not None
        fields = projection["fields"]["gui"]
        assert fields == {"bckl": 255}

    def test_bool_is_not_copied_as_int(self):
        projection = _project_safe_config({"gui": {"bckl": True}})
        assert projection is not None
        assert "bckl" not in projection["fields"].get("gui", {})

    def test_non_str_mqtt_name_omitted(self):
        projection = _project_safe_config({"mqtt": {"name": {"x": CANARY_VALUE}}})
        assert projection is not None
        assert "name" not in projection["fields"].get("mqtt", {})

    def test_overlong_mqtt_name_omitted(self):
        projection = _project_safe_config({"mqtt": {"name": "N" * 500}})
        assert projection is not None
        assert "name" not in projection["fields"].get("mqtt", {})

    def test_control_chars_in_name_omitted(self):
        projection = _project_safe_config({"mqtt": {"name": "OpenHASP\nTest"}})
        assert projection is not None
        assert "name" not in projection["fields"].get("mqtt", {})

    def test_safe_leaf_values_retained(self):
        projection = _project_safe_config(
            {"gui": {"bckl": 200, "bcklinv": 0}, "mqtt": {"name": "OpenHASP_Test"}}
        )
        assert projection is not None
        assert projection["fields"]["gui"] == {"bckl": 200, "bcklinv": 0}
        assert projection["fields"]["mqtt"] == {"name": "OpenHASP_Test"}


class TestUntrustedOmissionNames:
    def test_secret_bearing_key_name_never_egresses(self):
        projection = _project_safe_config(
            {
                "gui": {"bckl": 255},
                f"pass_{CANARY_NAME}": {"x": 1},
                "mqtt": {"name": "OpenHASP_Test", f"field_{CANARY_NAME}": 1},
            }
        )
        assert projection is not None
        rendered = json.dumps(projection)
        # Case-normalized comparison (F02 review): the projection lowercases
        # key names before deciding, so the canary must be absent in ANY case.
        assert CANARY_NAME.casefold() not in rendered.casefold()
        assert "field_" not in rendered
        # Diagnostics stay bounded: an omission count is always reported.
        assert isinstance(projection.get("omitted_count"), int)
        assert projection["omitted_count"] >= 2

    def test_known_section_names_are_reported(self):
        projection = _project_safe_config({"wifi": {"ssid": "x"}, "gui": {"bckl": 1}})
        assert projection is not None
        # wifi is a fixed schema section name and may be echoed.
        assert "wifi" in projection["omitted_keys"]
        # Its nested leaf name is device-controlled and is never echoed.
        assert "wifi.ssid" not in projection["omitted_keys"]
        assert projection["omitted_count"] == 1


class TestCanonicalBoundaryNonString:
    def test_non_string_payload_passes_sanitizer(self):
        from local_home_devices_mcp.legacy_compat import normalize_legacy_result

        payload = {"nested": {"pass": CANARY_VALUE}, "name": "OpenBK_Test"}
        result = normalize_legacy_result(payload)
        rendered = json.dumps(result)
        assert CANARY_VALUE not in rendered
        assert "OpenBK_Test" in rendered

    def test_list_payload_passes_sanitizer(self):
        from local_home_devices_mcp.legacy_compat import normalize_legacy_result

        result = normalize_legacy_result([{"pwd": CANARY_VALUE}])
        assert CANARY_VALUE not in json.dumps(result)
