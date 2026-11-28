"""Unit tests for input validation module (zero I/O)."""

import pytest

from tools.validators import (
    ValidationError,
    validate_ascii_command_payload,
    validate_brightness,
    validate_channel,
    validate_http_url,
    validate_ip_format,
    validate_json_object,
    validate_openhasp_telnet_command,
    validate_power_state,
    validate_required_string,
    validate_sha256_hex,
)

pytestmark = pytest.mark.unit


class TestValidateRequiredString:
    """Tests for validate_required_string."""

    def test_accepts_valid_string(self):
        assert validate_required_string("hello", "name") == "hello"

    def test_rejects_empty_string(self):
        with pytest.raises(ValidationError, match="name is required"):
            validate_required_string("", "name")

    def test_rejects_none(self):
        with pytest.raises(ValidationError, match="name is required"):
            validate_required_string(None, "name")

    def test_rejects_whitespace_only(self):
        with pytest.raises(ValidationError):
            validate_required_string("   ", "name")

    def test_strips_whitespace(self):
        assert validate_required_string("  hello  ", "name") == "hello"


class TestValidatePowerState:
    """Tests for validate_power_state."""

    @pytest.mark.parametrize("state", ["ON", "OFF", "TOGGLE", "on", "off", "toggle", " On "])
    def test_valid_states(self, state):
        result = validate_power_state(state)
        assert result in ("ON", "OFF", "TOGGLE")

    @pytest.mark.parametrize("state", ["", "FOO", "ONN", "123", "ON OFF"])
    def test_invalid_states(self, state):
        with pytest.raises(ValidationError, match="Invalid state"):
            validate_power_state(state)


class TestValidateBrightness:
    """Tests for validate_brightness."""

    @pytest.mark.parametrize("value", [0, 1, 50, 100])
    def test_valid_values(self, value):
        assert validate_brightness(value) == value

    @pytest.mark.parametrize("value", [-1, -100, 101, 200])
    def test_invalid_values(self, value):
        with pytest.raises(ValidationError, match="Brightness must be 0-100"):
            validate_brightness(value)


class TestValidateChannel:
    """Tests for validate_channel."""

    @pytest.mark.parametrize("channel", [1, 2, 10])
    def test_valid_channels(self, channel):
        assert validate_channel(channel) == channel

    @pytest.mark.parametrize("channel", [0, -1, -100])
    def test_invalid_channels(self, channel):
        with pytest.raises(ValidationError, match="Channel must be >= 1"):
            validate_channel(channel)


class TestValidateIpFormat:
    """Tests for validate_ip_format."""

    @pytest.mark.parametrize("ip", ["192.168.1.1", "10.0.0.1", "0.0.0.0", "255.255.255.255"])
    def test_valid_ips(self, ip):
        assert validate_ip_format(ip) == ip

    @pytest.mark.parametrize("ip", ["", "notanip", "1.2.3", "abc.def.ghi.jkl", "1.2.3.4.5"])
    def test_invalid_ips(self, ip):
        with pytest.raises(ValidationError, match="Invalid IP address format"):
            validate_ip_format(ip)


class TestOpenHASPTelnetCommand:
    """Tests for OpenHASP raw Telnet allowlist validation."""

    @pytest.mark.parametrize(
        "command",
        ["backlight", "backlight on", "backlight 255", "page 1", "statusupdate"],
    )
    def test_valid_commands(self, command):
        assert validate_openhasp_telnet_command(command) == command

    @pytest.mark.parametrize(
        "command",
        ["restart", "factoryreset", "update http://example.invalid/a.bin", "jsonl {}", ""],
    )
    def test_rejects_unlisted_commands(self, command):
        with pytest.raises(ValidationError):
            validate_openhasp_telnet_command(command)


class TestStructuredStringValidators:
    """Tests for JSON object and HTTP URL validators."""

    def test_validate_json_object(self):
        assert validate_json_object('{"idle1": 20}', "config_json") == '{"idle1": 20}'

    @pytest.mark.parametrize("value", ["[]", "not-json", ""])
    def test_validate_json_object_rejects_invalid_values(self, value):
        with pytest.raises(ValidationError):
            validate_json_object(value, "config_json")

    def test_validate_http_url(self):
        assert (
            validate_http_url("https://example.invalid/firmware.bin", "firmware_url")
            == "https://example.invalid/firmware.bin"
        )

    @pytest.mark.parametrize("value", ["ftp://example.invalid/a.bin", "/tmp/a.bin", ""])
    def test_validate_http_url_rejects_invalid_values(self, value):
        with pytest.raises(ValidationError):
            validate_http_url(value, "firmware_url")


class TestValidateSha256Hex:
    """Tests for validate_sha256_hex."""

    def test_accepts_lowercase_digest(self):
        digest = "a" * 64
        assert validate_sha256_hex(digest, "hash") == digest

    def test_normalizes_uppercase_to_lowercase(self):
        assert validate_sha256_hex("A" * 64, "hash") == "a" * 64

    def test_rejects_wrong_length(self):
        with pytest.raises(ValidationError, match="64-character"):
            validate_sha256_hex("a" * 63, "hash")

    def test_rejects_non_hex_characters(self):
        with pytest.raises(ValidationError, match="64-character"):
            validate_sha256_hex("g" * 64, "hash")

    def test_rejects_none(self):
        with pytest.raises(ValidationError, match="required"):
            validate_sha256_hex(None, "hash")


class TestValidateAsciiCommandPayload:
    """Tests for validate_ascii_command_payload."""

    def test_returns_payload_unchanged(self):
        payload = "  SetPinRole 6 1  "
        assert validate_ascii_command_payload(payload, "command", 512) == payload

    def test_accepts_max_length(self):
        payload = "a" * 512
        assert validate_ascii_command_payload(payload, "command", 512) == payload

    def test_rejects_over_max_length(self):
        with pytest.raises(ValidationError, match="firmware limit is 512"):
            validate_ascii_command_payload("a" * 513, "command", 512)

    def test_rejects_empty(self):
        with pytest.raises(ValidationError, match="required"):
            validate_ascii_command_payload("", "command", 512)

    def test_rejects_none(self):
        with pytest.raises(ValidationError, match="required"):
            validate_ascii_command_payload(None, "command", 512)

    def test_rejects_whitespace_only(self):
        with pytest.raises(ValidationError, match="whitespace-only"):
            validate_ascii_command_payload(" \t ", "command", 512)

    def test_rejects_non_ascii(self):
        with pytest.raises(ValidationError, match="pure ASCII"):
            validate_ascii_command_payload("cmd \u0105", "command", 512)

    def test_rejects_control_characters(self):
        with pytest.raises(ValidationError, match="control character"):
            validate_ascii_command_payload("cmd\nnext", "command", 512)

    def test_rejects_delete_character(self):
        with pytest.raises(ValidationError, match="control character"):
            validate_ascii_command_payload("cmd\x7f", "command", 512)

    def test_rejects_double_quotes(self):
        with pytest.raises(ValidationError, match="double quotes"):
            validate_ascii_command_payload('echo "hi"', "command", 512)

    def test_accepts_printable_ascii_punctuation(self):
        payload = "backlog led_baseColor #FF0000; led_enableAll 1 <&>?'!"
        assert validate_ascii_command_payload(payload, "command", 512) == payload
