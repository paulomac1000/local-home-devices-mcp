# mypy: disable-error-code="untyped-decorator"
"""IoT Device Configuration Tools

Device configuration tools for OpenBK and Tasmota devices.
Uses the _DeviceHttpSession from http_session.py for HTTP communication.
"""

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from typing import Any

from tools.constants import (
    OPENBK_FLASHVARS_CHANNEL_FIRST,
    OPENBK_FLASHVARS_CHANNEL_LAST_USER,
    OPENBK_FLASHVARS_MAX_RETAIN_CHANNELS,
    OPENBK_FLASHVARS_VALUE_MAX,
    OPENBK_FLASHVARS_VALUE_MIN,
    OPENBK_PILOT_FLASHVARS_CHANNEL,
    OPENBK_PILOT_FLASHVARS_VALUE_MAX,
    OPENBK_PILOT_FLASHVARS_VALUE_MIN,
    OPENBK_STARTUP_BACKLOG_ITEM_MAX_BYTES,
    OPENBK_STARTUP_COMMAND_MAX_BYTES,
    OPENBK_STARTUP_CONFIG_STORAGE_MAX_BYTES,
    OPENBK_STARTUP_HTTP_FORM_MAX_BYTES,
    OPENBK_STARTUP_TOKENIZER_MAX_BYTES,
    _error_response_extended,
    _success_response,
    check_write_enabled,
    increment_tool_count,
    inject_tool_risk_prefix,
    sanitize_response_data,
    start_tool_context,
)
from tools.device_http_transport import DeviceConnectionError, _DeviceHttpSession
from tools.http_session_urls import _build_url
from tools.validators import (
    ValidationError,
    validate_ascii_command_payload,
    validate_channel_range,
    validate_flags_value,
    validate_mqtt_port,
    validate_name_pattern,
    validate_pin_range,
    validate_required_string,
    validate_sha256_hex,
)

__all__ = [
    "_configure_mqtt",
    "_execute_command",
    "_get_flashvars_channel",
    "_get_full_info",
    "_get_startup_config",
    "_pilot_restart",
    "_set_flags",
    "_set_flashvars_channel",
    "_set_friendly_name",
    "_set_gpio",
    "_set_name",
    "_set_startup_command",
    "_start_ha_discovery",
    "register_iot_config_tools",
]

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _resolve_or_fail(identifier: str) -> str | None:
    """Resolve identifier to IP or return None and let caller handle error."""
    from tools.iot_discovery import _resolve_ip

    return _resolve_ip(identifier)


def _build_unresolved_response(identifier: str) -> str:
    """Build standard error response when identifier cannot be resolved."""
    return _error_response_extended(
        code="NAME_NOT_RESOLVED",
        message=f"Could not resolve '{identifier}' to an IP address",
        suggestion=(
            "Run iot_discover_devices() first, then use iot_list_devices() to see available names"
        ),
    )


# Command blocklist for execute_command
_BLOCKED_COMMANDS = {"Format", "reset", "restart", "OtaUrl", "flash", "backlog"}

_STARTUP_FIELD_RE = re.compile(r'name="data" value="(.*?)">')
# Strict anchored extractors for /api/info fallback: the body can be
# truncated mid-"startcmd" after a long startup command (hprintf255 output
# exceeds the device's response buffer), so only exact quoted key/value
# pairs are accepted — never substring or unquoted lookalikes.
_OPENBK_MAC_FIELD_RE = re.compile(r'"mac"\s*:\s*"([^"]+)"')
_OPENBK_BUILD_FIELD_RE = re.compile(r'"build"\s*:\s*"([^"]+)"')
_PING_HOST_RE = re.compile(r'name="host" value="([^"]*)"')
_PING_DISCONNECT_RE = re.compile(r'name="disconnectTime" value="(-?\d+)"')


def _sha256_hex(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _with_outcome(error_response_json: str, outcome: str) -> str:
    data = json.loads(error_response_json)
    if isinstance(data, dict) and "error" in data:
        data["error"]["outcome"] = outcome
    return json.dumps(data)


def _parse_int_or_none(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):  # fmt: skip
        return None


def _parse_startup_command_page(html: str) -> str | None:
    """Extract the stored startup command from the /startup_command page HTML.

    The device renders the value unescaped inside a double-quoted attribute
    (http_fns.c:172-173 uses poststr, not poststr_escaped). A stored value
    containing a double quote therefore cannot be recovered byte-exactly at
    this firmware; returns None for both unparseable pages and such values.
    """
    match = _STARTUP_FIELD_RE.search(html)
    if match is None:
        return None
    value = match.group(1)
    return None if '"' in value else value


def _fetch_startup_command_page(session: _DeviceHttpSession) -> str | None:
    """Read the stored startup command byte-exactly via the device page.

    Raises:
        DeviceConnectionError: On transport failure.
    """
    url_path, _ = _build_url("openbk", "startup_command_page")
    html = session.get_form(url_path)
    return _parse_startup_command_page(html)


def _firmware_limits_receipt() -> dict[str, Any]:
    """Return the firmware-derived startup-command limits with upstream sources."""
    return {
        "http_form_bytes": {
            "max": OPENBK_STARTUP_HTTP_FORM_MAX_BYTES,
            "source": "src/httpserver/http_fns.c:1627 (char tmpA[512])",
        },
        "command_tokenizer_bytes": {
            "max": OPENBK_STARTUP_TOKENIZER_MAX_BYTES,
            "source": "src/cmnds/cmd_tokenizer.c:10 (MAX_CMD_LEN 512)",
        },
        "backlog_item_bytes": {
            "max": OPENBK_STARTUP_BACKLOG_ITEM_MAX_BYTES,
            "source": "src/cmnds/cmd_tasmota.c:106,122 (char copy[128]; bytes past 127 dropped)",
        },
        "config_storage_bytes": {
            "max": OPENBK_STARTUP_CONFIG_STORAGE_MAX_BYTES,
            "source": "src/new_pins.h:1232 (char initCommandLine[1568], BK7231N class)",
        },
        "effective_max_bytes": {
            "max": OPENBK_STARTUP_COMMAND_MAX_BYTES,
            "source": "smallest firmware buffer a payload must fit end-to-end",
        },
    }


def _validate_flashvars_channel(channel: int) -> int:
    """Bound a retained-channel index to the user-reachable FlashVars slots.

    CH200..CH207 are FlashVars slots 0..7. CH208..CH211 map to slots 8..11,
    which the firmware reserves for LED state (hal_flashVars_bk7231.c:544-547);
    CH212..CH264 map past MAX_RETAIN_CHANNELS=12 and are refused by the HAL
    bounds check (hal_flashVars_bk7231.c:524). Only CH200..CH207 are accepted.
    """
    if (
        isinstance(channel, bool)
        or not isinstance(channel, int)
        or not OPENBK_FLASHVARS_CHANNEL_FIRST <= channel <= OPENBK_FLASHVARS_CHANNEL_LAST_USER
    ):
        raise ValidationError(
            f"channel must be an integer in {OPENBK_FLASHVARS_CHANNEL_FIRST}.."
            f"{OPENBK_FLASHVARS_CHANNEL_LAST_USER} (FlashVars slots 0..7); other "
            "retained slots are LED-reserved or out of firmware capacity"
        )
    return channel


def _validate_flashvars_value(value: int, name: str = "value") -> int:
    """Bound a FlashVars value to the general signed 16-bit envelope."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not OPENBK_FLASHVARS_VALUE_MIN <= value <= OPENBK_FLASHVARS_VALUE_MAX
    ):
        raise ValidationError(
            f"{name} must be an integer in {OPENBK_FLASHVARS_VALUE_MIN}.."
            f"{OPENBK_FLASHVARS_VALUE_MAX}"
        )
    return value


def _validate_startup_command_payload(command: str) -> None:
    """Validate a startup-command payload against all firmware-derived limits.

    Checks, in order: printable ASCII without double quotes and control
    characters, total length <= 510 bytes (the operator-approved effective
    tokenizer boundary, one below the 511-character strcpy_safe ceiling
    shared by the HTTP form buffer and the tokenizer backing buffer), and
    each backlog item <= 127 bytes because cmnd_backlog silently drops
    bytes past the 127th of every ';'-separated item once a segment begins
    with the "backlog" command word.

    Raises:
        ValidationError: On the first violated rule.
    """
    validate_ascii_command_payload(command, "command", OPENBK_STARTUP_COMMAND_MAX_BYTES)
    in_backlog = False
    item_index = 0
    for segment in command.split(";"):
        item: str
        if in_backlog:
            item = segment
        else:
            first_word = segment.lstrip().split(" ", 1)[0] if segment.strip() else ""
            if first_word.lower() == "backlog":
                in_backlog = True
                item = segment.lstrip()[len("backlog") :].lstrip()
            else:
                continue
        item_index += 1
        if len(item) > OPENBK_STARTUP_BACKLOG_ITEM_MAX_BYTES:
            raise ValidationError(
                f"backlog item {item_index} is {len(item)} bytes; the firmware limit is "
                f"{OPENBK_STARTUP_BACKLOG_ITEM_MAX_BYTES} bytes per item "
                "(cmnd_backlog silently drops bytes beyond the limit)"
            )


# --------------------------------------------------------------------------- #
# Internal functions
# --------------------------------------------------------------------------- #


def _set_flags(identifier: str, flags: int, timeout_seconds: int = 10) -> str:
    """Set device configuration flags (bitfield) on an IoT device.

    Args:
        identifier: IP address or device name.
        flags: Bitfield of flags to set (0 to 2^64-1).
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        flags = validate_flags_value(flags)
    except ValidationError as exc:
        return _error_response_extended(
            code="INVALID_PARAM",
            message=str(exc),
            suggestion="Use a non-empty identifier and a non-negative 64-bit integer for flags.",
        )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    try:
        url_path, dev_type = _build_url(device_type, "set_flags", flags=flags)
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)

        if dev_type == "openbk":
            session.get_form(url_path, mutating=True)
        else:
            session.get_json(url_path, mutating=True)

        return _success_response(
            {
                "device_type": dev_type,
                "flags_set": flags,
                "ip": ip_address,
            }
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
            )
        if msg.startswith("[INVALID_PARAM]"):
            return _error_response_extended(
                code="INVALID_PARAM",
                message=msg,
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _set_name(
    identifier: str,
    short_name: str,
    full_name: str | None = None,
    timeout_seconds: int = 10,
) -> str:
    """Set the device name on an OpenBK device.

    Args:
        identifier: IP address or device name.
        short_name: Device short name (alphanumeric, underscore, hyphen only).
        full_name: Optional full name for the device.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        short_name = validate_name_pattern(short_name)
        if full_name is not None:
            full_name = validate_name_pattern(full_name)
    except ValidationError as exc:
        return _error_response_extended(
            code="INVALID_PARAM",
            message=str(exc),
            suggestion=(
                "Use a non-empty identifier and names containing only letters, digits, "
                "underscores, and hyphens."
            ),
        )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    params: dict[str, Any] = {"short_name": short_name}
    if full_name:
        params["full_name"] = full_name

    try:
        url_path, dev_type = _build_url(device_type, "set_name", **params)
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        session.get_form(url_path, mutating=True)

        result: dict[str, Any] = {
            "device_type": dev_type,
            "short_name": short_name,
            "ip": ip_address,
        }
        if full_name:
            result["full_name"] = full_name

        return _success_response(result)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
                suggestion=(
                    "Device naming via HTTP is only supported on OpenBK devices. "
                    "For Tasmota, use the WebUI or MQTT tools."
                ),
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _configure_mqtt(
    identifier: str,
    host: str | None = None,
    port: int = 1883,
    client: str | None = None,
    group: str | None = None,
    user: str | None = None,
    password: str | None = None,
    timeout_seconds: int = 10,
) -> str:
    """Configure MQTT settings on an OpenBK device.

    All parameters except identifier are optional -- only provided values
    are applied to the device.

    Args:
        identifier: IP address or device name.
        host: MQTT broker hostname or IP.
        port: MQTT broker port (default 1883).
        client: MQTT client ID.
        group: MQTT group topic.
        user: MQTT username.
        password: MQTT password.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        if port is not None:
            port = validate_mqtt_port(port)
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    params: dict[str, Any] = {}
    applied: list[str] = []

    if host is not None:
        params["host"] = host
        applied.append("host")
    if port is not None:
        params["port"] = port
        applied.append("port")
    if client is not None:
        params["client"] = client
        applied.append("client")
    if group is not None:
        params["group"] = group
        applied.append("group")
    if user is not None:
        params["user"] = user
        applied.append("user")
    if password is not None:
        params["password"] = password
        applied.append("password")

    try:
        url_path, dev_type = _build_url(device_type, "configure_mqtt", **params)
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        session.get_form(url_path, mutating=True)

        result: dict[str, Any] = {
            "device_type": dev_type,
            "ip": ip_address,
            "applied": applied,
        }
        if host is not None:
            result["host"] = host
        if port is not None:
            result["port"] = port

        return _success_response(result)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
                suggestion=(
                    "MQTT configuration via HTTP is only supported on OpenBK devices. "
                    "For Tasmota, use the WebUI or MQTT tools."
                ),
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _set_gpio(
    identifier: str,
    pin: int,
    role: str,
    channel: int = 1,
    timeout_seconds: int = 10,
) -> str:
    """Configure a GPIO pin role on an OpenBK device.

    WARNING: This physically reconfigures device pins. Incorrect configuration
    may cause device malfunction or require a factory reset to recover.

    Args:
        identifier: IP address or device name.
        pin: Pin number (0-63).
        role: GPIO role string (e.g. "Relay", "LED", "Btn").
        channel: Channel number for the pin (0-63, default 1).
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        pin = validate_pin_range(pin)
        validate_required_string(role, "role")
        channel = validate_channel_range(channel)
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    try:
        url_path, dev_type = _build_url(
            device_type, "set_gpio", pin=pin, role=role, channel=channel
        )
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        session.get_form(url_path, mutating=True)

        return _success_response(
            {
                "device_type": dev_type,
                "pin": pin,
                "role": role,
                "channel": channel,
                "ip": ip_address,
            }
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
                suggestion=(
                    "GPIO configuration via HTTP is only supported on OpenBK devices. "
                    "For Tasmota, use the WebUI or Module configuration commands."
                ),
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _execute_command(
    identifier: str,
    command: str,
    force: bool = False,
    timeout_seconds: int = 10,
) -> str:
    """Execute a raw command on an IoT device.

    WARNING: Destructive operation. Raw command pass-through to the device.
    Use only when you know the exact device command syntax.

    Args:
        identifier: IP address or device name.
        command: Raw command to send (e.g. "Power1 ON", "Status 0").
        force: Bypass the blocked-commands allowlist. Default False.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        command = validate_required_string(command, "command")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    # Check command against blocklist (unless force=True)
    if not force:
        first_word = command.strip().split()[0] if command.strip() else ""
        for blocked in _BLOCKED_COMMANDS:
            if first_word.lower() == blocked.lower():
                # Smart check: allow 'backlog' if no destructive sub-commands
                if blocked == "backlog":
                    rest = command.strip()[len(first_word) :].strip().lower()
                    has_blocked = any(
                        bad in rest for bad in ("format", "reset", "restart", "ota", "flash")
                    )
                    if has_blocked:
                        return _error_response_extended(
                            code="COMMAND_BLOCKED",
                            message=(
                                f"Command '{command}' is blocked. "
                                f"'backlog' contains destructive sub-commands."
                            ),
                            suggestion=("Remove destructive sub-commands or pass force=True."),
                        )
                    # Safe backlog — allow it
                    continue
                return _error_response_extended(
                    code="COMMAND_BLOCKED",
                    message=(
                        f"Command '{command}' is blocked. "
                        f"'{first_word}' requires force=True to execute."
                    ),
                    suggestion=("Pass force=True to bypass this safety check."),
                )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    try:
        url_path, dev_type = _build_url(device_type, "execute_command", command=command)
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        raw = session.get_form(url_path, mutating=True)

        # Truncate response to 500 chars
        truncated = raw[:500] if len(raw) > 500 else raw

        return _success_response(
            {
                "device_type": dev_type,
                "command": command,
                "response": truncated,
                "ip": ip_address,
            }
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _start_ha_discovery(
    identifier: str,
    prefix: str = "homeassistant",
    timeout_seconds: int = 10,
) -> str:
    """Trigger Home Assistant auto-discovery on an OpenBK device.

    Args:
        identifier: IP address or device name.
        prefix: MQTT discovery prefix (default "homeassistant").
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    try:
        url_path, dev_type = _build_url(device_type, "start_ha_discovery", prefix=prefix)
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        session.get_form(url_path, mutating=True)

        return _success_response(
            {
                "device_type": dev_type,
                "prefix": prefix,
                "message": "HA discovery triggered",
                "ip": ip_address,
            }
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
                suggestion=(
                    "HA discovery via HTTP is only supported on OpenBK devices. "
                    "For Tasmota, use SetOption19 1 via MQTT or the Tasmota WebUI."
                ),
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _fetch_openbk_api_info(session: _DeviceHttpSession) -> dict[str, Any] | str:
    """Read /api/info identity fields, tolerating a truncated response body.

    A long stored startup command makes the device emit /api/info as invalid
    JSON (the output is cut mid-"startcmd"), while "mac" and "build" appear
    before the cut. The JSON parse is attempted first; only on a JSON parse
    failure is the raw body fetched and parsed with strict anchored
    extractors that require exact quoted key/value pairs. Fields absent from
    the truncated body come back as empty strings so callers fail closed.
    Transport failures return an "IDENTITY_UNAVAILABLE:..." error string.
    """
    api_url, _ = _build_url("openbk", "api_info")
    try:
        data = session.get_json(api_url, allow_redirects=False)
    except DeviceConnectionError as exc:
        message = str(exc)
        if "Invalid JSON" not in message:
            return f"IDENTITY_UNAVAILABLE:{message}"
    else:
        if not isinstance(data, dict):
            return "IDENTITY_UNAVAILABLE:api/info did not return an object"
        return {
            "mac": str(data.get("mac", "")),
            "build": str(data.get("build", "")),
            "chipset": str(data.get("chipset", "")),
            "flags": data.get("flags"),
        }
    try:
        status, body = session.get_text(api_url)
    except DeviceConnectionError as exc:
        return f"IDENTITY_UNAVAILABLE:{exc}"
    if status != 200:
        return f"IDENTITY_UNAVAILABLE:api/info answered HTTP {status}"
    mac_match = _OPENBK_MAC_FIELD_RE.search(body)
    build_match = _OPENBK_BUILD_FIELD_RE.search(body)
    return {
        "mac": mac_match.group(1) if mac_match else "",
        "build": build_match.group(1) if build_match else "",
        "chipset": "",
        "flags": None,
    }


def _verify_pilot_identity(session: _DeviceHttpSession) -> dict[str, Any] | str:
    """Verify pilot-grant identity binds (MAC, firmware) against the live device.

    Identity fields are read tolerantly (see _fetch_openbk_api_info): exact
    quoted mac/build values are accepted even when /api/info JSON is
    truncated by a long startup command. Absent or mismatched fields fail
    closed. Returns an identity dict on success or an error-code string on
    refusal.
    """
    from local_home_devices_mcp.pilot_grant import get_active_grant

    grant = get_active_grant()
    if grant is None:
        return {}
    api_info = _fetch_openbk_api_info(session)
    if isinstance(api_info, str):
        return api_info
    device_mac = api_info["mac"]
    device_build = api_info["build"]
    if grant.mac:
        if not device_mac:
            return (
                "IDENTITY_MISMATCH:device /api/info did not report a MAC; refusing "
                "to mutate without verifiable identity"
            )
        if device_mac.replace(":", "").lower() != grant.mac.replace(":", "").lower():
            return f"IDENTITY_MISMATCH:device MAC {device_mac} does not match grant MAC {grant.mac}"
    if grant.firmware_build:
        if not device_build:
            return (
                "IDENTITY_MISMATCH:device /api/info did not report a build string; "
                "refusing to mutate without verifiable firmware identity"
            )
        if grant.firmware_build not in device_build:
            return (
                f"IDENTITY_MISMATCH:device firmware {device_build!r} does not match "
                f"grant firmware bind {grant.firmware_build!r}"
            )
    return {"mac": device_mac, "build": device_build}


def _set_startup_command(
    identifier: str,
    command: str,
    expected_current_sha256: str,
    timeout_seconds: int = 10,
    allow_empty_clear: bool = False,
) -> str:
    """Set the startup command on an OpenBK device with verified delivery.

    The write requires the SHA-256 of the currently stored command
    (optimistic concurrency, no blind overwrite), is validated against
    firmware-derived limits before any I/O, is sent exactly once (no
    automatic retry, max_retries=0, redirects refused) and is verified
    by a byte-exact read-back through the /startup_command page. The
    device is never restarted. The expected-before check is concurrency
    evidence, not an atomic compare-and-swap: the firmware exposes no CAS,
    so a concurrent external change between pre-read and write is possible.

    Canonical outcomes (MCP-03): success:true is returned only for
    NO_CHANGE_VERIFIED and APPLIED_VERIFIED. Every other terminal state is
    success:false with an explicit outcome: REFUSED_NO_MUTATION,
    APPLIED_UNVERIFIED, MUTATION_OUTCOME_UNKNOWN or READBACK_MISMATCH.

    Args:
        identifier: IP address or device name.
        command: New startup command. ASCII only, no double quotes or control
            characters, max 510 bytes total (the operator-approved effective
            tokenizer boundary), each backlog item max 127 bytes.
            Empty string clears the startup command and requires
            allow_empty_clear=True (explicit authorized clear/rollback).
        expected_current_sha256: SHA-256 of the currently stored startup
            command as reported by iot_get_startup_config.
        timeout_seconds: Request timeout in seconds.
        allow_empty_clear: Must be true when command is empty (restore the
            original empty startup command). The clear keeps the full
            expected-before gate, readback verification and receipt.

    Returns:
        JSON string. On success a mutation receipt with outcome
        NO_CHANGE_VERIFIED/APPLIED_VERIFIED, before/after length and
        SHA-256, firmware limits applied and a UTC timestamp. On refusal or
        unverified terminal state a structured error/receipt with the
        canonical outcome and no success:true.
    """
    from local_home_devices_mcp.policy import current_context
    from tools.iot_discovery import _detect_device_type

    invocation = current_context()
    operation_deadline = invocation.deadline if invocation is not None else None
    cancel_event = invocation.cancel_event if invocation is not None else None
    if invocation is not None:
        invocation.mutation_dispatch_tracked = True

    clearing = command == ""
    if clearing and not allow_empty_clear:
        return _error_response_extended(
            code="INVALID_PARAM",
            outcome="REFUSED_NO_MUTATION",
            message=(
                "An empty command clears the startup command (rollback to the original "
                "empty state); pass allow_empty_clear=true to authorize the clear"
            ),
        )
    try:
        identifier = validate_required_string(identifier, "identifier")
        validate_sha256_hex(expected_current_sha256, "expected_current_sha256")
        if not clearing:
            _validate_startup_command_payload(command)
    except ValidationError as exc:
        return _error_response_extended(
            code="INVALID_PARAM", outcome="REFUSED_NO_MUTATION", message=str(exc)
        )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        response = _build_unresolved_response(identifier)
        return _with_outcome(response, "REFUSED_NO_MUTATION")

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        if cancel_event is not None and cancel_event.is_set():
            reason = "cancelled before write dispatch"
        elif operation_deadline is not None and time.monotonic() >= operation_deadline:
            reason = "operation budget exhausted before write dispatch"
        else:
            reason = f"No IoT device found at {ip_address}"
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            outcome="REFUSED_NO_MUTATION",
            message=reason,
            changed=False,
            write_performed=False,
            unknown_outcome=False,
        )

    if device_type != "openbk":
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            outcome="REFUSED_NO_MUTATION",
            message=(
                "Verified startup-command writes are only supported on OpenBK devices; "
                f"device resolved as {device_type}"
            ),
            suggestion=(
                "Tasmota startup behavior uses Rule1/System#Boot, which has no byte-exact "
                "HTTP read-back; use the Tasmota WebUI or console instead."
            ),
        )

    try:
        url_path, dev_type = _build_url(device_type, "set_startup_command", command=command)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE", outcome="REFUSED_NO_MUTATION", message=msg
            )
        if msg.startswith("[ENCODED_REQUEST_TOO_LONG]"):
            return _error_response_extended(
                code="ENCODED_REQUEST_TOO_LONG",
                outcome="REFUSED_NO_MUTATION",
                message=msg,
                retryable=False,
                suggestion=(
                    "Shorten the command: URL encoding can expand the payload beyond "
                    "the device's 1024-byte receive buffer."
                ),
            )
        return _error_response_extended(
            code="DEVICE_ERROR", outcome="REFUSED_NO_MUTATION", message=msg
        )

    timestamp = datetime.now(UTC).isoformat()
    payload_len = len(command.encode("utf-8"))
    payload_sha = _sha256_hex(command)
    limits = _firmware_limits_receipt()

    # max_retries=0: a write must never be retried automatically.
    session = _DeviceHttpSession(
        f"http://{ip_address}",
        default_timeout=timeout_seconds,
        max_retries=0,
        operation_deadline=operation_deadline,
        cancel_event=cancel_event,
    )

    identity = _verify_pilot_identity(session)
    if isinstance(identity, str):
        code, _, detail = identity.partition(":")
        return _error_response_extended(
            code=code,
            outcome="REFUSED_NO_MUTATION",
            message=f"Pilot grant identity bind refused this mutation: {detail}",
            retryable=False,
            suggestion=(
                "The authorization binds an exact device MAC and firmware build; "
                "re-read the device and request a fresh grant if the device changed."
            ),
        )

    try:
        current = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="PRE_READ_UNAVAILABLE",
            outcome="REFUSED_NO_MUTATION",
            message=f"Cannot read the current startup command: {exc}",
            changed=False,
            write_performed=False,
            unknown_outcome=False,
            retryable=False,
            suggestion=(
                "Refusing to write without a verified pre-read (no blind overwrite). "
                "Retry once the device is reachable."
            ),
        )
    if current is None:
        return _error_response_extended(
            code="PRE_READ_UNPARSEABLE",
            outcome="REFUSED_NO_MUTATION",
            message="Could not parse the startup command field on the /startup_command page",
            changed=False,
            write_performed=False,
            unknown_outcome=False,
            suggestion="Refusing to write without a verified pre-read (no blind overwrite).",
        )

    before = {
        "length_bytes": len(current.encode("utf-8")),
        "sha256": _sha256_hex(current),
    }

    if before["sha256"] != expected_current_sha256:
        return _error_response_extended(
            code="EXPECTED_HASH_MISMATCH",
            outcome="REFUSED_NO_MUTATION",
            message=(
                f"Current startup command SHA-256 {before['sha256']} does not match the "
                f"expected {expected_current_sha256}; refusing to overwrite"
            ),
            retryable=False,
            changed=False,
            write_performed=False,
            unknown_outcome=False,
            suggestion="Re-read with iot_get_startup_config and retry with the fresh hash.",
            current_length_bytes=before["length_bytes"],
        )

    def _receipt(
        *,
        outcome: str,
        changed: bool,
        write_performed: bool,
        verified: bool,
        verification_status: str,
        verification_note: str,
        after: dict[str, Any] | None,
        acknowledged: bool = False,
        success: bool = True,
    ) -> str:
        payload = {
            "outcome": outcome,
            "device_type": dev_type,
            "ip": ip_address,
            "identity": identity or None,
            "restored_empty": clearing,
            "changed": changed,
            "write_performed": write_performed,
            "acknowledged": acknowledged,
            "verified": verified,
            "verification_status": verification_status,
            "verification_note": verification_note,
            "payload": {"length_bytes": payload_len, "sha256": payload_sha},
            "before": before,
            "after": after,
            "firmware_limits_applied": limits,
            "timestamp": timestamp,
        }
        if success:
            return _success_response(payload)
        # Receipt-shaped failure: same intentional exception as the startup
        # write above — structured receipt fields inside the sanitized error
        # object instead of the _meta envelope.
        return json.dumps(
            {
                "success": False,
                "error": sanitize_response_data(
                    {
                        "code": outcome,
                        "message": verification_note,
                        "retryable": False,
                        "unknown_outcome": outcome == "MUTATION_OUTCOME_UNKNOWN",
                        **payload,
                    }
                ),
            },
            default=str,
        )

    if current == command:
        return _receipt(
            outcome="NO_CHANGE_VERIFIED",
            changed=False,
            write_performed=False,
            verified=True,
            verification_status="verified",
            verification_note=(
                "Stored startup command already matches the payload; write skipped."
            ),
            after=before,
        )

    try:
        acknowledgement = session.get_form(url_path, allow_redirects=False, mutating=True)
    except DeviceConnectionError as exc:
        if not exc.request_dispatched:
            return _receipt(
                outcome="REFUSED_NO_MUTATION",
                changed=False,
                write_performed=False,
                verified=False,
                verification_status="not_applicable",
                verification_note=(
                    f"Write was refused before dispatch: {exc}. No mutation request was sent."
                ),
                after=None,
                success=False,
            )
        receipt = _receipt(
            outcome="MUTATION_OUTCOME_UNKNOWN",
            changed=True,
            write_performed=True,
            verified=False,
            verification_status="unknown",
            verification_note=(
                f"Write request failed before an acknowledgement: {exc}. The device "
                "may or may not have applied the change."
            ),
            after=None,
            success=False,
        )
        return receipt

    acknowledged = acknowledgement == "OK"

    try:
        readback = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        outcome = "APPLIED_UNVERIFIED" if acknowledged else "MUTATION_OUTCOME_UNKNOWN"
        return _receipt(
            outcome=outcome,
            changed=True,
            write_performed=True,
            verified=False,
            verification_status="unverified" if acknowledged else "unknown",
            verification_note=(
                f"Read-back failed after the validated acknowledgement: {exc}"
                if acknowledged
                else f"Write acknowledgement was invalid and read-back failed: {exc}"
            ),
            after=None,
            acknowledged=acknowledged,
            success=False,
        )

    if readback is None:
        outcome = "APPLIED_UNVERIFIED" if acknowledged else "MUTATION_OUTCOME_UNKNOWN"
        return _receipt(
            outcome=outcome,
            changed=True,
            write_performed=True,
            verified=False,
            verification_status="unverified" if acknowledged else "unknown",
            verification_note=(
                "Read-back page could not be parsed; byte verification impossible."
                if acknowledged
                else "Invalid acknowledgement and unreadable read-back leave the write "
                "outcome unknown."
            ),
            after=None,
            acknowledged=acknowledged,
            success=False,
        )

    after = {
        "length_bytes": len(readback.encode("utf-8")),
        "sha256": _sha256_hex(readback),
    }
    byte_identical = (
        readback == command
        and after["length_bytes"] == payload_len
        and after["sha256"] == payload_sha
    )
    if byte_identical:
        return _receipt(
            outcome="APPLIED_VERIFIED",
            changed=True,
            write_performed=True,
            verified=True,
            verification_status="verified",
            verification_note="Read-back is byte-identical to the payload.",
            after=after,
            acknowledged=acknowledged,
        )
    return _receipt(
        outcome="READBACK_MISMATCH",
        changed=True,
        write_performed=True,
        verified=False,
        verification_status="unverified",
        verification_note=(
            f"Read-back mismatch: expected {payload_len} bytes / {payload_sha}, "
            f"observed {after['length_bytes']} bytes / {after['sha256']}"
        ),
        after=after,
        acknowledged=acknowledged,
        success=False,
    )


def _get_startup_config(identifier: str, timeout_seconds: int = 10) -> str:
    """Read OpenBK startup configuration with a byte-exact startup command.

    Reads are active by default. Firmware identification comes from
    /api/info (build string, chipset, generic flags bitfield) and Status 0
    (version, build date). The startup command is read from the
    /startup_command device page, whose value is rendered with poststr and
    therefore byte-exact; the /api/info startcmd field is truncated at 255
    characters by hprintf255 and is deliberately not used. Also reports
    LittleFS autoexec.bat presence (via /api/lfs/autoexec.bat), ping watchdog
    settings (from /cfg_ping), and the firmware-derived write limits.

    Args:
        identifier: IP address or device name.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with firmware info, startup command (value, byte length,
        SHA-256), autoexec.bat presence, ping watchdog settings, and limits.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    if device_type != "openbk":
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            message="iot_get_startup_config is only supported on OpenBK devices",
            suggestion="Tasmota startup behavior has no byte-exact HTTP read-back.",
        )

    try:
        status_url, dev_type = _build_url(device_type, "get_full_info")
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            message=str(exc),
            suggestion="iot_get_startup_config is only supported on OpenBK devices.",
        )

    session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)

    # /api/info is fetched tolerantly: after a long startup command its body
    # is truncated mid-"startcmd" and mac/build are recovered via the strict
    # raw fallback. Status 0 and the startup page are separate, valid reads.
    try:
        api_info = _fetch_openbk_api_info(session)
        status0 = session.get_json(status_url)
        stored_command = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(code="UNSUPPORTED_TYPE", message=msg)
        return _error_response_extended(code="DEVICE_ERROR", message=msg)

    if isinstance(api_info, str):
        return _error_response_extended(
            code="DEVICE_ERROR",
            message=str(api_info).split(":", 1)[1]
            if api_info.startswith("IDENTITY_UNAVAILABLE:")
            else api_info,
        )

    if stored_command is None:
        return _error_response_extended(
            code="READBACK_UNPARSEABLE",
            message="Could not parse the startup command field from the /startup_command page",
            suggestion=(
                "The stored value may contain a double quote, which this firmware cannot "
                "render back byte-exactly; inspect the device web app directly."
            ),
        )

    autoexec_status, _autoexec_body = session.get_text(_build_url("openbk", "autoexec_bat")[0])
    ping_status, ping_html = session.get_text(_build_url("openbk", "ping_watchdog_page")[0])

    ping_watchdog: dict[str, Any] = {
        "enabled": False,
        "host": "",
        "action_after_seconds_no_reply": None,
        "interval_seconds": None,
        "source_page_http_status": ping_status,
    }
    ping_host_match = _PING_HOST_RE.search(ping_html)
    ping_disconnect_match = _PING_DISCONNECT_RE.search(ping_html)
    if ping_host_match is not None:
        ping_watchdog["host"] = ping_host_match.group(1)
        ping_watchdog["enabled"] = bool(ping_host_match.group(1))
    if ping_disconnect_match is not None:
        ping_watchdog["action_after_seconds_no_reply"] = int(ping_disconnect_match.group(1))
    ping_watchdog["interval_seconds_note"] = (
        "ping interval is not exposed over HTTP at OpenBeken 1.17.482 "
        "(http_fns.c:1167-1171); only host and disconnectTime are reachable via /cfg_ping"
    )

    status_fwr = status0.get("StatusFWR", {}) if isinstance(status0, dict) else {}
    firmware = {
        "version": status_fwr.get("Version", api_info.get("build", "Unknown")),
        "build_date": status_fwr.get("BuildDateTime", ""),
        "chipset": api_info.get("chipset", ""),
        "generic_flags": _parse_int_or_none(api_info.get("flags")),
        "build_string": api_info.get("build", ""),
    }

    return _success_response(
        {
            "device_type": dev_type,
            "ip": ip_address,
            "firmware": firmware,
            "startup_command": {
                "value": stored_command,
                "length_bytes": len(stored_command.encode("utf-8")),
                "sha256": _sha256_hex(stored_command),
                "readback_source": "/startup_command page (byte-exact; rendered via poststr)",
                "api_info_startcmd_is_truncated": True,
            },
            "autoexec_bat": {
                "present": autoexec_status == 200,
                "http_status": autoexec_status,
            },
            "ping_watchdog": ping_watchdog,
            "write_limits": _firmware_limits_receipt(),
        }
    )


def _flashvars_limits_receipt() -> dict[str, Any]:
    return {
        "channel_range": {
            "first": OPENBK_FLASHVARS_CHANNEL_FIRST,
            "last_user": OPENBK_FLASHVARS_CHANNEL_LAST_USER,
            "source": (
                "src/new_pins.h:963-965 SPECIAL_CHANNEL_FLASHVARS_FIRST=200, "
                "LAST=264; slots 8..11 (CH208..CH211) are LED-state reserved "
                "(src/hal/bk7231/hal_flashVars_bk7231.c:544-547)"
            ),
        },
        "capacity": {
            "max_retain_channels": OPENBK_FLASHVARS_MAX_RETAIN_CHANNELS,
            "source": "src/hal/hal_flashVars.h:8 (MAX_RETAIN_CHANNELS 12)",
        },
        "persistence": {
            "behavior": "write persists immediately to flash and re-reads the sector",
            "source": "src/hal/bk7231/hal_flashVars_bk7231.c:519-537",
        },
        "readback": {
            "behavior": "CHANNEL_Get returns the persisted FlashVars value; "
            "the SetChannel JSON reply prints the post-write value",
            "source": ("src/new_pins.c:1197-1215; src/httpserver/json_interface.c:985-991"),
        },
    }


def _get_flashvars_channel(identifier: str, channel: int, timeout_seconds: int = 10) -> str:
    """Read one OpenBK FlashVars retained channel (CH200..CH207, slot 0..7).

    The returned value is the firmware's currently reported value; it is
    NOT by itself durable proof — durable persistence is proven only by a
    read after a verified restart.

    Args:
        identifier: IP address or device name.
        channel: Retained channel index 200..207 (FlashVars slot channel-200).
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with the reported value, slot mapping, durability note
        and firmware evidence.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        channel = _validate_flashvars_channel(channel)
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND", message=f"No IoT device found at {ip_address}"
        )

    try:
        url_path, dev_type = _build_url(device_type, "get_flashvars_channel", channel=channel)
    except DeviceConnectionError as exc:
        return _error_response_extended(code="UNSUPPORTED_TYPE", message=str(exc))

    session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
    try:
        value = session.get_json(url_path)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(code="UNSUPPORTED_TYPE", message=msg)
        return _error_response_extended(code="DEVICE_ERROR", message=msg)
    if not isinstance(value, int) or isinstance(value, bool):
        return _error_response_extended(
            code="READBACK_UNPARSEABLE",
            message=f"Device returned a non-integer channel value: {value!r}",
        )

    return _success_response(
        {
            "device_type": dev_type,
            "ip": ip_address,
            "channel": channel,
            "flashvars_slot": channel - OPENBK_FLASHVARS_CHANNEL_FIRST,
            "value": value,
            "readback_source": "GET /cm?cmnd=GetChannel <ch> (json_interface.c:985-991)",
            "durability": (
                "reported-value-only: this is the value the firmware currently "
                "reports; durable persistence is proven only by a read after a "
                "verified restart"
            ),
            "flashvars_limits": _flashvars_limits_receipt(),
        }
    )


def _set_flashvars_channel(
    identifier: str,
    channel: int,
    value: int,
    expected_current_value: int,
    timeout_seconds: int = 10,
) -> str:
    """Write one OpenBK FlashVars retained channel with verified delivery.

    Persistence-testing primitive for CH200..CH207 (CH207 = FlashVars slot
    7): the firmware persists the value to flash immediately and the
    SetChannel JSON reply prints the post-write persisted value, so the
    single request carries its own readback. A pre-read against
    expected_current_value provides optimistic concurrency (not an atomic
    compare-and-swap: the firmware exposes no CAS). One request, no
    automatic retry, redirects refused, no restart; rollback is a second
    verified write restoring the previous value.

    Args:
        identifier: IP address or device name.
        channel: Must be exactly 207 (the pilot channel bind).
        value: New integer value (0 or 1, the pilot CH207 marker range).
        expected_current_value: Value currently reported by
            iot_get_flashvars_channel.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON mutation receipt with canonical outcome, or a structured
        refusal (REFUSED_NO_MUTATION) with no device I/O performed.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        channel = _validate_flashvars_channel(channel)
        value = _validate_flashvars_value(value)
        expected_current_value = _validate_flashvars_value(
            expected_current_value, "expected_current_value"
        )
    except ValidationError as exc:
        return _error_response_extended(
            code="INVALID_PARAM", outcome="REFUSED_NO_MUTATION", message=str(exc)
        )
    if channel != OPENBK_PILOT_FLASHVARS_CHANNEL:
        return _error_response_extended(
            code="CHANNEL_NOT_PILOT_BOUND",
            outcome="REFUSED_NO_MUTATION",
            message=(
                f"the pilot FlashVars write is bound to exactly CH"
                f"{OPENBK_PILOT_FLASHVARS_CHANNEL} (FlashVars slot "
                f"{OPENBK_PILOT_FLASHVARS_CHANNEL - OPENBK_FLASHVARS_CHANNEL_FIRST}); "
                f"CH{channel} is outside the pilot bind even with a matching "
                "expected-before value"
            ),
            retryable=False,
            suggestion=(
                "Reads via iot_get_flashvars_channel cover CH200..CH207; writes are "
                "restricted to the pilot channel."
            ),
        )
    if not OPENBK_PILOT_FLASHVARS_VALUE_MIN <= value <= OPENBK_PILOT_FLASHVARS_VALUE_MAX:
        return _error_response_extended(
            code="INVALID_PARAM",
            outcome="REFUSED_NO_MUTATION",
            message=(
                f"pilot CH{OPENBK_PILOT_FLASHVARS_CHANNEL} values are restricted to "
                f"{OPENBK_PILOT_FLASHVARS_VALUE_MIN}..{OPENBK_PILOT_FLASHVARS_VALUE_MAX} "
                f"(binary persistence markers); got {value}"
            ),
            retryable=False,
        )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        response = _build_unresolved_response(identifier)
        return _with_outcome(response, "REFUSED_NO_MUTATION")

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            outcome="REFUSED_NO_MUTATION",
            message=f"No IoT device found at {ip_address}",
        )
    if device_type != "openbk":
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            outcome="REFUSED_NO_MUTATION",
            message=f"FlashVars channel writes are only supported on OpenBK devices; "
            f"device resolved as {device_type}",
        )

    try:
        read_url, _ = _build_url(device_type, "get_flashvars_channel", channel=channel)
        write_url, dev_type = _build_url(
            device_type, "set_flashvars_channel", channel=channel, value=value
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        code = (
            "ENCODED_REQUEST_TOO_LONG"
            if msg.startswith("[ENCODED_REQUEST_TOO_LONG]")
            else "UNSUPPORTED_TYPE"
        )
        return _error_response_extended(code=code, outcome="REFUSED_NO_MUTATION", message=msg)

    timestamp = datetime.now(UTC).isoformat()

    # Governed-session context (review threads PRRT_kwDOSSqfeM6-GH_7 and
    # PRRT_kwDOSSqfeM6_m1uM): the invocation deadline and cancellation event
    # must reach the device session so a mutation can never dispatch after
    # the caller's deadline or past a cancellation signal.
    from local_home_devices_mcp.policy import current_context

    invocation = current_context()
    operation_deadline = invocation.deadline if invocation is not None else None
    cancel_event = invocation.cancel_event if invocation is not None else None

    # max_retries=0: a write must never be retried automatically.
    session = _DeviceHttpSession(
        f"http://{ip_address}",
        default_timeout=timeout_seconds,
        max_retries=0,
        operation_deadline=operation_deadline,
        cancel_event=cancel_event,
    )

    identity = _verify_pilot_identity(session)
    if isinstance(identity, str):
        code, _, detail = identity.partition(":")
        return _error_response_extended(
            code=code,
            outcome="REFUSED_NO_MUTATION",
            message=f"Pilot grant identity bind refused this mutation: {detail}",
            retryable=False,
        )

    try:
        current = session.get_json(read_url)
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="PRE_READ_UNAVAILABLE",
            outcome="REFUSED_NO_MUTATION",
            message=f"Cannot read the current channel value: {exc}",
            retryable=False,
        )
    if not isinstance(current, int) or isinstance(current, bool):
        return _error_response_extended(
            code="PRE_READ_UNPARSEABLE",
            outcome="REFUSED_NO_MUTATION",
            message=f"Device returned a non-integer channel value: {current!r}",
        )
    if current != expected_current_value:
        return _error_response_extended(
            code="EXPECTED_VALUE_MISMATCH",
            outcome="REFUSED_NO_MUTATION",
            message=(
                f"Current channel {channel} value {current} does not match the "
                f"expected {expected_current_value}; refusing to overwrite"
            ),
            retryable=False,
            suggestion="Re-read with iot_get_flashvars_channel and retry with the fresh value.",
        )

    def _receipt(
        *,
        outcome: str,
        write_performed: bool,
        verified: bool,
        note: str,
        after: int | None,
        success: bool = True,
    ) -> str:
        payload = {
            "outcome": outcome,
            "device_type": dev_type,
            "ip": ip_address,
            "identity": identity or None,
            "channel": channel,
            "flashvars_slot": channel - OPENBK_FLASHVARS_CHANNEL_FIRST,
            "changed": after != expected_current_value if after is not None else None,
            "write_performed": write_performed,
            "verified": verified,
            "before": expected_current_value,
            "payload_value": value,
            "after": after,
            "flashvars_limits_applied": _flashvars_limits_receipt(),
            "timestamp": timestamp,
            "verification_note": note,
        }
        if success:
            return _success_response(payload)
        # Receipt-shaped failure: same intentional exception as the startup
        # write above — structured receipt fields inside the sanitized error
        # object instead of the _meta envelope.
        return json.dumps(
            {
                "success": False,
                "error": sanitize_response_data({"code": outcome, **payload}),
            },
            default=str,
        )

    if current == value:
        return _receipt(
            outcome="NO_CHANGE_VERIFIED",
            write_performed=False,
            verified=True,
            note="Stored channel value already matches the payload; write skipped.",
            after=current,
        )

    # Enforce the invocation boundary immediately before mutation dispatch:
    # a cancelled or expired call must never send SetChannel (GH_7/m1uM).
    if cancel_event is not None and cancel_event.is_set():
        return _receipt(
            outcome="REFUSED_NO_MUTATION",
            write_performed=False,
            verified=False,
            note="Invocation was cancelled before write dispatch; no mutation request sent.",
            after=None,
            success=False,
        )
    if operation_deadline is not None and time.monotonic() >= operation_deadline:
        return _receipt(
            outcome="REFUSED_NO_MUTATION",
            write_performed=False,
            verified=False,
            note="Operation budget exhausted before write dispatch; no mutation request sent.",
            after=None,
            success=False,
        )

    try:
        # The SetChannel JSON reply prints CHANNEL_Get after execution
        # (json_interface.c:985-991), so the write response IS the readback.
        after = session.get_json(write_url, allow_redirects=False, mutating=True)
    except DeviceConnectionError as exc:
        if not exc.request_dispatched:
            return _receipt(
                outcome="REFUSED_NO_MUTATION",
                write_performed=False,
                verified=False,
                note=(f"Write was refused before dispatch: {exc}. No mutation request was sent."),
                after=None,
                success=False,
            )
        return _receipt(
            outcome="MUTATION_OUTCOME_UNKNOWN",
            write_performed=True,
            verified=False,
            note=(
                f"Write request failed before an acknowledgement: {exc}. The device "
                "may or may not have persisted the value."
            ),
            after=None,
            success=False,
        )
    if not isinstance(after, int) or isinstance(after, bool):
        return _receipt(
            outcome="APPLIED_UNVERIFIED",
            write_performed=True,
            verified=False,
            note=f"Write reply was not an integer channel value: {after!r}",
            after=None,
            success=False,
        )
    if after == value:
        return _receipt(
            outcome="APPLIED_VERIFIED",
            write_performed=True,
            verified=True,
            note="Write reply reports the persisted value equal to the payload.",
            after=after,
        )
    return _receipt(
        outcome="READBACK_MISMATCH",
        write_performed=True,
        verified=False,
        note=f"Write reply reports {after}, expected {value}",
        after=after,
        success=False,
    )


def _pilot_restart(
    identifier: str,
    expected_current_sha256: str,
    timeout_seconds: int = 10,
) -> str:
    """Bounded authorized OpenBK restart for persistence verification.

    Schedules the firmware's delayed module reset (`restart 3`,
    RESET_ScheduleModuleReset with the default 3-second delay,
    src/cmnds/cmd_main.c:211-226). The HTTP reply only proves the command
    was accepted; the reboot completes asynchronously, so the receipt
    outcome is ACK_SCHEDULED with verified:false and success:false — an
    ambiguous command can never authorize a restart because the restart
    itself requires a fresh expected-before hash of the currently stored
    startup command (refusing when a previous write is unverified or the
    state drifted). Handlers and repeating events registered in RAM are
    cleared by the reboot (malloc-backed lists, cmd_eventHandlers.c:284).

    Args:
        identifier: IP address or device name.
        expected_current_sha256: SHA-256 of the currently stored startup
            command as reported by iot_get_startup_config; the restart is
            refused on mismatch so a stale or ambiguous write state cannot
            trigger a reboot.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON receipt with outcome ACK_SCHEDULED (success:false), or a
        structured refusal (REFUSED_NO_MUTATION).
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        validate_sha256_hex(expected_current_sha256, "expected_current_sha256")
    except ValidationError as exc:
        return _error_response_extended(
            code="INVALID_PARAM", outcome="REFUSED_NO_MUTATION", message=str(exc)
        )

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        response = _build_unresolved_response(identifier)
        return _with_outcome(response, "REFUSED_NO_MUTATION")

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            outcome="REFUSED_NO_MUTATION",
            message=f"No IoT device found at {ip_address}",
        )
    if device_type != "openbk":
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            outcome="REFUSED_NO_MUTATION",
            message=f"Pilot restart is only supported on OpenBK devices; "
            f"device resolved as {device_type}",
        )

    try:
        restart_url, dev_type = _build_url(device_type, "pilot_restart")
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="UNSUPPORTED_TYPE", outcome="REFUSED_NO_MUTATION", message=str(exc)
        )

    timestamp = datetime.now(UTC).isoformat()

    # Governed-session context (review threads PRRT_kwDOSSqfeM6-GH_7 and
    # PRRT_kwDOSSqfeM6_m1uM): the invocation deadline and cancellation event
    # must reach the device session so a restart can never dispatch after
    # the caller's deadline or past a cancellation signal.
    from local_home_devices_mcp.policy import current_context

    invocation = current_context()
    operation_deadline = invocation.deadline if invocation is not None else None
    cancel_event = invocation.cancel_event if invocation is not None else None

    session = _DeviceHttpSession(
        f"http://{ip_address}",
        default_timeout=timeout_seconds,
        max_retries=0,
        operation_deadline=operation_deadline,
        cancel_event=cancel_event,
    )

    identity = _verify_pilot_identity(session)
    if isinstance(identity, str):
        code, _, detail = identity.partition(":")
        return _error_response_extended(
            code=code,
            outcome="REFUSED_NO_MUTATION",
            message=f"Pilot grant identity bind refused this restart: {detail}",
            retryable=False,
        )

    try:
        current = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="PRE_READ_UNAVAILABLE",
            outcome="REFUSED_NO_MUTATION",
            message=f"Cannot read the current startup command: {exc}",
            retryable=False,
            suggestion=(
                "A restart is refused while the stored startup-command state cannot be "
                "verified (an ambiguous write must never authorize a reboot)."
            ),
        )
    if current is None:
        return _error_response_extended(
            code="PRE_READ_UNPARSEABLE",
            outcome="REFUSED_NO_MUTATION",
            message="Could not parse the startup command field on the /startup_command page",
            suggestion="A restart is refused while the stored state cannot be verified.",
        )
    if _sha256_hex(current) != expected_current_sha256:
        return _error_response_extended(
            code="EXPECTED_HASH_MISMATCH",
            outcome="REFUSED_NO_MUTATION",
            message=(
                "Current startup command SHA-256 does not match the expected hash; "
                "refusing to restart on drifted or ambiguous state"
            ),
            retryable=False,
            suggestion="Re-read with iot_get_startup_config and pass the fresh hash.",
        )

    try:
        # Enforce the invocation boundary immediately before mutation
        # dispatch: a cancelled or expired call must never reboot the
        # device (GH_7/m1uM). A reboot may not be retried automatically.
        if cancel_event is not None and cancel_event.is_set():
            return _error_response_extended(
                code="RESTART_NOT_DISPATCHED",
                outcome="REFUSED_NO_MUTATION",
                message=(
                    "Invocation was cancelled before restart dispatch; no restart request sent."
                ),
                retryable=False,
                write_performed=False,
                unknown_outcome=False,
            )
        if operation_deadline is not None and time.monotonic() >= operation_deadline:
            return _error_response_extended(
                code="RESTART_NOT_DISPATCHED",
                outcome="REFUSED_NO_MUTATION",
                message=(
                    "Operation budget exhausted before restart dispatch; no restart request sent."
                ),
                retryable=False,
                write_performed=False,
                unknown_outcome=False,
            )
        ack = session.get_json(restart_url, allow_redirects=False, mutating=True)
    except DeviceConnectionError as exc:
        # Distinguish a pre-dispatch connection failure from a lost
        # acknowledgement (review thread PRRT_kwDOSSqfeM6-GIAD): when the
        # request never left, there is no reboot to wait for.
        if not exc.request_dispatched:
            return _error_response_extended(
                code="RESTART_NOT_DISPATCHED",
                outcome="REFUSED_NO_MUTATION",
                message=(
                    f"Restart was refused before dispatch: {exc}. No restart request was sent."
                ),
                retryable=False,
                write_performed=False,
                unknown_outcome=False,
                suggestion=(
                    "Verify connectivity and re-read state with iot_get_startup_config "
                    "before retrying with a fresh expected hash."
                ),
            )
        # Receipt-shaped failure with the shared sanitizer applied (see the
        # startup-write receipt note for the envelope exception rationale).
        return json.dumps(
            {
                "success": False,
                "error": sanitize_response_data(
                    {
                        "code": "RESTART_ACK_UNKNOWN",
                        "outcome": "MUTATION_OUTCOME_UNKNOWN",
                        "device_type": dev_type,
                        "ip": ip_address,
                        "identity": identity or None,
                        "write_performed": True,
                        "verified": False,
                        "verification_note": (
                            f"Restart request failed before an acknowledgement: {exc}. "
                            "The device may or may not reboot."
                        ),
                        "timestamp": timestamp,
                    }
                ),
            },
            default=str,
        )

    return json.dumps(
        {
            "success": False,
            "error": {
                "code": "ACK_SCHEDULED",
                "outcome": "ACK_SCHEDULED",
                "device_type": dev_type,
                "ip": ip_address,
                "identity": identity or None,
                "write_performed": True,
                "verified": False,
                "verification_status": "ack-scheduled",
                "verification_note": (
                    "The firmware accepted the delayed module reset (default 3 seconds); "
                    "reboot completion is asynchronous and was not observed. Re-run "
                    "iot_get_startup_config / iot_get_flashvars_channel after the device "
                    "returns to verify persistence."
                ),
                "expected_startup_sha256_verified": True,
                "timestamp": timestamp,
                "ack": ack,
            },
        },
        default=str,
    )


def _set_friendly_name(identifier: str, friendly_name: str, timeout_seconds: int = 10) -> str:
    """Set device friendly name (FriendlyName1) -- Tasmota-specific.

    Args:
        identifier: IP address or device name.
        friendly_name: New friendly name for the device.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with result.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        friendly_name = validate_required_string(friendly_name, "friendly_name")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address}",
        )

    try:
        url_path, dev_type = _build_url(
            device_type, "set_friendly_name", friendly_name=friendly_name
        )
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        session.get_form(url_path, mutating=True)
        return _success_response(
            {
                "device_type": dev_type,
                "friendly_name": friendly_name,
                "ip": ip_address,
            }
        )
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(code="UNSUPPORTED_TYPE", message=msg)
        return _error_response_extended(code="DEVICE_ERROR", message=msg)


def _get_full_info(identifier: str, timeout_seconds: int = 10) -> str:
    """Get comprehensive device information including MAC, version, flags, MQTT, WiFi.

    Enhanced device info that fetches Status 0 JSON from both OpenBK and
    Tasmota devices. Returns all available metadata in a structured format.

    Args:
        identifier: IP address or device name.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with comprehensive device information.
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    ip_address = _resolve_or_fail(identifier)
    if not ip_address:
        return _build_unresolved_response(identifier)

    device_type = _detect_device_type(ip_address, timeout_seconds)
    if not device_type:
        return _error_response_extended(
            code="DEVICE_NOT_FOUND",
            message=f"No IoT device found at {ip_address} (resolved from '{identifier}')",
        )

    try:
        url_path, dev_type = _build_url(device_type, "get_full_info")
        session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)
        data = session.get_json(url_path)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(
                code="UNSUPPORTED_TYPE",
                message=msg,
            )
        return _error_response_extended(code="DEVICE_ERROR", message=msg)

    # Parse the Status 0 JSON response
    # Each Status* block is a top-level key in the JSON
    status_main = data.get("Status", {})  # DeviceName, FriendlyName, Topic
    status_fwr = data.get("StatusFWR", {})  # Version, BuildDateTime, Hardware
    status_net = data.get("StatusNET", {})  # Mac, IPAddress, Hostname
    status_mqt = data.get("StatusMQT", {})  # MqttHost, MqttPort, MqttClient
    status_sts = data.get("StatusSTS", {})  # Uptime, UptimeSec, Wifi, POWER
    status_prm = data.get("StatusPRM", {})  # Uptime, GroupTopic, RestartReason
    status_log = data.get("StatusLOG", {})  # SetOption array (flags)

    device_name = data.get("DeviceName", status_main.get("DeviceName", ""))

    # Firmware version -- StatusFWR has Version
    version = (
        status_fwr.get("Version")
        or status_fwr.get("Program_version")
        or status_fwr.get("PRG")
        or "Unknown"
    )

    # MAC address -- StatusNET has Mac
    mac = status_net.get("Mac") or status_net.get("MAC", "")

    # MQTT info -- StatusMQT has MqttHost
    mqtt_host = ""
    if isinstance(status_mqt, dict):
        mqtt_host = status_mqt.get("MqttHost", "")

    # WiFi info -- StatusSTS has Wifi block
    wifi_raw = status_sts.get("Wifi", status_sts.get("WiFi", {}))
    if isinstance(wifi_raw, dict):
        wifi_ssid = wifi_raw.get("SSId", "")
        wifi_rssi = wifi_raw.get("RSSI", "")
        wifi_signal = wifi_raw.get("Signal", "")
    else:
        wifi_ssid = ""
        wifi_rssi = ""
        wifi_signal = ""

    # Uptime -- StatusSTS or StatusPRM
    uptime = status_sts.get("Uptime", status_prm.get("Uptime", ""))
    uptime_sec = status_sts.get("UptimeSec", status_prm.get("UptimeSec", 0))

    # Flags -- OpenBK: StatusLOG.SetOption[0] hex as generic_flags
    # Tasmota: StatusLOG.SetOption array
    flags_data: dict[str, Any] = {}
    if dev_type == "openbk":
        set_option = status_log.get("SetOption", [])
        if isinstance(set_option, list) and len(set_option) >= 2:
            try:
                raw_0 = int(set_option[0], 16) if isinstance(set_option[0], str) else set_option[0]
            except (ValueError, TypeError):  # fmt: skip
                raw_0 = 0
            try:
                raw_1_hex = set_option[1] if isinstance(set_option[1], str) else str(set_option[1])
                # SetOption[1] may contain >32 bits on some OBK versions — mask to uint32
                raw_1 = int(raw_1_hex[-8:] if len(raw_1_hex) > 8 else raw_1_hex, 16)
            except (ValueError, TypeError):  # fmt: skip
                raw_1 = 0
            flags_data["generic_flags"] = raw_0
            flags_data["generic_flags_2"] = raw_1
        elif isinstance(set_option, list) and len(set_option) >= 1:
            try:
                raw_0 = int(set_option[0], 16) if isinstance(set_option[0], str) else set_option[0]
            except (ValueError, TypeError):  # fmt: skip
                raw_0 = 0
            flags_data["generic_flags"] = raw_0
    elif dev_type == "tasmota":
        set_options: dict[str, Any] = {}
        for key, val in data.items():
            if key.startswith("SetOption"):
                set_options[key] = val
        flags_data["set_options"] = set_options

    result: dict[str, Any] = {
        "device_type": dev_type,
        "ip": ip_address,
        "version": version,
        "device_name": device_name,
        "mac": mac,
        "mqtt_host": mqtt_host,
        "wifi_ssid": wifi_ssid,
        "wifi_rssi": wifi_rssi,
        "wifi_signal": wifi_signal,
        "uptime": uptime,
        "uptime_sec": uptime_sec,
        "flags": flags_data,
        "source": "Status 0",
    }

    return _success_response(result)


# --------------------------------------------------------------------------- #
# MCP tool registration
# --------------------------------------------------------------------------- #


def register_iot_config_tools(mcp: Any) -> None:
    """Register IoT device configuration tools with the MCP server."""

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_flags(identifier: str, flags: int, timeout_seconds: int = 10) -> str:
        """Set device configuration flags (bitfield) on an IoT device.

        OpenBK supports up to 64-bit flags via /cfg_generic endpoint.
        Tasmota supports SetOption commands for options 0-31.
        For flags beyond 31, only OpenBK devices are supported.

        Args:
            identifier: IP address or device name.
            flags: Bitfield of flags to set (0 to 2^64-1). Each bit corresponds
                to a flag number (bit 0 = flag 0, bit 6 = flag 6, etc.).
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_set_flags")
            return _set_flags(identifier, flags, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_name(
        identifier: str,
        short_name: str,
        full_name: str | None = None,
        timeout_seconds: int = 10,
    ) -> str:
        """Set the device name on an OpenBK device.

        Only OpenBK devices support name changes via HTTP. Tasmota devices
        must be renamed through the WebUI or MQTT tools.

        Args:
            identifier: IP address or device name.
            short_name: Device short name (alphanumeric, underscore, hyphen only).
            full_name: Optional full name for the device.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_set_name")
            return _set_name(identifier, short_name, full_name, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_configure_mqtt(
        identifier: str,
        host: str | None = None,
        port: int = 1883,
        client: str | None = None,
        group: str | None = None,
        user: str | None = None,
        password: str | None = None,
        timeout_seconds: int = 10,
    ) -> str:
        """Configure MQTT settings on an OpenBK device.

        All parameters except identifier are optional. Only provided values
        are applied to the device. Unspecified settings remain unchanged.

        Only OpenBK devices support MQTT configuration via HTTP. Tasmota
        devices must be configured through the WebUI or MQTT tools.

        Args:
            identifier: IP address or device name.
            host: MQTT broker hostname or IP address.
            port: MQTT broker port (default 1883).
            client: MQTT client ID for this device.
            group: MQTT group topic.
            user: MQTT username for broker authentication.
            password: MQTT password for broker authentication.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result and list of applied settings.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_configure_mqtt")
            return _configure_mqtt(
                identifier, host, port, client, group, user, password, timeout_seconds
            )
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_gpio(
        identifier: str,
        pin: int,
        role: str,
        channel: int = 1,
        timeout_seconds: int = 10,
    ) -> str:
        """Configure a GPIO pin role on an OpenBK device.

        WARNING: This physically reconfigures device pins. Incorrect pin
        configuration may cause device malfunction or require a factory
        reset to recover. Verify pin assignments before executing.

        Only OpenBK devices support GPIO configuration via HTTP. Tasmota
        devices must use the WebUI or Module configuration commands.

        Args:
            identifier: IP address or device name.
            pin: Pin number (0-63). Refer to device datasheet for correct pin
                mapping before changing roles.
            role: GPIO role string (e.g. "Relay", "LED", "Btn", "WifiLED").
                Case-sensitive; must match an OpenBK IORole constant.
            channel: Channel number for the pin (0-63, default 1).
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_set_gpio")
            return _set_gpio(identifier, pin, role, channel, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_execute_command(
        identifier: str,
        command: str,
        force: bool = False,
        timeout_seconds: int = 10,
    ) -> str:
        """Execute a raw command on an IoT device.

        WARNING: Destructive operation. Raw command pass-through to the device
        via /cm?cmnd= endpoint. The command is URL-encoded and sent via HTTP GET.

        Dangerous commands (Format, reset, restart, OtaUrl, flash, backlog)
        are blocked unless force=True is passed.

        Args:
            identifier: IP address or device name.
            command: Raw command string (e.g. "Power1 ON", "Status 0",
                "SetOption19 1"). Space-separated; the first word is checked
                against the blocklist.
            force: Bypass the command blocklist. Set to True only when you
                intend to execute a blocked command. Default False.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result, including truncated response text (up to 500 chars).

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_execute_command")
            return _execute_command(identifier, command, force, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_start_ha_discovery(
        identifier: str,
        prefix: str = "homeassistant",
        timeout_seconds: int = 10,
    ) -> str:
        """Trigger Home Assistant auto-discovery on an OpenBK device.

        Sends the /ha_discovery command which causes the device to publish
        MQTT discovery messages using the given prefix.

        Only OpenBK devices support HA discovery via HTTP. For Tasmota,
        enable SetOption19 via MQTT or use the WebUI.

        Args:
            identifier: IP address or device name.
            prefix: MQTT discovery prefix (default "homeassistant").
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_start_ha_discovery")
            return _start_ha_discovery(identifier, prefix, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_get_startup_config(identifier: str, timeout_seconds: int = 10) -> str:
        """Read OpenBK startup configuration, including the byte-exact startup command.

        Returns firmware identification (version, build date, chipset, generic
        flags bitfield), the current startup command with exact byte length and
        SHA-256, LittleFS autoexec.bat presence, ping watchdog settings, and
        the firmware-derived write limits. The startup command is read from
        the /startup_command device page, which renders the full value; the
        /api/info startcmd field is truncated at 255 characters and is not used.

        Args:
            identifier: IP address or device name.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with startup configuration and firmware write limits.
        """
        try:
            start_tool_context()
            increment_tool_count("iot_get_startup_config")
            return _get_startup_config(identifier, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_startup_command(
        identifier: str,
        command: str,
        expected_current_sha256: str,
        timeout_seconds: int = 10,
        allow_empty_clear: bool = False,
        pilot_grant_token: str = "",
    ) -> str:
        """Set the OpenBK startup command with optimistic concurrency and byte-exact verification.

        Requires the SHA-256 of the currently stored command (from
        iot_get_startup_config) and refuses to overwrite when the device no
        longer matches it. The payload is validated against firmware limits
        (511-character HTTP form boundary, 510-character tokenizer
        boundary, 127-byte backlog items, printable ASCII without double
        quotes or control characters)
        before any I/O, is written exactly once without automatic retry and
        without following redirects, and is then verified by a byte-exact
        read-back (length, SHA-256, and byte comparison). The device is
        never restarted. Pass command="" together with allow_empty_clear=true
        to restore the original empty startup command (the authorized
        rollback path; same hash gate, readback and receipt).

        Outcomes: success is true only for NO_CHANGE_VERIFIED and
        APPLIED_VERIFIED; refusals are REFUSED_NO_MUTATION and ambiguous
        terminal states are APPLIED_UNVERIFIED, MUTATION_OUTCOME_UNKNOWN or
        READBACK_MISMATCH (never success with an unverified state).

        Args:
            identifier: IP address or device name.
            command: New startup command (ASCII, max 510 bytes; empty string
                clears and requires allow_empty_clear=true).
            expected_current_sha256: SHA-256 of the currently stored startup
                command as reported by iot_get_startup_config.
            timeout_seconds: Request timeout in seconds (default 10).
            allow_empty_clear: Authorize the empty-command clear/rollback.

        Returns:
            JSON mutation receipt with the canonical outcome, before/after
            length and SHA-256, verification status, and firmware limits
            applied; or a structured error (no write performed).
        """
        try:
            start_tool_context()
            increment_tool_count("iot_set_startup_command")
            # pilot_grant_token is consumed by the policy gate from the raw
            # call arguments; it is never forwarded to device handlers,
            # receipts, or logs.
            return _set_startup_command(
                identifier, command, expected_current_sha256, timeout_seconds, allow_empty_clear
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_get_flashvars_channel(identifier: str, channel: int, timeout_seconds: int = 10) -> str:
        """Read one OpenBK FlashVars retained channel (CH200..CH207; CH207 = slot 7).

        Reads the firmware's currently reported value via
        GET /cm?cmnd=GetChannel <ch>. The firmware bounds-checked slot range
        is 0..11 (MAX_RETAIN_CHANNELS 12) but slots 8..11 are LED-state
        reserved, so only CH200..CH207 are exposed. This read is the
        reported/cached value, not durable proof by itself: durable
        persistence is proven only by a read after a verified restart.

        Args:
            identifier: IP address or device name.
            channel: Retained channel index 200..207.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with the reported value, FlashVars slot number, durability
            note, and the firmware persistence evidence.
        """
        try:
            start_tool_context()
            increment_tool_count("iot_get_flashvars_channel")
            return _get_flashvars_channel(identifier, channel, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_flashvars_channel(
        identifier: str,
        channel: int,
        value: int,
        expected_current_value: int,
        timeout_seconds: int = 10,
        pilot_grant_token: str = "",
    ) -> str:
        """Pilot write bound to exactly CH207 (FlashVars slot 7) with verified delivery.

        The firmware saves to flash immediately and the SetChannel JSON reply
        carries the post-write persisted value, so one request writes and
        reads back. Requires the current value (optimistic concurrency, no
        blind overwrite; not an atomic CAS) and sends exactly once without
        automatic retry or redirect following. Rollback is a second verified
        write restoring the previous value. Values are restricted to 0/1 and
        other channels (CH200..CH206, CH208+) are refused even with a
        matching expected-before value.

        Outcomes follow the canonical vocabulary; success is true only for
        NO_CHANGE_VERIFIED and APPLIED_VERIFIED.

        Args:
            identifier: IP address or device name.
            channel: Must be exactly 207 (the pilot channel bind).
            value: New integer value, 0 or 1.
            expected_current_value: Value currently reported by
                iot_get_flashvars_channel.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON mutation receipt with the canonical outcome, or a
            structured refusal (no write performed).
        """
        try:
            start_tool_context()
            increment_tool_count("iot_set_flashvars_channel")
            # pilot_grant_token is consumed by the policy gate from the raw
            # call arguments; it is never forwarded to device handlers,
            # receipts, or logs.
            return _set_flashvars_channel(
                identifier, channel, value, expected_current_value, timeout_seconds
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_pilot_restart(
        identifier: str,
        expected_current_sha256: str,
        timeout_seconds: int = 10,
        pilot_grant_token: str = "",
    ) -> str:
        """Bounded authorized OpenBK restart for persistence verification.

        Schedules the firmware delayed module reset (default 3 seconds).
        Refuses when the stored startup command does not match
        expected_current_sha256, so a drifted or ambiguous write state can
        never authorize a reboot. The HTTP reply proves only acceptance;
        reboot completion is asynchronous, so the receipt outcome is
        ACK_SCHEDULED (success false, verified false). Re-running
        iot_get_startup_config / iot_get_flashvars_channel after the device
        returns is the persistence evidence. The reboot also clears
        RAM-resident event handlers and repeating events.

        Args:
            identifier: IP address or device name.
            expected_current_sha256: SHA-256 of the currently stored startup
                command as reported by iot_get_startup_config.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON receipt with outcome ACK_SCHEDULED, or a structured
            refusal (no restart performed).
        """
        try:
            start_tool_context()
            increment_tool_count("iot_pilot_restart")
            # pilot_grant_token is consumed by the policy gate from the raw
            # call arguments; it is never forwarded to device handlers,
            # receipts, or logs.
            return _pilot_restart(identifier, expected_current_sha256, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_get_full_info(identifier: str, timeout_seconds: int = 10) -> str:
        """Get comprehensive device information including MAC, version, flags, MQTT, and WiFi.

        Fetches Status 0 JSON from both OpenBK and Tasmota devices and returns
        all available metadata: firmware version, device name, MAC address,
        MQTT broker host, WiFi SSID, RSSI signal strength, uptime, and flags.

        Args:
            identifier: IP address or device name.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with comprehensive device information.

        @since v1.6.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_get_full_info")
            return _get_full_info(identifier, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_set_friendly_name(
        identifier: str, friendly_name: str, timeout_seconds: int = 10
    ) -> str:
        """Set device friendly name (FriendlyName1) on Tasmota devices.

        Args:
            identifier: IP address or device name.
            friendly_name: New friendly name for the device.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.6.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_set_friendly_name")
            return _set_friendly_name(identifier, friendly_name, timeout_seconds)
        except ValidationError as exc:
            return _error_response_extended(
                code="WRITE_DISABLED",
                message=str(exc),
                retryable=False,
                suggestion="Ask the server operator to set ENABLE_WRITE_OPERATIONS=1.",
            )
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))
