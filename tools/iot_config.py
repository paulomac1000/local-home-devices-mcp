# mypy: disable-error-code="untyped-decorator"
"""IoT Device Configuration Tools

Device configuration tools for OpenBK and Tasmota devices.
Uses the _DeviceHttpSession from http_session.py for HTTP communication.

OpenBeken firmware facts cited by this module are from tag 1.17.482; paths
are upstream repository paths relative to src/:
- /startup_command page (httpserver/http_fns.c:1626): writes decode "data"
  into char tmpA[512] (http_fns.c:1627,1637) and always print "Command
  changed!" (http_fns.c:1640) whether or not the value changed.
- The same page renders the stored value through add_label_input
  (httpserver/http_fns.c:166-175) with poststr(request, value)
  (http_fns.c:173), which writes the full string (httpserver/new_http.c:572);
  this is the only byte-exact HTTP read path.
- /api/info prints startcmd via hprintf255 (httpserver/rest_interface.c:879);
  hprintf255 formats into char tmp[256] with vsnprintf(tmp, 255, ...)
  (httpserver/new_http.c:579-588), truncating at 255 characters.
- Storage: g_cfg.initCommandLine is char[1568] on non-W600/W800 platforms
  (new_pins.h:1232), char[512] on W600/W800 (new_pins.h:1228).
- Tokenizer: MAX_CMD_LEN 512 (cmnds/cmd_tokenizer.c:10).
- backlog items: cmnd_backlog copies each ';'-separated item into
  char copy[128] and drops bytes past the 127th (cmnds/cmd_tasmota.c:106,122).
- Ping watchdog config: ping_interval/ping_seconds/ping_host[64]
  (new_pins.h:1219-1222); /cfg_ping exposes host and disconnectTime only
  (httpserver/http_fns.c:1193-1195); the interval setter is not reachable
  over HTTP at this tag (http_fns.c:1167-1171, commands in cmnds/cmd_main.c:709-739).
- autoexec.bat runs at boot (user_main.c:885) and is readable via
  /api/lfs/<file> (httpserver/rest_interface.c:178,348-364; 404 when LittleFS
  or the file is absent).
"""

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from tools.constants import (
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
    start_tool_context,
)
from tools.http_session import DeviceConnectionError, _build_url, _DeviceHttpSession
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
    "register_iot_config_tools",
    "_set_flags",
    "_set_name",
    "_configure_mqtt",
    "_set_gpio",
    "_execute_command",
    "_start_ha_discovery",
    "_get_full_info",
    "_set_startup_command",
    "_get_startup_config",
    "_set_friendly_name",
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
_PING_HOST_RE = re.compile(r'name="host" value="([^"]*)"')
_PING_DISCONNECT_RE = re.compile(r'name="disconnectTime" value="(-?\d+)"')


def _sha256_hex(payload: str) -> str:
    """Return the SHA-256 hex digest of the UTF-8 encoding of payload."""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_int_or_none(value: Any) -> int | None:
    """Parse a scalar to int, returning None when it is not numeric."""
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

    Args:
        html: Raw page body.

    Returns:
        The stored command, or None when it cannot be recovered reliably.
    """
    match = _STARTUP_FIELD_RE.search(html)
    if match is None:
        return None
    value = match.group(1)
    return None if '"' in value else value


def _fetch_startup_command_page(session: _DeviceHttpSession) -> str | None:
    """Read the stored startup command byte-exactly via the device page.

    Args:
        session: Device HTTP session.

    Returns:
        The stored command, or None when the page fetched but the field
        could not be parsed.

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


def _validate_startup_command_payload(command: str) -> None:
    """Validate a startup-command payload against all firmware-derived limits.

    Checks, in order: printable ASCII without double quotes and control
    characters, total length <= 512 bytes (HTTP form buffer, which is the
    smallest end-to-end buffer), and each backlog item <= 127 bytes because
    cmnd_backlog silently drops bytes past the 127th of every ';'-separated
    item once a segment begins with the "backlog" command word.

    Args:
        command: Raw payload; bytes are significant and are never stripped.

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
            session.get_form(url_path)
        else:
            session.get_json(url_path)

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
        session.get_form(url_path)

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
        session.get_form(url_path)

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
        session.get_form(url_path)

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
        raw = session.get_form(url_path)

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
        session.get_form(url_path)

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


def _set_startup_command(
    identifier: str,
    command: str,
    expected_current_sha256: str,
    timeout_seconds: int = 10,
) -> str:
    """Set the startup command on an OpenBK device with verified delivery.

    The write is default-disabled behind the server write guard, requires the
    SHA-256 of the currently stored command (optimistic concurrency, no blind
    overwrite), is validated against firmware-derived limits before any I/O,
    is sent exactly once (no automatic retry, max_retries=0), and is verified
    by a byte-exact read-back through the /startup_command page. The device
    is never restarted. When read-back is impossible the receipt reports
    verification_status "unverified" instead of claiming verified success.

    Args:
        identifier: IP address or device name.
        command: New startup command. ASCII only, no double quotes or control
            characters, max 512 bytes total, each backlog item max 127 bytes.
        expected_current_sha256: SHA-256 of the currently stored startup
            command as reported by iot_get_startup_config.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string. On success a mutation receipt with before/after length
        and SHA-256, firmware limits applied, verification status, and a UTC
        timestamp. On refusal a structured error (no write performed).
    """
    from tools.iot_discovery import _detect_device_type

    try:
        identifier = validate_required_string(identifier, "identifier")
        validate_sha256_hex(expected_current_sha256, "expected_current_sha256")
        _validate_startup_command_payload(command)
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

    if device_type != "openbk":
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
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
        return _error_response_extended(code="UNSUPPORTED_TYPE", message=str(exc))

    timestamp = datetime.now(UTC).isoformat()
    payload_len = len(command.encode("utf-8"))
    payload_sha = _sha256_hex(command)
    limits = _firmware_limits_receipt()

    # max_retries=0: a write must never be retried automatically.
    session = _DeviceHttpSession(
        f"http://{ip_address}", default_timeout=timeout_seconds, max_retries=0
    )

    try:
        current = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="PRE_READ_UNAVAILABLE",
            message=f"Cannot read the current startup command: {exc}",
            retryable=False,
            suggestion=(
                "Refusing to write without a verified pre-read (no blind overwrite). "
                "Retry once the device is reachable."
            ),
        )
    if current is None:
        return _error_response_extended(
            code="PRE_READ_UNPARSEABLE",
            message="Could not parse the startup command field on the /startup_command page",
            suggestion="Refusing to write without a verified pre-read (no blind overwrite).",
        )

    before = {
        "length_bytes": len(current.encode("utf-8")),
        "sha256": _sha256_hex(current),
    }

    if before["sha256"] != expected_current_sha256:
        return _error_response_extended(
            code="EXPECTED_HASH_MISMATCH",
            message=(
                f"Current startup command SHA-256 {before['sha256']} does not match the "
                f"expected {expected_current_sha256}; refusing to overwrite"
            ),
            retryable=False,
            suggestion="Re-read with iot_get_startup_config and retry with the fresh hash.",
            current_length_bytes=before["length_bytes"],
        )

    def _receipt(
        *,
        changed: bool,
        write_performed: bool,
        verified: bool,
        verification_status: str,
        verification_note: str,
        after: dict[str, Any] | None,
    ) -> str:
        return _success_response(
            {
                "device_type": dev_type,
                "ip": ip_address,
                "changed": changed,
                "write_performed": write_performed,
                "verified": verified,
                "verification_status": verification_status,
                "verification_note": verification_note,
                "payload": {"length_bytes": payload_len, "sha256": payload_sha},
                "before": before,
                "after": after,
                "firmware_limits_applied": limits,
                "timestamp": timestamp,
            }
        )

    if current == command:
        return _receipt(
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
        session.get_form(url_path)
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="WRITE_FAILED",
            message=f"Startup command write failed: {exc}",
            retryable=False,
            suggestion=(
                "The device may or may not have applied the change; re-read with "
                "iot_get_startup_config before retrying."
            ),
        )

    try:
        readback = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        return _receipt(
            changed=True,
            write_performed=True,
            verified=False,
            verification_status="unverified",
            verification_note=f"Read-back failed after the write: {exc}",
            after=None,
        )

    if readback is None:
        return _receipt(
            changed=True,
            write_performed=True,
            verified=False,
            verification_status="unverified",
            verification_note=("Read-back page could not be parsed; byte verification impossible."),
            after=None,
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
            changed=True,
            write_performed=True,
            verified=True,
            verification_status="verified",
            verification_note="Read-back is byte-identical to the payload.",
            after=after,
        )
    return _receipt(
        changed=True,
        write_performed=True,
        verified=False,
        verification_status="unverified",
        verification_note=(
            f"Read-back mismatch: expected {payload_len} bytes / {payload_sha}, "
            f"observed {after['length_bytes']} bytes / {after['sha256']}"
        ),
        after=after,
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

    try:
        api_url, _ = _build_url(device_type, "api_info")
        status_url, dev_type = _build_url(device_type, "get_full_info")
    except DeviceConnectionError as exc:
        return _error_response_extended(
            code="UNSUPPORTED_TYPE",
            message=str(exc),
            suggestion="iot_get_startup_config is only supported on OpenBK devices.",
        )

    session = _DeviceHttpSession(f"http://{ip_address}", default_timeout=timeout_seconds)

    try:
        api_info = session.get_json(api_url)
        status0 = session.get_json(status_url)
        stored_command = _fetch_startup_command_page(session)
    except DeviceConnectionError as exc:
        msg = str(exc)
        if msg.startswith("[UNSUPPORTED_TYPE]"):
            return _error_response_extended(code="UNSUPPORTED_TYPE", message=msg)
        return _error_response_extended(code="DEVICE_ERROR", message=msg)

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
        session.get_form(url_path)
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

    # Flags. For OpenBK the authoritative generic flags bitfield is the
    # /api/info "flags" value (rest_interface.c:865,872). Status 0's
    # StatusLOG.SetOption array is the Tasmota-compatible SetOption view and
    # is a different value; the previous implementation reported SetOption[0]
    # as generic_flags, conflating the two.
    flags_data: dict[str, Any] = {}
    if dev_type == "openbk":
        try:
            api_url, _ = _build_url("openbk", "api_info")
            api_info = session.get_json(api_url)
        except DeviceConnectionError as exc:
            return _error_response_extended(
                code="DEVICE_ERROR", message=f"/api/info fetch failed: {exc}"
            )
        flags_data["generic_flags"] = _parse_int_or_none(api_info.get("flags"))
        flags_data["generic_flags_source"] = "/api/info flags"
        set_option = status_log.get("SetOption", [])
        if isinstance(set_option, list) and set_option:
            try:
                raw_0 = int(set_option[0], 16) if isinstance(set_option[0], str) else set_option[0]
            except (ValueError, TypeError):  # fmt: skip
                raw_0 = None
            flags_data["tasmota_compat_setoption0"] = raw_0
        if isinstance(set_option, list) and len(set_option) >= 2:
            try:
                raw_1_hex = set_option[1] if isinstance(set_option[1], str) else str(set_option[1])
                # SetOption[1] may contain >32 bits on some OBK versions — mask to uint32
                raw_1 = int(raw_1_hex[-8:] if len(raw_1_hex) > 8 else raw_1_hex, 16)
            except (ValueError, TypeError):  # fmt: skip
                raw_1 = None
            flags_data["tasmota_compat_setoption1"] = raw_1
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

        @since v1.7.0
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
    ) -> str:
        """Set the OpenBK startup command with optimistic concurrency and byte-exact verification.

        Requires the SHA-256 of the currently stored command (from
        iot_get_startup_config) and refuses to overwrite when the device no
        longer matches it. The payload is validated against firmware limits
        (512-byte HTTP form buffer, 512-byte tokenizer, 127-byte backlog
        items, printable ASCII without double quotes or control characters)
        before any I/O, is written exactly once without automatic retry, and
        is then verified by a byte-exact read-back (length, SHA-256, and byte
        equality). Reports verification_status "unverified" instead of a
        verified success when read-back is impossible. Never restarts the
        device and is OpenBK-only.

        Args:
            identifier: IP address or device name.
            command: New startup command (ASCII, max 512 bytes, backlog items max 127 bytes).
            expected_current_sha256: SHA-256 of the currently stored startup command.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON mutation receipt with before/after hashes, firmware limits
            applied, verification status, and a UTC timestamp.

        @since v1.7.0 (verified write; replaces the unverified form write)
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_set_startup_command")
            return _set_startup_command(
                identifier, command, expected_current_sha256, timeout_seconds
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
