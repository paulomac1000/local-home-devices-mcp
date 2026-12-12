"""URL dispatch for supported device HTTP configuration commands."""

from __future__ import annotations

import urllib.parse
from typing import Any

from tools.constants import (
    OPENBK_HTTP_INCOMING_BUFFER_MAX_BYTES,
    OPENBK_HTTP_MIN_REQUEST_OVERHEAD_BYTES,
    OPENBK_STARTUP_ENCODED_REQUEST_MAX_BYTES,
)
from tools.device_http_transport import DeviceConnectionError

__all__ = ["_build_url"]


def _build_url(device_type: str, endpoint_name: str, **params: Any) -> tuple[str, str]:
    """Build a device-specific URL path for a named endpoint."""
    if device_type not in ("openbk", "tasmota", "tuya", "openhasp"):
        raise DeviceConnectionError(f"[UNSUPPORTED_TYPE] Unknown device type: {device_type}")

    if endpoint_name == "get_full_info":
        if device_type in ("openbk", "tasmota"):
            return ("/cm?cmnd=Status%200", device_type)
        raise DeviceConnectionError(
            f"[UNSUPPORTED_TYPE] get_full_info is not supported for {device_type}"
        )

    if endpoint_name == "execute_command":
        if device_type in ("openbk", "tasmota"):
            command: str = str(params.get("command", ""))
            encoded = urllib.parse.quote(command, safe="")
            return (f"/cm?cmnd={encoded}", device_type)
        raise DeviceConnectionError(
            f"[UNSUPPORTED_TYPE] execute_command is not supported for {device_type}"
        )

    if endpoint_name == "set_startup_command":
        if device_type == "openbk":
            command = str(params.get("command", ""))
            encoded = urllib.parse.quote(command, safe="")
            url_path = f"/startup_command?startup_cmd=1&data={encoded}"
            request_line_bytes = len(f"GET {url_path} HTTP/1.1\r\n".encode("ascii"))
            if request_line_bytes > OPENBK_STARTUP_ENCODED_REQUEST_MAX_BYTES:
                raise DeviceConnectionError(
                    f"[ENCODED_REQUEST_TOO_LONG] Complete encoded HTTP request would be "
                    f"{request_line_bytes + OPENBK_HTTP_MIN_REQUEST_OVERHEAD_BYTES} bytes; "
                    f"the device receive buffer is {OPENBK_HTTP_INCOMING_BUFFER_MAX_BYTES} "
                    f"bytes (httpserver/http_tcp_server.c:11 INCOMING_BUFFER_SIZE). "
                    "URL encoding can expand the payload; the device would truncate "
                    "the request. Shorten the command."
                )
            return (url_path, "openbk")
        raise DeviceConnectionError(
            "[UNSUPPORTED_TYPE] set_startup_command is only supported on OpenBK devices"
        )

    if endpoint_name in (
        "api_info",
        "startup_command_page",
        "autoexec_bat",
        "ping_watchdog_page",
    ):
        if device_type != "openbk":
            raise DeviceConnectionError(
                f"[UNSUPPORTED_TYPE] {endpoint_name} is only supported on OpenBK devices"
            )
        paths = {
            "api_info": "/api/info",
            "startup_command_page": "/startup_command",
            "autoexec_bat": "/api/lfs/autoexec.bat",
            "ping_watchdog_page": "/cfg_ping",
        }
        return (paths[endpoint_name], "openbk")

    if endpoint_name in ("get_flashvars_channel", "set_flashvars_channel", "pilot_restart"):
        if device_type != "openbk":
            raise DeviceConnectionError(
                f"[UNSUPPORTED_TYPE] {endpoint_name} is only supported on OpenBK devices"
            )
        if endpoint_name == "get_flashvars_channel":
            channel: int = params.get("channel", 0)
            return (f"/cm?cmnd=GetChannel%20{channel}", "openbk")
        if endpoint_name == "set_flashvars_channel":
            channel = params.get("channel", 0)
            value: int = params.get("value", 0)
            url_path = f"/cm?cmnd=SetChannel%20{channel}%20{value}"
            request_line_bytes = len(f"GET {url_path} HTTP/1.1\r\n".encode("ascii"))
            if request_line_bytes > OPENBK_STARTUP_ENCODED_REQUEST_MAX_BYTES:
                raise DeviceConnectionError(
                    f"[ENCODED_REQUEST_TOO_LONG] Complete encoded HTTP request would be "
                    f"{request_line_bytes + OPENBK_HTTP_MIN_REQUEST_OVERHEAD_BYTES} bytes; "
                    f"the device receive buffer is {OPENBK_HTTP_INCOMING_BUFFER_MAX_BYTES} "
                    "bytes (httpserver/http_tcp_server.c:11 INCOMING_BUFFER_SIZE)."
                )
            return (url_path, "openbk")
        return ("/cm?cmnd=restart%203", "openbk")

    if device_type == "openbk":
        return _build_openbk_url(endpoint_name, **params)

    if device_type == "tasmota":
        return _build_tasmota_url(endpoint_name, **params)

    raise DeviceConnectionError(
        f"[UNSUPPORTED_TYPE] HTTP endpoints are not available for {device_type}"
    )


def _build_openbk_url(endpoint_name: str, **params: Any) -> tuple[str, str]:
    if endpoint_name == "set_flags":
        flags: int = params.get("flags", 0)
        if not isinstance(flags, int) or flags < 0:
            raise DeviceConnectionError(
                "[INVALID_PARAM] flags must be a non-negative integer bitfield"
            )
        flag_parts: list[str] = []
        for bit in range(64):
            if (flags >> bit) & 1:
                flag_parts.append(f"flag{bit}=1")
        flag_parts.append("setFlags=1")
        return (f"/cfg_generic?{'&'.join(flag_parts)}", "openbk")

    if endpoint_name == "set_name":
        short = str(params.get("short_name", ""))
        full = urllib.parse.quote(str(params.get("full_name", params.get("name", ""))))
        return (f"/cfg_name?shortName={urllib.parse.quote(short)}&name={full}", "openbk")

    if endpoint_name == "configure_mqtt":
        host = str(params.get("host", ""))
        port = str(params.get("port", "1883"))
        client = str(params.get("client", ""))
        group = str(params.get("group", ""))
        user = str(params.get("user", ""))
        password = str(params.get("password", ""))
        parts = [
            f"host={urllib.parse.quote(host)}",
            f"port={port}",
            f"client={urllib.parse.quote(client)}",
        ]
        if group:
            parts.append(f"group={urllib.parse.quote(group)}")
        if user:
            parts.append(f"user={urllib.parse.quote(user)}")
        if password:
            parts.append(f"password={urllib.parse.quote(password)}")
        return (f"/cfg_mqtt_set?{'&'.join(parts)}", "openbk")

    if endpoint_name == "set_gpio":
        pin: int = params.get("pin", 0)
        role = str(params.get("role", ""))
        channel: int = params.get("channel", 0)
        return (
            f"/cfg_pins?pin{pin}_role={urllib.parse.quote(role)}&pin{pin}_channel={channel}",
            "openbk",
        )

    if endpoint_name == "start_ha_discovery":
        prefix = str(params.get("prefix", "homeassistant"))
        return (f"/ha_discovery?prefix={urllib.parse.quote(prefix)}", "openbk")

    raise DeviceConnectionError(
        f"[UNSUPPORTED_TYPE] Endpoint '{endpoint_name}' is not supported on OpenBK"
    )


def _build_tasmota_url(endpoint_name: str, **params: Any) -> tuple[str, str]:
    if endpoint_name == "set_flags":
        flags: int = params.get("flags", 0)
        if not isinstance(flags, int) or flags < 0:
            raise DeviceConnectionError("[INVALID_PARAM] flags must be non-negative")
        commands: list[str] = []
        for bit in range(32):
            if (flags >> bit) & 1:
                commands.append(f"SetOption{bit} 1")
        if not commands:
            raise DeviceConnectionError("[INVALID_PARAM] No flags set in bitfield")
        command = "; ".join(commands)
        if len(commands) > 1:
            return (f"/cm?cmnd=backlog%20{urllib.parse.quote(command)}", "tasmota")
        return (f"/cm?cmnd={urllib.parse.quote(commands[0])}", "tasmota")

    if endpoint_name == "set_name":
        short = str(params.get("short_name", ""))
        full = str(params.get("full_name", params.get("name", "")))
        if full:
            command = f"DeviceName {full}; FriendlyName1 {short}"
            return (f"/cm?cmnd=backlog%20{urllib.parse.quote(command)}", "tasmota")
        return (f"/cm?cmnd=DeviceName%20{urllib.parse.quote(short)}", "tasmota")

    if endpoint_name == "configure_mqtt":
        parts = []
        for key, command in [
            ("host", "MqttHost"),
            ("port", "MqttPort"),
            ("client", "MqttClient"),
            ("group", "GroupTopic"),
            ("user", "MqttUser"),
            ("password", "MqttPassword"),
        ]:
            value = params.get(key)
            if value is not None and str(value):
                parts.append(f"{command} {value}")
        if not parts:
            raise DeviceConnectionError("[INVALID_PARAM] No MQTT parameters provided")
        if len(parts) == 1:
            return (f"/cm?cmnd={urllib.parse.quote(parts[0])}", "tasmota")
        return (f"/cm?cmnd=backlog%20{urllib.parse.quote('; '.join(parts))}", "tasmota")

    if endpoint_name == "set_friendly_name":
        name = str(params.get("friendly_name", ""))
        return (f"/cm?cmnd=FriendlyName1%20{urllib.parse.quote(name)}", "tasmota")

    if endpoint_name == "start_ha_discovery":
        return ("/cm?cmnd=SetOption19%201", "tasmota")

    if endpoint_name == "set_startup_command":
        command = str(params.get("command", ""))
        rule = f"Rule1 ON System#Boot do {command} endon"
        return (f"/cm?cmnd=backlog%20{urllib.parse.quote(rule)}%3BRule1%201", "tasmota")

    if endpoint_name == "set_gpio":
        raise DeviceConnectionError(
            "[UNSUPPORTED_TYPE] GPIO configuration requires Module/GPIO commands "
            "on Tasmota -- use the WebUI or iot_execute_command instead."
        )

    raise DeviceConnectionError(
        f"[UNSUPPORTED_TYPE] Endpoint '{endpoint_name}' is not supported on Tasmota"
    )
