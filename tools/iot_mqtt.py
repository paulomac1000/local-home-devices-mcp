# mypy: disable-error-code="untyped-decorator"
"""
IoT MQTT Integration Tools

Interact with IoT devices via MQTT broker.
"""

import contextlib
import json
import time
from typing import Any

from tools.constants import (
    MQTT_BROKER,
    MQTT_PASSWORD,
    MQTT_PORT,
    MQTT_USER,
    _error_response_extended,
    _success_response,
    check_write_enabled,
    increment_tool_count,
    inject_tool_risk_prefix,
    sanitize_url_credentials,
    start_tool_context,
)
from tools.validators import ValidationError, validate_required_string

__all__ = ["_get_mqtt_client", "_mqtt_publish", "register_iot_mqtt_tools"]


def _get_mqtt_client() -> Any:
    """Get configured MQTT client.

    Returns:
        Configured mqtt.Client instance or None if paho-mqtt is not installed.
    """
    try:
        import paho.mqtt.client as mqtt

        try:
            # paho-mqtt >= 2.0 requires callback_api_version
            CallbackAPIVersion = mqtt.CallbackAPIVersion  # type: ignore[attr-defined]
            client = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION1)
        except AttributeError:
            # paho-mqtt < 2.0
            client = mqtt.Client()
        except TypeError:
            # paho-mqtt < 2.0
            client = mqtt.Client()

        if MQTT_USER:
            client.username_pw_set(MQTT_USER, MQTT_PASSWORD)

        return client
    except ImportError:
        return None


def _mqtt_publish(topic: str, payload: str, retain: bool = False, timeout_seconds: int = 10) -> str:
    """Publish an MQTT message.

    Args:
        topic: MQTT topic (e.g. "cmnd/device_389AF7/Power").
        payload: Message payload (e.g. "ON", "OFF", "TOGGLE").
        retain: Whether to retain the message.
        timeout_seconds: MQTT broker connection timeout in seconds.

    Returns:
        JSON string with result.
    """
    try:
        topic = validate_required_string(topic, "topic")
        payload = validate_required_string(payload, "payload")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    client = _get_mqtt_client()
    if not client:
        return _error_response_extended(
            code="DEPENDENCY_MISSING",
            message="paho-mqtt not installed. Install with: pip install paho-mqtt",
        )

    try:
        client.connect(MQTT_BROKER, MQTT_PORT, timeout_seconds)
        result = client.publish(topic, payload, retain=retain)
        client.disconnect()

        return _success_response(
            {
                "broker": sanitize_url_credentials(f"{MQTT_BROKER}:{MQTT_PORT}"),
                "topic": topic,
                "payload": payload,
                "retain": retain,
                "mqtt_result": result.rc,
            }
        )
    except Exception as exc:
        return _error_response_extended(
            code="INTERNAL_ERROR", message=sanitize_url_credentials(str(exc))
        )


def _mqtt_bound_target(presented_target_id: str) -> tuple[str | None, Any]:
    """Return the policy-bound target id and settings for this invocation.

    The compatibility wrapper rewrites the ``target_id`` argument to the
    bound address, so the authoritative identity comes from the invocation
    context when a target is bound. Direct legacy calls (no invocation
    context) present their own target id and resolve settings through the
    installed fallback settings (review thread PRRT_kwDOSSqfeM6_2YUH).
    """
    from local_home_devices_mcp.policy import current_context

    context = current_context()
    if context is None:
        from local_home_devices_mcp.legacy_compat import _settings_for_call

        return presented_target_id, _settings_for_call()
    if context.target is None:
        return None, None
    return context.target.target_id, context.settings


def _mqtt_get_state(target_id: str, timeout_seconds: int = 10) -> str:
    """Get current state of an authorized device via MQTT.

    Subscribes to the state topic mapped for the authorized stable target
    and returns the latest value. The topic mapping is operator-owned
    (MQTT_TARGET_TOPICS); a target without a mapping is refused before any
    broker I/O.

    Args:
        target_id: Stable authorized target ID (e.g. "dev_1a2b3c").
        timeout_seconds: How long to wait for state message in seconds.

    Returns:
        JSON string with device state.
    """
    try:
        target_id = validate_required_string(target_id, "target_id")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    effective_target_id, settings = _mqtt_bound_target(target_id)
    if effective_target_id is None or settings is None:
        return _error_response_extended(
            code="TARGET_NOT_BOUND",
            message="MQTT state lookup requires a bound authorized target",
            suggestion=(
                "Invoke iot_mqtt_get_state with a stable target_id authorized "
                "for the calling principal."
            ),
        )

    topic_prefix = settings.mqtt_target_topics.get(effective_target_id)
    if not topic_prefix:
        return _error_response_extended(
            code="TOPIC_UNMAPPED",
            message=f"No MQTT topic mapping configured for target '{effective_target_id}'",
            suggestion="Add the target to MQTT_TARGET_TOPICS",
        )

    client = _get_mqtt_client()
    if not client:
        return _error_response_extended(
            code="DEPENDENCY_MISSING",
            message="paho-mqtt not installed",
        )

    state_topic = f"tele/{topic_prefix}/STATE"
    received_messages: list[dict[str, str]] = []

    def on_message(_client: Any, _userdata: Any, msg: Any) -> None:
        received_messages.append({"topic": msg.topic, "payload": msg.payload.decode()})

    client.on_message = on_message
    try:
        client.connect(MQTT_BROKER, MQTT_PORT, timeout_seconds)
        client.subscribe(state_topic)
        client.loop_start()
        time.sleep(timeout_seconds)
    except Exception as exc:
        return _error_response_extended(
            code="INTERNAL_ERROR", message=sanitize_url_credentials(str(exc))
        )
    finally:
        with contextlib.suppress(Exception):
            client.loop_stop()
        with contextlib.suppress(Exception):
            client.disconnect()

    if not received_messages:
        return _error_response_extended(
            code="TIMEOUT",
            message="No state message received within timeout",
            suggestion=(
                "Device may be connected to MQTT but not publishing state. "
                "Use iot_get_device_info to check if GPIO channels are configured."
            ),
        )

    latest = received_messages[-1]
    try:
        payload = json.loads(latest["payload"])
    except json.JSONDecodeError:
        payload = latest["payload"]

    return _success_response(
        {
            "topic": latest["topic"],
            "state": payload,
            "messages_received": len(received_messages),
        }
    )


def _mqtt_build_command_topic(device_name: str, command: str = "Power") -> str:
    """Build MQTT command topic for a device.

    Args:
        device_name: Device MQTT topic (e.g. "device_389AF7").
        command: Command name (default "Power").

    Returns:
        JSON string with topic information.
    """
    try:
        device_name = validate_required_string(device_name, "device_name")
        command = validate_required_string(command, "command")
    except ValidationError as exc:
        return _error_response_extended(code="INVALID_PARAM", message=str(exc))

    topic = f"cmnd/{device_name}/{command}"
    state_topic = f"stat/{device_name}/{command}"
    tele_topic = f"tele/{device_name}/STATE"

    return _success_response(
        {
            "device_name": device_name,
            "command": command,
            "command_topic": topic,
            "state_topic": state_topic,
            "telemetry_topic": tele_topic,
            "example_payloads": {
                "ON": "Turn device ON",
                "OFF": "Turn device OFF",
                "TOGGLE": "Toggle device state",
                "0": "Set brightness/channel to 0",
                "100": "Set brightness/channel to 100",
            },
        }
    )


def register_iot_mqtt_tools(mcp: Any) -> None:
    """Register IoT MQTT tools with the MCP server."""

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_mqtt_publish(
        topic: str, payload: str, retain: bool = False, timeout_seconds: int = 10
    ) -> str:
        """Publish an MQTT message to control an IoT device.

        Args:
            topic: MQTT topic (e.g. "cmnd/device_389AF7/Power").
            payload: Message payload (e.g. "ON", "OFF", "TOGGLE").
            retain: Whether to retain the message (default False).
            timeout_seconds: MQTT broker connection timeout in seconds (default 10).

        Returns:
            JSON with result.

        @since v1.2.0
        """
        try:
            start_tool_context()
            check_write_enabled()
            increment_tool_count("iot_mqtt_publish")
            return _mqtt_publish(topic, payload, retain, timeout_seconds)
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
    def iot_mqtt_get_state(target_id: str, timeout_seconds: int = 10) -> str:
        """Get current state of an authorized device via MQTT.

        Subscribes to the state topic mapped for the authorized stable
        target (MQTT_TARGET_TOPICS) and returns the latest value.

        Args:
            target_id: Stable authorized target ID (e.g. "dev_1a2b3c").
            timeout_seconds: How long to wait for state message in seconds (default 10).

        Returns:
            JSON with device state.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_mqtt_get_state")
            return _mqtt_get_state(target_id, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_mqtt_build_command_topic(device_name: str, command: str = "Power") -> str:
        """Build MQTT command topic for a device.

        Args:
            device_name: Device MQTT topic (e.g. "device_389AF7").
            command: Command name (default "Power").

        Returns:
            JSON with topic information.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_mqtt_build_command_topic")
            return _mqtt_build_command_topic(device_name, command)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))
