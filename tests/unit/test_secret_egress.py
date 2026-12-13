"""Secret-egress regression tests (issue #26).

Synthetic secret canaries only. No real device credentials, no network I/O.

Boundary under test:
1. `sanitize_response_data()` recursive redaction including compact
   credential aliases (pass/pwd/passwd), case and separator variants.
2. `openhasp_get_config` allowlisted projection - raw panel config must
   never reach a model.
3. `openhasp_download_file("config.json")` refusal (SECRET_EGRESS_BLOCKED).
4. `normalize_legacy_result()` canonical egress boundary - every
   model-visible legacy tool result is redacted even if the backend adapter
   forgot to sanitize.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from tools.constants import (
    _error_response,
    _error_response_extended,
    sanitize_response_data,
)

# Synthetic canaries - forbidden byte sequences that must never appear in
# any model-visible output, log, or error string.
CANARY_PASS = "SYNTHETIC_CANARY_PASS_VALUE_7f3a"
CANARY_PWD = "SYNTHETIC_CANARY_PWD_VALUE_9c21"
CANARY_PASSWD = "SYNTHETIC_CANARY_PASSWD_VALUE_4be8"
CANARY_PASSWORD = "SYNTHETIC_CANARY_PASSWORD_VALUE_d50b"
CANARY_TOKEN = "SYNTHETIC_CANARY_TOKEN_VALUE_e19f"
CANARY_LOCAL_KEY = "SYNTHETIC_CANARY_LOCAL_KEY_VALUE_2ac7"
ALL_CANARIES = [
    CANARY_PASS,
    CANARY_PWD,
    CANARY_PASSWD,
    CANARY_PASSWORD,
    CANARY_TOKEN,
    CANARY_LOCAL_KEY,
]


def _assert_no_canary_bytes(text: str) -> None:
    """Assert no synthetic canary value survives in serialized output."""
    for canary in ALL_CANARIES:
        assert canary not in text, f"canary leaked into model-visible output: {canary}"


class TestSanitizeResponseDataAliases:
    """Recursive redaction of compact credential aliases and variants."""

    def test_compact_alias_pass(self):
        data = {"mqtt": {"pass": CANARY_PASS}}
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)
        assert sanitized == json.dumps({"mqtt": {"pass": "<REDACTED>"}})

    def test_compact_alias_pwd(self):
        data = {"wifi": {"pwd": CANARY_PWD}}
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)
        assert sanitized == json.dumps({"wifi": {"pwd": "<REDACTED>"}})

    def test_compact_alias_passwd(self):
        data = {"broker": {"passwd": CANARY_PASSWD}}
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_case_variant(self):
        data = {"PassWord": CANARY_PASSWORD, "PWD": CANARY_PWD}
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_separator_variants(self):
        data = {
            "mqtt-password": CANARY_PASS,
            "mqtt.pass": CANARY_PASS,
            "mqtt pass": CANARY_PASS,
            "wifi_pwd": CANARY_PWD,
            "broker-passwd": CANARY_PASSWD,
        }
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_suffix_variants(self):
        data = {
            "mqtt_pass": CANARY_PASS,
            "wifi_pwd": CANARY_PWD,
            "user_passwd": CANARY_PASSWD,
        }
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_nested_lists(self):
        data = {
            "devices": [{"name": "Tasmota_Test", "pass": CANARY_PASS}, ["x", {"pwd": CANARY_PWD}]]
        }
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)
        assert "Tasmota_Test" in sanitized

    def test_deeply_nested(self):
        data = {"a": {"b": {"c": {"d": {"pass": CANARY_PASS}}}}}
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_string_content_redacted(self):
        data = {
            "content": (
                "boot: password=SYNTHETIC_CANARY_PASSWORD_VALUE_d50b"
                " && pass=SYNTHETIC_CANARY_PASS_VALUE_7f3a"
            )
        }
        sanitized = json.dumps(sanitize_response_data(data))
        _assert_no_canary_bytes(sanitized)

    def test_safe_fields_preserved(self):
        data = {
            "name": "OpenBK_Test",
            "ip": "192.168.1.100",
            "version": "1.17.482",
            "pass": CANARY_PASS,
        }
        sanitized = json.dumps(sanitize_response_data(data))
        assert "OpenBK_Test" in sanitized
        assert "192.168.1.100" in sanitized
        _assert_no_canary_bytes(sanitized)


class TestErrorResponseSanitization:
    """Error shaping must not leak credential-bearing text."""

    def test_error_response_redacts_credentials(self):
        message = f"connection failed with pass={CANARY_PASS} and password={CANARY_PASSWORD}"
        result = _error_response(message)
        _assert_no_canary_bytes(result)

    def test_error_response_extended_redacts_url_credentials(self):
        message = f"https://admin:{CANARY_PASS}@192.168.1.100/config.json request failed"
        result = _error_response_extended(code="HTTP_ERROR", message=message)
        _assert_no_canary_bytes(result)

    def test_error_response_extended_redacts_query_secrets(self):
        message = f"GET http://192.168.1.100/cm?password={CANARY_PASSWORD} timed out"
        result = _error_response_extended(code="DEADLINE_EXCEEDED", message=message)
        _assert_no_canary_bytes(result)

    def test_error_suggestion_redacted(self):
        result = _error_response_extended(
            code="INVALID_PARAM",
            message="bad parameter",
            suggestion=f"retry with pass={CANARY_PASS}",
        )
        _assert_no_canary_bytes(result)


class TestOpenHASPConfigProjection:
    """openhasp_get_config returns an allowlisted projection, never raw config."""

    def _panel_config(self) -> dict:
        return {
            "hasp": {"startpage": "1", "theme": "dark", "version": "0.7.0-rc13"},
            "gui": {"bckl": 255, "bcklinv": 0, "idle1": 30, "idle2": 120},
            "mqtt": {
                "host": "192.168.1.100",
                "port": 1883,
                "name": "OpenHASP_Test",
                "pass": CANARY_PASS,
                "user": "panel",
            },
            "wifi": {"ssid": "TestWiFi", "pwd": CANARY_PWD, "pass": CANARY_PASSWD},
            "custom_plugin_credential_field": CANARY_LOCAL_KEY,
            "auth_blob": CANARY_TOKEN,
        }

    def test_projection_never_returns_raw_config(self):
        from tools.iot_openhasp import _openhasp_get_config

        with patch("tools.iot_openhasp._get_http_client") as mock_client:
            mock_http = MagicMock()
            mock_http.get_json.return_value = self._panel_config()
            mock_client.return_value = mock_http
            result = _openhasp_get_config("192.168.1.100")

        _assert_no_canary_bytes(result)
        parsed = json.loads(result)
        assert parsed["success"] is True
        projection = parsed["data"]["config_projection"]
        assert "config" not in parsed["data"]
        assert projection["fields"]["gui"]["bckl"] == 255
        assert projection["fields"]["mqtt"]["name"] == "OpenHASP_Test"
        # Only schema-owned section names are echoed (F02); device-supplied
        # names - top-level or nested - are counted, never copied.
        assert "wifi" in projection["omitted_keys"]
        assert "custom_plugin_credential_field" not in projection["omitted_keys"]
        assert "mqtt.pass" not in projection["omitted_keys"]
        assert "mqtt.user" not in projection["omitted_keys"]
        assert projection["omitted_count"] >= 6
        assert projection["sections_present"] == ["hasp", "gui", "mqtt"]

    def test_projection_blocks_even_when_sanitizer_disabled(self):
        """Defense-in-depth: projection is structural, not sanitizer-dependent.

        Mutation-RED proof: deliberately removing the recursive sanitizer
        must NOT re-enable raw config egress.
        """
        from tools.iot_openhasp import _openhasp_get_config

        with (
            patch("tools.iot_openhasp._get_http_client") as mock_client,
            patch(
                "tools.constants.sanitize_response_data",
                side_effect=lambda data: data,
            ),
            patch("tools.constants._sanitize_secrets", side_effect=lambda text: text),
        ):
            mock_http = MagicMock()
            mock_http.get_json.return_value = self._panel_config()
            mock_client.return_value = mock_http
            result = _openhasp_get_config("192.168.1.100")

        _assert_no_canary_bytes(result)

    def test_unknown_schema_fails_closed(self):
        from tools.iot_openhasp import _openhasp_get_config, _project_safe_config

        assert _project_safe_config("not-a-dict") is None
        assert _project_safe_config(["list", "payload"]) is None

        with patch("tools.iot_openhasp._get_http_client") as mock_client:
            mock_http = MagicMock()
            mock_http.get_json.return_value = "opaque string schema"
            mock_client.return_value = mock_http
            result = _openhasp_get_config("192.168.1.100")

        parsed = json.loads(result)
        assert parsed["success"] is False
        assert parsed["error"]["code"] == "CONFIG_SCHEMA_UNSUPPORTED"


class TestOpenHASPDownloadRefusal:
    """config.json raw download is refused before any I/O."""

    def test_config_json_refused_with_no_io(self):
        from tools.iot_openhasp import _openhasp_download_file

        with patch("tools.iot_openhasp._get_http_client") as mock_client:
            mock_http = MagicMock()
            mock_client.return_value = mock_http
            result = _openhasp_download_file("192.168.1.100", "config.json")

        mock_http.get_text.assert_not_called()
        parsed = json.loads(result)
        assert parsed["success"] is False
        assert parsed["error"]["code"] == "SECRET_EGRESS_BLOCKED"
        _assert_no_canary_bytes(result)

    def test_other_file_content_sanitized(self):
        from tools.iot_openhasp import _openhasp_download_file

        content = f"startup: pass={CANARY_PASS}; setChannel 207 1"
        with patch("tools.iot_openhasp._get_http_client") as mock_client:
            mock_http = MagicMock()
            mock_http.get_text.return_value = content
            mock_client.return_value = mock_http
            result = _openhasp_download_file("192.168.1.100", "boot.cmd")

        _assert_no_canary_bytes(result)
        assert "setChannel 207 1" in result


class TestCanonicalEgressBoundary:
    """normalize_legacy_result redacts every model-visible legacy result."""

    def _normalize(self, value):
        from local_home_devices_mcp.legacy_compat import normalize_legacy_result

        return normalize_legacy_result(value)

    def test_success_payload_canary_redacted(self):
        payload = json.dumps(
            {
                "success": True,
                "data": {"device": {"name": "OpenBK_Test", "pass": CANARY_PASS}},
            }
        )
        result = json.dumps(self._normalize(payload))
        _assert_no_canary_bytes(result)
        assert "OpenBK_Test" in result

    def test_unsanitized_data_key_redacted_at_boundary(self):
        """A backend that skipped _success_response still cannot leak."""
        payload = json.dumps(
            {
                "success": True,
                "data": {"config": {"mqtt": {"pass": CANARY_PASS}}},
            }
        )
        result = json.dumps(self._normalize(payload))
        _assert_no_canary_bytes(result)

    def test_error_message_redacted(self):
        from local_home_devices_mcp.legacy_compat import LegacyToolFailure

        payload = json.dumps(
            {
                "success": False,
                "error": {
                    "code": "HTTP_ERROR",
                    "message": f"auth failed for https://admin:{CANARY_PASS}@host/x",
                },
            }
        )
        with pytest.raises(LegacyToolFailure) as excinfo:
            self._normalize(payload)
        _assert_no_canary_bytes(str(excinfo.value))

    def test_non_json_string_redacted(self):
        result = self._normalize(f"raw text pass={CANARY_PASS} trailing")
        _assert_no_canary_bytes(str(result))

    def test_canonical_receipt_redacted(self):
        payload = json.dumps(
            {
                "success": True,
                "outcome": "APPLIED_VERIFIED",
                "data": {"receipt": {"pass": CANARY_PASS, "channel": 207}},
            }
        )
        result = json.dumps(self._normalize(payload))
        _assert_no_canary_bytes(result)
