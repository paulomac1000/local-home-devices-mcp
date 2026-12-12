"""
Unit tests for IoT MCP MQTT tools.
"""

import json
import time as _time
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from local_home_devices_mcp.config import Settings
from tools.iot_mqtt import (
    _get_mqtt_client,
    _mqtt_build_command_topic,
    _mqtt_get_state,
    _mqtt_publish,
    register_iot_mqtt_tools,
)

pytestmark = pytest.mark.unit

MAPPED_SETTINGS = replace(
    Settings.for_mock(),
    mqtt_target_topics={"dev_x": "device_test", "dev_y": "other_device"},
)


@pytest.fixture
def mapped_mqtt_topics():
    """Install fallback settings carrying the operator topic mapping.

    The no-invocation-context path of _mqtt_get_state resolves settings
    through legacy_compat._settings_for_call().
    """
    with patch("local_home_devices_mcp.legacy_compat._fallback_settings", MAPPED_SETTINGS):
        yield MAPPED_SETTINGS


class TestGetMqttClient:
    """Tests for MQTT client creation."""

    def test_get_client_success(self):
        """Should return a configured MQTT client."""
        with patch("paho.mqtt.client.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            with (
                patch("tools.iot_mqtt.MQTT_USER", "testuser"),
                patch("tools.iot_mqtt.MQTT_PASSWORD", "testpass"),
            ):
                client = _get_mqtt_client()
                assert client is not None
                mock_client.username_pw_set.assert_called_once_with("testuser", "testpass")

    def test_get_client_no_paho(self):
        """Should return None when paho-mqtt is not installed."""
        with patch.dict("sys.modules", {"paho": None, "paho.mqtt": None, "paho.mqtt.client": None}):
            client = _get_mqtt_client()
            assert client is None

    def test_get_client_v2_api(self):
        """Should use VERSION1 callback API for paho-mqtt >= 2.0."""
        with patch("paho.mqtt.client.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            # Simulate v2 API availability
            import paho.mqtt.client as mqtt

            orig_cb = getattr(mqtt, "CallbackAPIVersion", None)
            mqtt.CallbackAPIVersion = MagicMock()
            mqtt.CallbackAPIVersion.VERSION1 = "VERSION1"
            try:
                with patch("tools.iot_mqtt.MQTT_USER", ""):
                    client = _get_mqtt_client()
                    assert client is mock_client
                    mock_client_class.assert_called_once_with(callback_api_version="VERSION1")
            finally:
                if orig_cb is not None:
                    mqtt.CallbackAPIVersion = orig_cb
                else:
                    delattr(mqtt, "CallbackAPIVersion")

    def test_get_client_v1_api(self):
        """Should fall back to plain Client() for paho-mqtt < 2.0."""
        with patch("paho.mqtt.client.Client") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client
            # Simulate v1 API (no CallbackAPIVersion)
            import paho.mqtt.client as mqtt

            orig_cb = getattr(mqtt, "CallbackAPIVersion", None)
            if hasattr(mqtt, "CallbackAPIVersion"):
                delattr(mqtt, "CallbackAPIVersion")
            try:
                with patch("tools.iot_mqtt.MQTT_USER", ""):
                    client = _get_mqtt_client()
                    assert client is mock_client
                    mock_client_class.assert_called_once_with()
            finally:
                if orig_cb is not None:
                    mqtt.CallbackAPIVersion = orig_cb


class TestMqttPublish:
    """Tests for MQTT publish."""

    def test_publish_success(self):
        """Should publish message and return success."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_result = MagicMock()
            mock_result.rc = 0
            mock_client.publish.return_value = mock_result
            mock_get_client.return_value = mock_client

            result = _mqtt_publish("cmnd/test/Power", "ON")
            data = json.loads(result)

            assert data["success"] is True
            assert data["data"]["topic"] == "cmnd/test/Power"
            assert data["data"]["payload"] == "ON"
            assert data["data"]["mqtt_result"] == 0
            mock_client.connect.assert_called_once()
            mock_client.disconnect.assert_called_once()

    def test_publish_no_client(self):
        """Should return error when paho-mqtt is not installed."""
        with patch("tools.iot_mqtt._get_mqtt_client", return_value=None):
            result = _mqtt_publish("cmnd/test/Power", "ON")
            data = json.loads(result)
            assert data["success"] is False
            assert "paho-mqtt not installed" in data["error"]["message"]
            assert data["error"]["code"] == "DEPENDENCY_MISSING"

    def test_publish_connection_error(self):
        """Should handle connection errors gracefully."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.connect.side_effect = Exception("Connection refused")
            mock_get_client.return_value = mock_client

            result = _mqtt_publish("cmnd/test/Power", "ON")
            data = json.loads(result)
            assert data["success"] is False
            assert "Connection refused" in data["error"]["message"]


class TestMqttGetState:
    """Tests for MQTT state retrieval (target-bound, mapped topics)."""

    def test_get_state_success(self, mapped_mqtt_topics):
        """Should receive and return state message for the mapped topic."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()

            def capture_on_message(*args, **kwargs):
                if mock_client.on_message:
                    msg = MagicMock()
                    msg.topic = "tele/device_test/STATE"
                    msg.payload = b'{"POWER":"ON"}'
                    mock_client.on_message(mock_client, None, msg)

            mock_client.loop_start.side_effect = capture_on_message
            mock_get_client.return_value = mock_client

            with patch("tools.iot_mqtt.time.sleep"):
                result = _mqtt_get_state("dev_x", timeout_seconds=1)
                data = json.loads(result)

                assert data["success"] is True
                assert data["data"]["topic"] == "tele/device_test/STATE"
                assert data["data"]["state"]["POWER"] == "ON"
                mock_client.subscribe.assert_called_once_with("tele/device_test/STATE")

    def test_get_state_no_client(self, mapped_mqtt_topics):
        """Should return error when paho-mqtt is not installed."""
        with patch("tools.iot_mqtt._get_mqtt_client", return_value=None):
            result = _mqtt_get_state("dev_x")
            data = json.loads(result)
            assert data["success"] is False
            assert "paho-mqtt not installed" in data["error"]["message"]
            assert data["error"]["code"] == "DEPENDENCY_MISSING"

    def test_get_state_timeout(self, mapped_mqtt_topics):
        """Should return error when no message received."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client

            with patch("tools.iot_mqtt.time.sleep"):
                result = _mqtt_get_state("dev_x", timeout_seconds=1)
                data = json.loads(result)
                assert data["success"] is False
                assert "No state message" in data["error"]["message"]
                assert data["error"]["code"] == "TIMEOUT"

    def test_get_state_unmapped_target_refused_before_io(self, mapped_mqtt_topics):
        """TOPIC_UNMAPPED: unmapped targets never reach the broker."""
        with (
            patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client,
            patch("tools.iot_discovery._resolve_ip") as mock_resolve,
        ):
            result = _mqtt_get_state("dev_unmapped", timeout_seconds=1)
            data = json.loads(result)
            assert data["success"] is False
            assert data["error"]["code"] == "TOPIC_UNMAPPED"
            assert "MQTT_TARGET_TOPICS" in data["error"]["suggestion"]
            mock_get_client.assert_not_called()
            mock_resolve.assert_not_called()

    def test_get_state_no_invocation_context_and_no_settings_fails_closed(self):
        """Without context or installed fallback settings the call fails closed."""
        with (
            patch("local_home_devices_mcp.legacy_compat._fallback_settings", None),
            patch("local_home_devices_mcp.policy.current_context", return_value=None),
            pytest.raises(RuntimeError, match="legacy safety settings are not installed"),
        ):
            _mqtt_get_state("dev_x", timeout_seconds=1)


class TestMqttTopicMappingConfig:
    """MQTT_TARGET_TOPICS parses fail-closed (review thread 2YUH)."""

    def test_valid_mapping_loads(self, monkeypatch):
        monkeypatch.setenv(
            "MQTT_TARGET_TOPICS",
            json.dumps({"dev_x": "device_test", "dev_y": "other_device"}),
        )
        from local_home_devices_mcp.config import _json_topic_mapping

        mapping = _json_topic_mapping("MQTT_TARGET_TOPICS")
        assert mapping == {"dev_x": "device_test", "dev_y": "other_device"}

    def test_unset_returns_empty(self, monkeypatch):
        monkeypatch.delenv("MQTT_TARGET_TOPICS", raising=False)
        from local_home_devices_mcp.config import _json_topic_mapping

        assert _json_topic_mapping("MQTT_TARGET_TOPICS") == {}

    def test_invalid_json_fails_closed(self, monkeypatch):
        monkeypatch.setenv("MQTT_TARGET_TOPICS", "{not json")
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="MQTT_TARGET_TOPICS"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_non_object_fails_closed(self, monkeypatch):
        monkeypatch.setenv("MQTT_TARGET_TOPICS", '["dev_x"]')
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="MQTT_TARGET_TOPICS"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_empty_value_fails_closed(self, monkeypatch):
        monkeypatch.setenv("MQTT_TARGET_TOPICS", '{"dev_x": ""}')
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="non-empty"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_empty_key_fails_closed(self, monkeypatch):
        monkeypatch.setenv("MQTT_TARGET_TOPICS", '{"": "topic"}')
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="non-empty"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_duplicate_topic_fails_closed(self, monkeypatch):
        monkeypatch.setenv(
            "MQTT_TARGET_TOPICS",
            '{"dev_x": "same_topic", "dev_y": "same_topic"}',
        )
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="same topic"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_duplicate_json_keys_fail_closed(self, monkeypatch):
        monkeypatch.setenv(
            "MQTT_TARGET_TOPICS",
            '{"dev_x": "topic_a", "dev_x": "topic_b"}',
        )
        from local_home_devices_mcp.config import _json_topic_mapping

        with pytest.raises(ValueError, match="duplicate"):
            _json_topic_mapping("MQTT_TARGET_TOPICS")

    def test_load_settings_wires_mapping(self, monkeypatch):
        monkeypatch.setenv("MQTT_TARGET_TOPICS", '{"dev_x": "device_test"}')
        from local_home_devices_mcp.config import load_settings

        settings = load_settings()
        assert settings.mqtt_target_topics == {"dev_x": "device_test"}

    def test_settings_validate_rejects_bad_mapping(self):
        with pytest.raises(ValueError, match="same topic"):
            replace(
                Settings.for_mock(),
                mqtt_target_topics={"dev_x": "t", "dev_y": "t"},
            ).validate()


class TestMqttGateAclControl:
    """Gate-level negative control: restricted principal denied before broker I/O."""

    def test_restricted_principal_denied_before_broker_io(self, monkeypatch):
        import asyncio
        import hashlib

        from local_home_devices_mcp.policy import OperationGate, Principal
        from local_home_devices_mcp.targeting import (
            BoundTarget,
            TargetNotAuthorized,
        )
        from tools.constants import TOOL_MANIFESTS

        class _StubResolver:
            async def resolve(self, selector, *, allowed_target_ids=None):
                target = BoundTarget(
                    target_id="dev_x",
                    address="192.168.1.100",
                    display_name="Test Device",
                    fingerprint=hashlib.sha256(b"dev_x").hexdigest()[:20],
                )
                if allowed_target_ids is not None and target.target_id not in allowed_target_ids:
                    raise TargetNotAuthorized(
                        f"target {target.target_id} is outside the authorized namespace"
                    )
                return target

            async def revalidate(self, target):
                return None

            async def readiness(self):
                return {}

        monkeypatch.setattr("tools.constants.ENABLE_WRITE_OPERATIONS", False)
        base = Settings.for_mock()
        gate = OperationGate(base, TOOL_MANIFESTS, target_resolver=_StubResolver())
        restricted = Principal(
            "reader",
            frozenset({"devices:read"}),
            "test",
            target_ids=frozenset({"dev_other"}),
        )
        io_attempted = False

        def fake_handler(**_kwargs):
            nonlocal io_attempted
            io_attempted = True
            return {"success": True}

        with pytest.raises(Exception) as excinfo:
            asyncio.run(
                gate.invoke_async(
                    "iot_mqtt_get_state",
                    fake_handler,
                    {"target_id": "dev_x", "timeout_seconds": 1},
                    restricted,
                )
            )
        assert io_attempted is False
        assert "not authorized" in str(excinfo.value).lower()


class TestMqttBuildCommandTopic:
    """Tests for MQTT topic builder."""

    def test_build_topic(self):
        """Should build correct MQTT topics."""
        result = _mqtt_build_command_topic("tasmota_12345", "Power")
        data = json.loads(result)

        assert data["success"] is True
        assert data["data"]["command_topic"] == "cmnd/tasmota_12345/Power"
        assert data["data"]["state_topic"] == "stat/tasmota_12345/Power"
        assert data["data"]["telemetry_topic"] == "tele/tasmota_12345/STATE"
        assert "ON" in data["data"]["example_payloads"]

    def test_build_topic_default_command(self):
        """Should default to Power command."""
        result = _mqtt_build_command_topic("tasmota_12345")
        data = json.loads(result)
        assert data["data"]["command"] == "Power"


class TestMqttGetStateErrors:
    """Error path tests for MQTT state retrieval."""

    def test_get_state_connect_exception(self, mapped_mqtt_topics):
        """Should handle MQTT connect exception."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_client.connect.side_effect = Exception("Broker unreachable")
            mock_get_client.return_value = mock_client
            result = _mqtt_get_state("dev_x", timeout_seconds=1)
            data = json.loads(result)
            assert data["success"] is False
            assert "Broker unreachable" in data["error"]["message"]

    def test_get_state_non_json_payload(self, mapped_mqtt_topics):
        """Should handle non-JSON payload gracefully."""
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()

            def capture_on_message(*args, **kwargs):
                if mock_client.on_message:
                    msg = MagicMock()
                    msg.topic = "tele/device_test/STATE"
                    msg.payload = b"ON"
                    mock_client.on_message(mock_client, None, msg)

            mock_client.loop_start.side_effect = capture_on_message
            mock_get_client.return_value = mock_client

            with patch("tools.iot_mqtt.time.sleep"):
                result = _mqtt_get_state("dev_x", timeout_seconds=1)
                data = json.loads(result)
                assert data["success"] is True
                assert data["data"]["state"] == "ON"


class TestMqttBoundContextPath:
    """The policy-bound target identity drives the topic mapping (2YUH)."""

    def _bound_context(self):
        from local_home_devices_mcp.policy import (
            InvocationContext,
            Principal,
            _current_context,
        )
        from local_home_devices_mcp.targeting import BoundTarget

        principal = Principal("reader", frozenset({"devices:read"}), "test")
        target = BoundTarget(
            target_id="dev_x",
            address="192.168.1.100",
            display_name="Test Device",
            fingerprint="a" * 20,
        )
        context = InvocationContext(
            principal=principal,
            request_id="req_test",
            deadline=_time.monotonic() + 30,
            settings=MAPPED_SETTINGS,
            operation_kind="read",
            target=target,
        )
        return _current_context, context

    def test_bound_context_uses_mapping_for_bound_target(self):
        """Presented argument is the bound address; mapping uses target_id."""
        var, context = self._bound_context()
        token = var.set(context)
        try:
            with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
                mock_client = MagicMock()

                def capture_on_message(*args, **kwargs):
                    if mock_client.on_message:
                        msg = MagicMock()
                        msg.topic = "tele/device_test/STATE"
                        msg.payload = b'{"POWER":"ON"}'
                        mock_client.on_message(mock_client, None, msg)

                mock_client.loop_start.side_effect = capture_on_message
                mock_get_client.return_value = mock_client
                with (
                    patch("tools.iot_mqtt.time.sleep"),
                    patch("tools.iot_discovery._resolve_ip") as mock_resolve,
                ):
                    # The compatibility wrapper rewrites target_id to the
                    # bound address; the adapter must still map dev_x.
                    result = _mqtt_get_state(context.target.address, timeout_seconds=1)
                    mock_resolve.assert_not_called()
            data = json.loads(result)
            assert data["success"] is True
            assert data["data"]["topic"] == "tele/device_test/STATE"
        finally:
            var.reset(token)

    def test_context_without_target_fails_closed(self):
        from local_home_devices_mcp.policy import (
            InvocationContext,
            Principal,
            _current_context,
        )

        principal = Principal("reader", frozenset({"devices:read"}), "test")
        context = InvocationContext(
            principal=principal,
            request_id="req_test",
            deadline=_time.monotonic() + 30,
            settings=MAPPED_SETTINGS,
            operation_kind="read",
            target=None,
        )
        token = _current_context.set(context)
        try:
            with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
                result = _mqtt_get_state("dev_x", timeout_seconds=1)
                data = json.loads(result)
                assert data["success"] is False
                assert data["error"]["code"] == "TARGET_NOT_BOUND"
                mock_get_client.assert_not_called()
        finally:
            _current_context.reset(token)


class TestMqttRegistrationWrappers:
    """Tests for MCP tool registration wrappers."""

    def test_registration_creates_three_tools(self, mock_mcp):
        register_iot_mqtt_tools(mock_mcp)
        assert "iot_mqtt_publish" in mock_mcp._tools
        assert "iot_mqtt_get_state" in mock_mcp._tools
        assert "iot_mqtt_build_command_topic" in mock_mcp._tools

    def test_iot_mqtt_publish_wrapper(self, mock_mcp):
        register_iot_mqtt_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_mqtt_publish")
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_result = MagicMock()
            mock_result.rc = 0
            mock_client.publish.return_value = mock_result
            mock_get_client.return_value = mock_client
            result = fn("cmnd/test/Power", "ON")
            data = json.loads(result)
            assert data["success"] is True

    def test_iot_mqtt_get_state_wrapper(self, mock_mcp, mapped_mqtt_topics):
        register_iot_mqtt_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_mqtt_get_state")
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()

            def capture_on_message(*args, **kwargs):
                if mock_client.on_message:
                    msg = MagicMock()
                    msg.topic = "tele/device_test/STATE"
                    msg.payload = b'{"POWER":"ON"}'
                    mock_client.on_message(mock_client, None, msg)

            mock_client.loop_start.side_effect = capture_on_message
            mock_get_client.return_value = mock_client
            with patch("tools.iot_mqtt.time.sleep"):
                result = fn("dev_x", timeout_seconds=1)
                data = json.loads(result)
                assert data["success"] is True

    def test_iot_mqtt_build_command_topic_wrapper(self, mock_mcp):
        register_iot_mqtt_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_mqtt_build_command_topic")
        result = fn("device_test")
        data = json.loads(result)
        assert data["success"] is True
        assert "command_topic" in data["data"]


class TestMqttWriteGuardDisabled:
    """Write guard: MQTT publish must return WRITE_DISABLED when ENABLE_WRITE_OPERATIONS=0."""

    def test_mqtt_publish_rejected_when_write_disabled(self, mock_mcp, monkeypatch):
        monkeypatch.setattr("tools.constants.ENABLE_WRITE_OPERATIONS", False)
        register_iot_mqtt_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_mqtt_publish")
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_get_client:
            mock_client = MagicMock()
            mock_get_client.return_value = mock_client
            result = fn("cmnd/test/Power", "ON")
            data = json.loads(result)
            assert data["success"] is False
            assert data["error"]["code"] == "WRITE_DISABLED"
            mock_client.connect.assert_not_called()


class TestBrokerCredentialSanitization:
    """Credential-bearing broker URLs never reach tool output (MQTT-URL finding)."""

    def test_publish_error_sanitizes_credential_bearing_broker(self, monkeypatch):
        monkeypatch.setattr("tools.iot_mqtt.MQTT_BROKER", "mqtt://broker:pumpPass123@10.0.0.5")
        monkeypatch.setattr("tools.iot_mqtt.MQTT_PORT", 1883)
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_client_factory:
            mock_client = MagicMock()
            mock_client.connect.side_effect = OSError(
                "Connection to mqtt://broker:pumpPass123@10.0.0.5:1883 refused"
            )
            mock_client_factory.return_value = mock_client

            result = _mqtt_publish("cmnd/x/Power", "ON")
            data = json.loads(result)

            assert data["success"] is False
            assert "pumpPass123" not in result
            assert "***@10.0.0.5:1883" in data["error"]["message"]

    def test_publish_success_sanitizes_broker_field(self, monkeypatch):
        monkeypatch.setattr("tools.iot_mqtt.MQTT_BROKER", "mqtt://broker:pumpPass123@10.0.0.5")
        monkeypatch.setattr("tools.iot_mqtt.MQTT_PORT", 1883)
        with patch("tools.iot_mqtt._get_mqtt_client") as mock_client_factory:
            mock_client = MagicMock()
            mock_client.publish.return_value = MagicMock(rc=0)
            mock_client_factory.return_value = mock_client

            result = _mqtt_publish("cmnd/x/Power", "ON")
            data = json.loads(result)

            assert data["success"] is True
            assert "pumpPass123" not in result
            assert data["data"]["broker"] == "mqtt://***@10.0.0.5:1883"
