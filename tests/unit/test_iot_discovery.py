"""
Unit tests for IoT MCP device discovery tools.

Tests the dynamic discovery system with nmap scanning and persistent cache.
"""

import json
import time
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest

from tools.http_session import DeviceConnectionError
from tools.iot_discovery import (
    _detect_device_type,
    _find_device_by_identifier,
    _get_cached_devices,
    _iot_check_device,
    _iot_discover_devices,
    _iot_find_device_by_name,
    _iot_list_devices,
    _is_cache_fresh,
    _load_cache,
    _probe_device_info,
    _resolve_ip,
    _save_cache,
    _scan_network,
    register_iot_discovery_tools,
)

pytestmark = pytest.mark.unit


def _http_session(mock_session_class, *, get_text=(), get_json=()):
    session = MagicMock()
    mock_session_class.return_value = session
    session.get_text.side_effect = list(get_text)
    session.get_json.side_effect = list(get_json)
    return session


class TestDetectDeviceType:
    """Tests for device type detection."""

    def test_detect_tasmota(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_text=[(404, ""), (404, ""), (200, '{"Status":{"Module":0}}')],
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "tasmota"

    def test_detect_openbk(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(mock_session_class, get_text=[(404, ""), (200, "<html>openbeken</html>")])
            result = _detect_device_type("192.168.1.101")
            assert result == "openbk"

    def test_detect_openbk_openshw(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_text=[(404, ""), (200, "<a>openshwprojects</a>")],
            )
            result = _detect_device_type("192.168.1.102")
            assert result == "openbk"

    def test_detect_unknown(self):
        with (
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
        ):
            _http_session(mock_session_class, get_text=[(404, "")] * 4)
            result = _detect_device_type("192.168.1.1")
            assert result is None

    def test_detect_timeout(self):
        with (
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
        ):
            _http_session(
                mock_session_class,
                get_text=[DeviceConnectionError("Timeout")] * 4,
            )
            result = _detect_device_type("192.168.1.200")
            assert result is None


class TestProbeDeviceInfo:
    """Tests for device info probing."""

    def test_probe_tasmota(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_json=[
                    {
                        "Status": {
                            "FriendlyName": ["TestDevice"],
                            "Version": "12.5.0",
                            "DeviceName": "TestDevice",
                            "Topic": "device_test",
                            "Module": 0,
                            "PowerOnState": 3,
                        }
                    },
                    {
                        "StatusSTS": {
                            "Wifi": {
                                "RSSI": -65,
                                "Mac": "AA:BB:CC:DD:EE:FF",
                                "SSId": "MyNetwork",
                            }
                        }
                    },
                ],
            )
            info = _probe_device_info("192.168.1.100", "tasmota")
            assert info["type"] == "tasmota"
            assert info["name"] == "TestDevice"
            assert info["version"] == "12.5.0"
            assert info["rssi"] == -65
            assert info["mac"] == "AA:BB:CC:DD:EE:FF"
            assert info["ip"] == "192.168.1.100"

    def test_probe_tasmota_no_wifi_data(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_json=[
                    {
                        "Status": {
                            "FriendlyName": ["TestDevice"],
                            "Version": "12.5.0",
                        }
                    },
                    DeviceConnectionError("not available"),
                ],
            )
            info = _probe_device_info("192.168.1.100", "tasmota")
            assert info["ip"] == "192.168.1.100"

    def test_probe_openbk(self):
        body = """
            <html><head><title>My Light</title></head>
            <body>
            <h5>Wifi RSSI: Good (-55dBm)</h5>
            <h5>Device MAC: 18:DE:50:34:F6:5F</h5>
            version 1.17.273
            </body></html>
            """
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_text=[(200, body)],
            )
            info = _probe_device_info("192.168.1.101", "openbk")
            assert info["type"] == "openbk"
            assert info["name"] == "My Light"
            assert info["rssi"] == -55
            assert info["mac"] == "18:DE:50:34:F6:5F"
            assert info["ip"] == "192.168.1.101"

    def test_probe_unreachable(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_json=[DeviceConnectionError("Connection refused")],
            )
            info = _probe_device_info("192.168.1.200", "tasmota")
            assert info["reachable"] is False
            assert info["type"] == "tasmota"
            assert info["ip"] == "192.168.1.200"


class TestScanNetwork:
    """Tests for nmap network scanning."""

    def test_scan_finds_hosts(self):
        mock_output = """
        Host: 192.168.1.1 ()\tStatus: Up
        Host: 192.168.1.100 ()\tStatus: Up
        """
        with patch("tools.iot_discovery.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=mock_output, stderr="")
            result = _scan_network("192.168.1.0/24")
            assert "192.168.1.1" in result
            assert "192.168.1.100" in result

    def test_scan_no_hosts(self):
        with patch("tools.iot_discovery.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="")
            result = _scan_network("10.0.0.0/24")
            assert result == []

    def test_scan_nmap_not_installed(self):
        with (
            patch(
                "tools.iot_discovery.subprocess.run",
                side_effect=FileNotFoundError("nmap"),
            ),
            pytest.raises(RuntimeError, match="nmap is not installed"),
        ):
            _scan_network("192.168.1.0/24")

    def test_scan_timeout(self):
        import subprocess

        with (
            patch(
                "tools.iot_discovery.subprocess.run",
                side_effect=subprocess.TimeoutExpired("nmap", 120),
            ),
            pytest.raises(RuntimeError, match="timed out"),
        ):
            _scan_network("192.168.1.0/24")


class TestCacheOperations:
    """Tests for device cache read/write."""

    def test_load_empty_cache(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        result = _load_cache()
        assert result["devices"] == []
        assert result["last_scan"] is None

    def test_save_and_load_cache(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        devices = [
            {
                "ip": "192.168.1.100",
                "type": "tasmota",
                "name": "Light1",
                "reachable": True,
            },
        ]
        _save_cache(devices)
        loaded = _load_cache()
        assert loaded["device_count"] == 1
        assert len(loaded["devices"]) == 1
        assert loaded["last_scan"] is not None

    def test_get_cached_devices(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([{"ip": "192.168.1.100", "name": "Test"}])
        result = _get_cached_devices()
        assert len(result) == 1
        assert result[0]["name"] == "Test"

    def test_load_corrupted_cache(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        fake_cache.write_text("not json {{ broken")
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        result = _load_cache()
        assert result["devices"] == []

    def test_is_cache_fresh(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([{"ip": "192.168.1.100", "name": "Test"}])
        assert _is_cache_fresh() is True

    def test_is_cache_stale(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        # Write cache with old timestamp
        old_time = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))
        import json as _json

        fake_cache.write_text(
            _json.dumps(
                {
                    "version": 1,
                    "last_scan": old_time,
                    "device_count": 1,
                    "devices": [],
                }
            )
        )
        assert _is_cache_fresh() is False


class TestNameResolution:
    """Tests for resolving device identifiers."""

    def test_resolve_ip_address(self):
        assert _resolve_ip("192.168.1.100") == "192.168.1.100"

    def test_resolve_by_exact_name(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache(
            [
                {
                    "ip": "192.168.1.100",
                    "name": "Light_Bathroom_1",
                    "type": "tasmota",
                }
            ]
        )
        assert _resolve_ip("Light_Bathroom_1") == "192.168.1.100"

    def test_resolve_by_partial_name(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache(
            [
                {
                    "ip": "192.168.1.100",
                    "name": "Light_Bathroom_1",
                    "type": "tasmota",
                }
            ]
        )
        assert _resolve_ip("Bathroom") == "192.168.1.100"

    def test_resolve_not_found(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([])
        assert _resolve_ip("UnknownDevice") is None

    def test_find_device_by_identifier_ip(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([{"ip": "192.168.1.100", "name": "Light1", "type": "tasmota"}])
        result = _find_device_by_identifier("192.168.1.100")
        assert result["name"] == "Light1"


class TestDiscoveryToolImpls:
    """Tests for MCP discovery tool internal implementations."""

    def test_iot_discover_devices_success(self):
        with (
            patch(
                "tools.iot_discovery._scan_network",
                return_value=["192.168.1.100", "192.168.1.101"],
            ),
            patch("tools.iot_discovery._detect_device_type") as mock_detect,
            patch("tools.iot_discovery._probe_device_info") as mock_probe,
            patch("tools.iot_discovery._save_cache") as mock_save,
        ):
            mock_detect.side_effect = ["tasmota", "openbk"]
            mock_probe.side_effect = [
                {
                    "ip": "192.168.1.100",
                    "type": "tasmota",
                    "name": "Dev1",
                    "reachable": True,
                },
                {
                    "ip": "192.168.1.101",
                    "type": "openbk",
                    "name": "Dev2",
                    "reachable": True,
                },
            ]
            result = _iot_discover_devices("192.168.1.0/24")
            data = json.loads(result)
            assert data["success"] is True
            assert data["data"]["total_found"] == 2
            assert mock_save.called

    def test_iot_discover_no_alive_hosts(self):
        with patch("tools.iot_discovery._scan_network", return_value=[]):
            result = _iot_discover_devices("10.0.0.0/24")
            data = json.loads(result)
            assert data["success"] is True
            assert data["data"]["total_found"] == 0

    def test_iot_list_devices_empty_cache(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        result = _iot_list_devices()
        data = json.loads(result)
        assert data["data"]["device_count"] == 0
        assert "suggestion" in data["data"]

    def test_iot_list_devices_with_cache(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache(
            [
                {
                    "ip": "192.168.1.100",
                    "name": "Light1",
                    "type": "tasmota",
                    "reachable": True,
                }
            ]
        )
        result = _iot_list_devices()
        data = json.loads(result)
        assert data["data"]["device_count"] == 1
        assert data["data"]["cached"] is True
        assert "cache_fresh" in data["data"]
        assert data["data"]["devices"][0]["current_reachability"] == "UNKNOWN"
        assert "reachable" not in data["data"]["devices"][0]

    def test_stale_discovery_reports_historical_not_live_reachability(self, tmp_path, monkeypatch):
        """Months-old reachable/RSSI values must never impersonate live probes."""
        old_time = "2026-07-27T21:43:45Z"
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        fake_cache.write_text(
            json.dumps(
                {
                    "version": 1,
                    "last_scan": old_time,
                    "devices": [
                        {
                            "ip": "192.168.1.100",
                            "name": "offline-openbk",
                            "type": "openbk",
                            "reachable": True,
                            "rssi": -84,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with patch("tools.iot_discovery._DeviceHttpSession") as network:
            result = json.loads(_iot_list_devices())["data"]
        network.assert_not_called()
        row = result["devices"][0]
        assert result["cache_fresh"] is False
        assert result["last_scan"] == old_time
        assert row["last_discovery_scan_at"] == old_time
        assert row["cache_freshness"] == "STALE"
        assert row["cache_age_seconds"] >= 3600
        assert row["last_known_reachable"] is True
        assert row["last_known_rssi"] == -84
        assert row["current_reachability"] == "UNKNOWN"
        assert row["current_probe_at"] is None
        assert row["observation_source"] == "discovery_cache"
        assert "reachable" not in row
        assert "rssi" not in row

    def test_future_cache_timestamp_never_reports_fresh_or_reachable(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        future_time = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
        fake_cache.write_text(
            json.dumps(
                {
                    "version": 1,
                    "last_scan": future_time,
                    "devices": [{"ip": "192.0.2.10", "name": "future-test", "reachable": True}],
                }
            ),
            encoding="utf-8",
        )
        with patch("tools.iot_discovery._DeviceHttpSession") as network:
            result = json.loads(_iot_list_devices())["data"]
        network.assert_not_called()
        assert _is_cache_fresh() is False
        assert result["cache_fresh"] is False
        row = result["devices"][0]
        assert row["cache_freshness"] == "UNKNOWN"
        assert row["cache_age_seconds"] is None
        assert row["current_reachability"] == "UNKNOWN"
        assert row["last_known_reachable"] is True

    def test_iot_check_device_found(self):
        with (
            patch(
                "tools.iot_discovery._detect_device_type",
                return_value="tasmota",
            ),
            patch("tools.iot_discovery._probe_device_info") as mock_probe,
        ):
            mock_probe.return_value = {
                "ip": "192.168.1.100",
                "type": "tasmota",
                "name": "Test",
                "reachable": True,
            }
            result = _iot_check_device("192.168.1.100")
            data = json.loads(result)
            assert data["success"] is True
            assert data["data"]["is_iot_device"] is True

    def test_iot_check_device_not_found(self):
        with patch("tools.iot_discovery._detect_device_type", return_value=None):
            result = _iot_check_device("192.168.1.1")
            data = json.loads(result)
            assert data["success"] is True
            assert data["data"]["is_iot_device"] is False

    def test_iot_find_device_by_name_found(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache(
            [
                {
                    "ip": "192.168.1.100",
                    "name": "Light_Bathroom",
                    "type": "tasmota",
                }
            ]
        )
        result = _iot_find_device_by_name("Bathroom")
        data = json.loads(result)
        assert data["success"] is True
        assert data["data"]["device"]["ip"] == "192.168.1.100"
        assert data["data"]["device"]["current_reachability"] == "UNKNOWN"
        assert "reachable" not in data["data"]["device"]

    def test_find_by_name_preserves_historical_provenance(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([{"ip": "192.168.1.100", "name": "Light_Bathroom", "reachable": True}])
        with patch("tools.iot_discovery._DeviceHttpSession") as network:
            found = json.loads(_iot_find_device_by_name("Bathroom"))["data"]
        network.assert_not_called()
        assert found["device"]["last_known_reachable"] is True
        assert found["device"]["current_reachability"] == "UNKNOWN"
        assert found["device"]["current_probe_at"] is None
        assert "reachable" not in found["device"]

    def test_iot_find_device_by_name_not_found(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([])
        result = _iot_find_device_by_name("Unknown")
        data = json.loads(result)
        assert data["success"] is False
        assert "not found" in data["error"]["message"]


class TestCacheEdgeCases:
    """Edge case tests for cache freshness checks."""

    def test_cache_fresh_null_timestamp(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        import json as _json

        fake_cache.write_text(_json.dumps({"version": 1, "last_scan": None, "devices": []}))
        assert _is_cache_fresh() is False

    def test_cache_fresh_invalid_timestamp(self, tmp_path, monkeypatch):
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        import json as _json

        fake_cache.write_text(_json.dumps({"version": 1, "last_scan": "not-a-date", "devices": []}))
        assert _is_cache_fresh() is False


class TestProbeDeviceInfoErrors:
    """Error path tests for device info probing."""

    def test_probe_tasmota_wifi_exception(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_json=[
                    {
                        "Status": {
                            "FriendlyName": ["TestDevice"],
                            "Version": "12.5.0",
                        }
                    },
                    DeviceConnectionError("WiFi timeout"),
                ],
            )
            info = _probe_device_info("192.168.1.100", "tasmota")
            assert info["ip"] == "192.168.1.100"
            assert info["reachable"] is True

    def test_probe_openbk_outer_exception(self):
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            _http_session(
                mock_session_class,
                get_text=[DeviceConnectionError("Connection refused")],
            )
            info = _probe_device_info("192.168.1.101", "openbk")
            assert info["reachable"] is False


class TestScanNetworkErrors:
    """Error path tests for nmap scanning."""

    def test_scan_generic_exception(self):
        with (
            patch(
                "tools.iot_discovery.subprocess.run",
                side_effect=OSError("Permission denied"),
            ),
            pytest.raises(RuntimeError, match="nmap scan failed"),
        ):
            _scan_network("192.168.1.0/24")


class TestDiscoverErrors:
    """Error path tests for the discover tool internal implementation."""

    def test_discover_default_network_range(self):
        with patch("tools.iot_discovery._scan_network", return_value=[]) as mock_scan:
            result = _iot_discover_devices(None)
            data = json.loads(result)
            assert data["success"] is True
            assert mock_scan.called

    def test_discover_runtime_error(self):
        with patch(
            "tools.iot_discovery._scan_network",
            side_effect=RuntimeError("nmap is not installed"),
        ):
            result = _iot_discover_devices("192.168.1.0/24")
            data = json.loads(result)
            assert data["success"] is False
            assert "nmap is not installed" in data["error"]["message"]

    def test_discover_generic_exception(self):
        with patch(
            "tools.iot_discovery._scan_network",
            side_effect=ValueError("unexpected error"),
        ):
            result = _iot_discover_devices("192.168.1.0/24")
            data = json.loads(result)
            assert data["success"] is False
            assert "Discovery failed" in data["error"]["message"]


class TestListDevicesErrors:
    """Error path for list devices."""

    def test_list_devices_exception(self):
        with patch(
            "tools.iot_discovery._load_cache",
            side_effect=OSError("disk full"),
        ):
            result = _iot_list_devices()
            data = json.loads(result)
            assert data["success"] is False
            assert "disk full" in data["error"]["message"]


class TestCheckDeviceErrors:
    """Error path for check device."""

    def test_check_device_exception(self):
        with patch(
            "tools.iot_discovery._detect_device_type",
            side_effect=ValueError("bad input"),
        ):
            result = _iot_check_device("192.168.1.100")
            data = json.loads(result)
            assert data["success"] is False
            assert "bad input" in data["error"]["message"]


class TestFindDeviceByNameErrors:
    """Error path for find device by name."""

    def test_find_device_by_name_exception(self):
        with patch(
            "tools.iot_discovery._find_device_by_identifier",
            side_effect=RuntimeError("cache corrupted"),
        ):
            result = _iot_find_device_by_name("test")
            data = json.loads(result)
            assert data["success"] is False
            assert "cache corrupted" in data["error"]["message"]


class TestDetectDeviceTypeTuya:
    """Tests for Tuya device detection via TCP port probing."""

    def test_detect_tuya_port_6668_open(self):
        """Return 'tuya' when TCP port 6668 is reachable."""
        with (
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe"),
        ):
            _http_session(
                mock_session_class,
                get_text=[DeviceConnectionError("Connection refused")] * 3,
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "tuya"

    def test_detect_tuya_port_6667_open(self):
        """Return 'tuya' when port 6668 is closed but 6667 is open."""
        with (
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
            patch(
                "tools.iot_discovery.DirectHttpSocket.connect_probe",
                side_effect=[OSError("closed"), None],
            ),
        ):
            _http_session(
                mock_session_class,
                get_text=[DeviceConnectionError("Connection refused")] * 3,
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "tuya"

    def test_detect_tuya_socket_exception_handled(self):
        """Socket exceptions during Tuya probing are silently caught."""
        with (
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
        ):
            _http_session(
                mock_session_class,
                get_text=[DeviceConnectionError("Connection refused")] * 4,
            )
            result = _detect_device_type("192.168.1.100")
            assert result is None


class TestDetectDeviceTypeOpenHASP:
    """Tests for OpenHASP panel detection via config.json."""

    def test_detect_openhasp_config(self):
        """Return 'openhasp' when config.json contains 'hasp' key."""
        with (
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
        ):
            _http_session(
                mock_session_class,
                get_text=[
                    (404, ""),
                    (404, ""),
                    (404, ""),
                    (200, json.dumps({"hasp": {"version": "0.7.0"}})),
                ],
            )

            result = _detect_device_type("192.168.1.100")
            assert result == "openhasp"

    def test_detect_openhasp_json_error(self):
        """OpenHASP probe handles JSON decode error gracefully."""
        with (
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
        ):
            _http_session(
                mock_session_class,
                get_text=[(404, ""), (404, ""), (404, ""), (200, "bad json")],
            )

            result = _detect_device_type("192.168.1.100")
            assert result is None


class TestCacheFormatErrors:
    """Tests for cache loading with unexpected data formats."""

    def test_load_cache_returns_list_not_dict(self, tmp_path, monkeypatch):
        """Cache file is valid JSON but a list instead of a dict."""
        fake_cache = tmp_path / "discovered_devices.json"
        fake_cache.write_text('[{"ip": "192.168.1.1"}]')
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        result = _load_cache()
        assert result == {"devices": [], "last_scan": None, "version": 1}

    def test_get_cached_devices_not_a_list(self):
        """Cached devices value is not a list."""
        with patch("tools.iot_discovery._load_cache") as mock_load:
            mock_load.return_value = {
                "devices": "not_a_list",
                "last_scan": None,
                "version": 1,
            }
            result = _get_cached_devices()
            assert result == []


class TestProbeDeviceInfoTuya:
    """Tests for Tuya device info probing."""

    def test_probe_tuya_found_in_cache(self):
        """Tuya probe matches device in local cache."""
        entry = {"device_id": "bf5397fdf", "name": "MyVacuum", "version": "3.3"}
        with patch("tools.iot_tuya._find_tuya_in_cache", return_value=entry):
            info = _probe_device_info("192.168.1.100", "tuya")
            assert info["reachable"] is True
            assert info["type"] == "tuya"
            assert info["name"] == "MyVacuum"
            assert info["device_id"] == "bf5397fdf"
            assert info["version"] == "protocol 3.3"

    def test_probe_tuya_no_cache(self):
        """Tuya probe with empty Tuya device cache."""
        with (
            patch("tools.iot_tuya._find_tuya_in_cache", return_value=None),
            patch("tools.iot_tuya._load_tuya_devices", return_value={"devices": {}}),
        ):
            info = _probe_device_info("192.168.1.100", "tuya")
            assert info["reachable"] is True
            assert info["type"] == "tuya"
            assert info["name"] == "Tuya_Device"
            assert info["requires_registration"] is True

    def test_probe_tuya_exception(self):
        """Tuya probe handles exception from Tuya imports gracefully."""
        with patch(
            "tools.iot_tuya._find_tuya_in_cache",
            side_effect=RuntimeError("Import failed"),
        ):
            info = _probe_device_info("192.168.1.100", "tuya")
            assert info["reachable"] is True
            assert info["type"] == "tuya"
            assert info["name"] == "Tuya_Device"
            assert info["requires_registration"] is True


class TestProbeDeviceInfoOpenHASP:
    """Tests for OpenHASP panel info probing."""

    def test_probe_openhasp_with_config(self):
        """Probe OpenHASP panel with valid configuration."""
        mock_client = MagicMock()
        mock_client.get_json.return_value = {
            "mqtt": {"name": "Panel1"},
            "hasp": {"version": "0.7.0"},
            "gui": {"bckl": 128},
        }
        mock_client.count_objects.return_value = 5
        with patch(
            "tools.openhasp.http_client.OpenHASPHTTPClient",
            return_value=mock_client,
        ):
            info = _probe_device_info("192.168.1.100", "openhasp")
            assert info["reachable"] is True
            assert info["type"] == "openhasp"
            assert info["name"] == "Panel1"
            assert info["version"] == "0.7.0"
            assert info["bckl"] == 128
            assert info["objects_count"] == 5

    def test_probe_openhasp_no_config(self):
        """OpenHASP probe returns default name when config is None."""
        mock_client = MagicMock()
        mock_client.get_json.return_value = None
        with patch(
            "tools.openhasp.http_client.OpenHASPHTTPClient",
            return_value=mock_client,
        ):
            info = _probe_device_info("192.168.1.100", "openhasp")
            assert info["reachable"] is True
            assert info["type"] == "openhasp"
            assert info["name"] == "OpenHASP"

    def test_probe_openhasp_exception(self):
        """OpenHASP probe handles client error gracefully."""
        with patch(
            "tools.openhasp.http_client.OpenHASPHTTPClient",
            side_effect=ImportError("No module"),
        ):
            info = _probe_device_info("192.168.1.100", "openhasp")
            assert info["reachable"] is True
            assert info["type"] == "openhasp"
            assert info["name"] == "OpenHASP"


class TestDetectDeviceTypeOpenBK:
    """Tests for _detect_device_type probe order: OpenBK /api/info -> /index -> Tasmota /cm.

    OpenBK devices can also respond to Tasmota's /cm?cmnd=Status endpoint
    (compatibility layer), so OpenBK-specific probes MUST run first to avoid
    misidentification.
    """

    def test_detect_openbk_via_api_info(self):
        """Probe 1: /api/info returns 200 JSON with 'build' key -> 'openbk'."""
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            session = _http_session(
                mock_session_class,
                get_text=[(200, json.dumps({"build": "1.17.306", "version": "1.0"}))],
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "openbk"
            assert session.get_text.call_count == 1
            assert session.get_text.call_args.args == ("/api/info",)

    def test_detect_openbk_via_index_html(self):
        """Probe 2: /api/info 404, /index HTML contains 'OpenBeken' -> 'openbk'."""
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            session = _http_session(
                mock_session_class,
                get_text=[(404, ""), (200, "<html><body>OpenBeken Device</body></html>")],
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "openbk"
            assert session.get_text.call_count == 2

    def test_detect_tasmota_with_probe_order(self):
        """Probe 3: /api/info and /index fail, /cm?cmnd=Status succeeds -> 'tasmota'."""
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            session = _http_session(
                mock_session_class,
                get_text=[(404, ""), (404, ""), (200, '{"Status":{"Module":0}}')],
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "tasmota"
            assert session.get_text.call_count == 3

    def test_detect_unknown_device(self):
        """All 6 probes fail -> returns None."""
        with (
            patch("tools.iot_discovery.DirectHttpSocket.connect_probe", side_effect=OSError),
            patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class,
        ):
            session = _http_session(
                mock_session_class,
                get_text=[
                    (404, ""),
                    (200, "<html>Regular page</html>"),
                    (200, "not tasmota"),
                    (200, "not JSON"),
                ],
            )

            result = _detect_device_type("192.168.1.100")
            assert result is None
            assert session.get_text.call_count == 4

    def test_detect_openbk_probe_order(self):
        """OpenBK /api/info runs before Tasmota /cm, winning when both could match."""
        with patch("tools.iot_discovery._DeviceHttpSession") as mock_session_class:
            session = _http_session(
                mock_session_class,
                get_text=[(200, json.dumps({"build": "1.17.306"}))],
            )
            result = _detect_device_type("192.168.1.100")
            assert result == "openbk"
            assert session.get_text.call_count == 1
            assert session.get_text.call_args.args == ("/api/info",)


class TestDiscoveryRegistrationWrappers:
    """Tests for MCP tool registration wrappers."""

    def test_registration_creates_four_tools(self, mock_mcp):
        register_iot_discovery_tools(mock_mcp)
        assert "iot_discover_devices" in mock_mcp._tools
        assert "iot_list_devices" in mock_mcp._tools
        assert "iot_check_device" in mock_mcp._tools
        assert "iot_find_device_by_name" in mock_mcp._tools

    def test_iot_discover_devices_wrapper(self, mock_mcp):
        register_iot_discovery_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_discover_devices")
        with (
            patch("tools.iot_discovery._scan_network", return_value=[]),
            patch("tools.iot_discovery._save_cache"),
        ):
            result = fn()
            data = json.loads(result)
            assert data["success"] is True

    def test_iot_list_devices_wrapper(self, mock_mcp, tmp_path, monkeypatch):
        register_iot_discovery_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_list_devices")
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        result = fn()
        data = json.loads(result)
        assert data["success"] is True

    def test_iot_check_device_wrapper(self, mock_mcp):
        register_iot_discovery_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_check_device")
        with patch("tools.iot_discovery._detect_device_type", return_value=None):
            result = fn("192.168.1.1")
            data = json.loads(result)
            assert data["success"] is True

    def test_iot_find_device_by_name_wrapper(self, mock_mcp, tmp_path, monkeypatch):
        register_iot_discovery_tools(mock_mcp)
        fn = mock_mcp.get_tool("iot_find_device_by_name")
        fake_cache = tmp_path / "discovered_devices.json"
        monkeypatch.setattr("tools.iot_discovery.CACHE_FILE", str(fake_cache))
        _save_cache([{"ip": "192.168.1.100", "name": "TestLight", "type": "tasmota"}])
        result = fn("TestLight")
        data = json.loads(result)
        assert data["success"] is True


class TestInventoryProjection:
    """Inventory tools project through the principal target ACL (XoYux)."""

    DEVICES: ClassVar[list[dict[str, str]]] = [
        {
            "ip": "192.168.1.100",
            "name": "Tasmota_Test",
            "type": "tasmota",
            "mac": "AA:BB:CC:DD:EE:FF",
        },
        {
            "ip": "192.168.1.101",
            "name": "OpenBK_Test",
            "type": "openbk",
            "mac": "AA:BB:CC:DD:EE:02",
        },
        {
            "ip": "192.168.1.102",
            "name": "Secret_Panel",
            "type": "openhasp",
            "mac": "AA:BB:CC:DD:EE:03",
        },
    ]

    def _bound_context(self, target_ids, scopes=frozenset({"devices:read"})):
        import time as _time
        from dataclasses import replace as dc_replace

        from local_home_devices_mcp.config import Settings
        from local_home_devices_mcp.policy import (
            InvocationContext,
            Principal,
            _current_context,
        )

        principal = Principal("inv", scopes, "test", target_ids=frozenset(target_ids))
        context = InvocationContext(
            principal=principal,
            request_id="req_inv",
            deadline=_time.monotonic() + 30,
            settings=dc_replace(Settings.for_mock()),
            operation_kind="read",
            target=None,
        )
        return _current_context, context

    def _cache(self):
        return {
            "version": 1,
            "last_scan": "2026-01-01T00:00:00Z",
            "devices": [dict(d) for d in self.DEVICES],
        }

    def test_unrestricted_caller_sees_full_inventory(self):
        with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
            data = json.loads(_iot_list_devices())
        assert data["success"] is True
        assert data["data"]["device_count"] == 3
        assert data["data"]["principal_projected"] is False

    def test_restricted_caller_by_name_sees_projected_inventory(self):
        var, context = self._bound_context(target_ids=["Tasmota_Test"])
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                data = json.loads(_iot_list_devices())
            assert data["success"] is True
            assert data["data"]["device_count"] == 1
            assert data["data"]["principal_projected"] is True
            names = [d["name"] for d in data["data"]["devices"]]
            assert names == ["Tasmota_Test"]
            assert "Secret_Panel" not in str(data)
        finally:
            var.reset(token)

    def test_restricted_caller_by_generated_target_id(self):
        from local_home_devices_mcp.targeting import target_id_for

        allowed_id = target_id_for(self.DEVICES[1])
        var, context = self._bound_context(target_ids=[allowed_id])
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                data = json.loads(_iot_list_devices())
            assert data["data"]["device_count"] == 1
            assert data["data"]["devices"][0]["name"] == "OpenBK_Test"
        finally:
            var.reset(token)

    def test_restricted_empty_projection_reports_zero(self):
        var, context = self._bound_context(target_ids=["Unrelated_Device"])
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                data = json.loads(_iot_list_devices())
            assert data["data"]["device_count"] == 0
            assert data["data"]["devices"] == []
            assert data["data"]["principal_projected"] is True
        finally:
            var.reset(token)

    def test_find_by_name_hidden_record_is_identical_to_absent(self):
        var, context = self._bound_context(target_ids=["Tasmota_Test"])
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                hidden = json.loads(_iot_find_device_by_name("Secret_Panel"))
                absent = json.loads(_iot_find_device_by_name("Totally_Missing"))
            # Same code and shape; the only difference is the caller-supplied
            # search term echoed back - never the hidden record's metadata.
            assert hidden["error"]["code"] == absent["error"]["code"] == "NAME_NOT_RESOLVED"
            assert hidden["success"] == absent["success"] is False
            for key in ("retryable", "suggestion"):
                assert hidden["error"][key] == absent["error"][key]
            assert "192.168.1.102" not in json.dumps(hidden)
            assert "openhasp" not in json.dumps(hidden)
        finally:
            var.reset(token)

    def test_find_by_name_authorized_record_found(self):
        var, context = self._bound_context(target_ids=["Tasmota_Test"])
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                data = json.loads(_iot_find_device_by_name("Tasmota_Test"))
            assert data["success"] is True
            assert data["data"]["device"]["name"] == "Tasmota_Test"
        finally:
            var.reset(token)

    def test_admin_scope_sees_full_inventory(self):
        var, context = self._bound_context(
            target_ids=["Tasmota_Test"], scopes=frozenset({"devices:admin"})
        )
        token = var.set(context)
        try:
            with patch("tools.iot_discovery._load_cache", return_value=self._cache()):
                data = json.loads(_iot_list_devices())
            assert data["data"]["device_count"] == 3
            assert data["data"]["principal_projected"] is False
        finally:
            var.reset(token)


class TestTuyaCloudProjection:
    """Cloud inventory rows are link-filtered for restricted principals (XoYux)."""

    def test_restricted_caller_sees_only_linked_cloud_rows(self):
        from tools.iot_tuya import _tuya_cloud_list

        local_cache = {
            "version": 1,
            "last_scan": "2026-01-01T00:00:00Z",
            "devices": [
                {
                    "ip": "192.168.1.100",
                    "name": "Tasmota_Test",
                    "type": "tasmota",
                    "device_id": "linked_device_id",
                },
                {
                    "ip": "192.168.1.101",
                    "name": "OpenBK_Test",
                    "type": "openbk",
                    "mac": "AA:BB:CC:DD:EE:02",
                },
            ],
        }
        cloud_devices = [
            {"id": "linked_device_id", "name": "Tasmota_Test"},
            {"id": "unlinked_device_id", "name": "Other_Place"},
        ]

        class _FakeCloud:
            def getdevices(self):
                return [dict(d) for d in cloud_devices]

            def getconnectstatus(self, did):
                return False

        import time as _time
        from dataclasses import replace as dc_replace

        from local_home_devices_mcp.config import Settings
        from local_home_devices_mcp.policy import (
            InvocationContext,
            Principal,
            _current_context,
        )

        principal = Principal(
            "inv", frozenset({"tuya:read"}), "test", target_ids=frozenset(["Tasmota_Test"])
        )
        context = InvocationContext(
            principal=principal,
            request_id="req_tuya",
            deadline=_time.monotonic() + 30,
            settings=dc_replace(Settings.for_mock()),
            operation_kind="read",
            target=None,
        )
        token = _current_context.set(context)
        try:
            with (
                patch("tools.iot_tuya.TUYA_ACCESS_ID", "id"),
                patch("tools.iot_tuya.TUYA_ACCESS_SECRET", "secret"),
                patch("tools.iot_tuya._get_tuya_cloud", return_value=_FakeCloud()),
                patch("tools.iot_tuya._load_tuya_devices", return_value={"devices": {}}),
                patch("tools.iot_discovery._load_cache", return_value=local_cache),
            ):
                data = json.loads(_tuya_cloud_list())
            assert data["success"] is True
            ids = [d["device_id"] for d in data["data"]["devices"]]
            assert ids == ["linked_device_id"]
            assert data["data"]["devices_found"] == 1
        finally:
            _current_context.reset(token)
