# mypy: disable-error-code="untyped-decorator"
"""
IoT Device Discovery Tools

Fully dynamic discovery using nmap network scanning.
Discovered devices are cached in /app/data/discovered_devices.json.
If the cache is empty, listing tools suggest running discovery first.
"""

import calendar
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from typing import Any

from tools.constants import (
    DEFAULT_NETWORK_RANGE,
    _error_response_extended,
    _success_response,
    get_logger,
    increment_tool_count,
    inject_tool_risk_prefix,
    start_tool_context,
)
from tools.device_http_socket import DirectHttpSocket
from tools.device_http_transport import DeviceConnectionError, _DeviceHttpSession
from tools.validators import validate_cidr

# =============================================================================
# CACHE CONFIGURATION
# =============================================================================

DATA_DIR = os.getenv("IOT_DATA_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)
CACHE_FILE = os.path.join(DATA_DIR, "discovered_devices.json")
CACHE_TTL_SECONDS = 3600  # 1 hour
_cache_lock = threading.Lock()

__all__ = [
    "_detect_device_type",
    "_find_device_by_identifier",
    "_get_cached_devices",
    "_load_cache",
    "_probe_device_info",
    "_resolve_ip",
    "_save_cache",
    "_scan_network",
    "register_iot_discovery_tools",
]


def _ensure_data_dir() -> None:
    """Create the cache file's parent directory if it does not exist."""
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)


def _principal_target_allowlist() -> frozenset[str] | None:
    """Return the caller's authorized selector set, or None when unrestricted.

    Review thread PRRT_kwDOSSqfeM6XoYux: inventory tools are non-target-bound
    by classification, so they must project their results through the
    principal's target ACL themselves. Unrestricted claims (absent
    target_ids) and the devices:admin scope see the full inventory.
    """
    from local_home_devices_mcp.policy import current_context
    from local_home_devices_mcp.targeting import normalize_selector

    context = current_context()
    if context is None:
        return None
    principal = context.principal
    if principal.target_ids is None or "devices:admin" in principal.scopes:
        return None
    allowed: set[str] = set()
    for item in principal.target_ids:
        try:
            allowed.add(normalize_selector(str(item)))
        except Exception:
            continue
    return frozenset(allowed)


def _record_matches_allowlist(record: Mapping[str, Any], allowed: frozenset[str]) -> bool:
    """Match a discovery record against the authorized selector set.

    Exact matching only: generated stable target ids and normalized record
    names are compared casefold-exact; no partial matching authorizes a
    record into the visible projection.
    """
    from local_home_devices_mcp.targeting import target_id_for

    try:
        if target_id_for(record) in allowed:
            return True
    except Exception:
        # Unidentifiable records never enter a restricted projection.
        return False
    name = str(record.get("name", "")).strip()
    if name:
        try:
            from local_home_devices_mcp.targeting import normalize_selector as _ns

            if _ns(name) in allowed:
                return True
        except Exception:
            return False
    return False


def _project_devices(devices: list[Mapping[str, Any]]) -> tuple[list[Mapping[str, Any]], bool]:
    """Project cached records to the caller's authorized namespace.

    Returns (visible records, restricted) — restricted is False when the
    caller is unrestricted (no invocation context, absent target_ids claim,
    or devices:admin scope).
    """
    allowed = _principal_target_allowlist()
    if allowed is None:
        return devices, False
    visible = [record for record in devices if _record_matches_allowlist(record, allowed)]
    return visible, True


def _load_cache() -> dict[str, Any]:
    """Load discovered devices from cache file.

    Returns:
        Dictionary with devices list, last_scan timestamp and version.
        Returns empty structure if cache does not exist or is corrupted.
    """
    with _cache_lock:
        _ensure_data_dir()
        if not os.path.exists(CACHE_FILE):
            return {"devices": [], "last_scan": None, "version": 1}
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                result: Any = json.load(f)
                if not isinstance(result, dict):
                    return {"devices": [], "last_scan": None, "version": 1}
                return result
        except json.JSONDecodeError:
            return {"devices": [], "last_scan": None, "version": 1}
        except OSError:
            return {"devices": [], "last_scan": None, "version": 1}


def _save_cache(devices: list[dict[str, Any]]) -> None:
    """Save discovered devices to cache file.

    Args:
        devices: List of device dictionaries to persist.
    """
    with _cache_lock:
        _ensure_data_dir()
        cache = {
            "version": 1,
            "last_scan": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "device_count": len(devices),
            "devices": devices,
        }
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)


def _get_cached_devices() -> list[dict[str, Any]]:
    """Return list of cached devices."""
    cache = _load_cache()
    devices = cache.get("devices", [])
    if not isinstance(devices, list):
        return []
    return devices


def _cache_age_seconds(last_scan: str | None) -> int | None:
    """Return nonnegative cache age or UNKNOWN for malformed/future timestamps."""
    if not isinstance(last_scan, str):
        return None
    try:
        scan_time = calendar.timegm(time.strptime(last_scan, "%Y-%m-%dT%H:%M:%SZ"))
        age_seconds = time.time() - scan_time
        return int(age_seconds) if age_seconds >= 0 else None
    except (ValueError, OverflowError, TypeError):
        return None


def _is_cache_fresh() -> bool:
    """Check observed cache age, never treating future/invalid scan time as fresh."""
    last_scan = _load_cache().get("last_scan")
    age_seconds = _cache_age_seconds(last_scan)
    return age_seconds is not None and age_seconds < CACHE_TTL_SECONDS


def _project_cached_observation(device: dict[str, Any], last_scan: str | None) -> dict[str, Any]:
    """Separate historical discovery observations from current reachability.

    This helper performs no device I/O; even an hour-old discovery result
    cannot prove that a device remains online right now (#24/#25).
    """
    result = dict(device)
    age_seconds = _cache_age_seconds(last_scan)
    if age_seconds is None:
        freshness = "UNKNOWN"
    elif age_seconds < CACHE_TTL_SECONDS:
        freshness = "FRESH"
    else:
        freshness = "STALE"
    old_reachable = result.pop("reachable", None)
    old_rssi = result.pop("rssi", None)
    result.update(
        {
            "last_known_reachable": (old_reachable if isinstance(old_reachable, bool) else None),
            "last_known_rssi": old_rssi,
            "last_discovery_scan_at": last_scan,
            "cache_age_seconds": age_seconds,
            "cache_freshness": freshness,
            "current_reachability": "UNKNOWN",
            "current_probe_at": None,
            "observation_source": "discovery_cache",
        }
    )
    return result


def _find_device_by_identifier(identifier: str) -> dict[str, Any] | None:
    """Find a device by IP address or name (case-insensitive).

    Args:
        identifier: IP address or device name (or partial name).

    Returns:
        Device dictionary if found, None otherwise.
    """
    devices = _get_cached_devices()
    identifier_lower = identifier.lower().strip()

    # Exact IP match
    for device in devices:
        if device.get("ip") == identifier:
            return device

    # Exact name match (case-insensitive)
    for device in devices:
        name = (device.get("name") or "").lower().strip()
        if name == identifier_lower:
            return device

    # Partial name match (minimum 3 chars to avoid false positives)
    if len(identifier_lower) >= 3:
        for device in devices:
            name = (device.get("name") or "").lower().strip()
            if identifier_lower in name:
                return device

    return None


def _resolve_ip(identifier: str) -> str | None:
    """Resolve an identifier (IP or name) to an IP address using cache.

    Args:
        identifier: IP address or device name.

    Returns:
        IP address string if resolved, None otherwise.
    """
    if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$", identifier):
        return identifier

    device = _find_device_by_identifier(identifier)
    if device:
        return device.get("ip")

    return None


# =============================================================================
# DEVICE DETECTION
# =============================================================================


def _detect_device_type(
    ip: str,
    timeout: int = 5,
    *,
    operation_deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Detect if device is OpenBK, Tasmota, or Tuya by probing endpoints.

    New probe order (2026-06-07): OpenBK first, then Tasmota, then Tuya, then OpenHASP.
    OpenBK also responds to Tasmota's /cm?cmnd=Status endpoint, so we must
    check OpenBK-specific endpoints BEFORE the Tasmota probe.

    Args:
        ip: IP address of the device to probe.
        timeout: Request timeout in seconds.

    Returns:
        "openbk", "tasmota", "tuya", "openhasp" or None.
    """
    from local_home_devices_mcp.policy import current_context

    invocation = current_context()
    if invocation is not None:
        if operation_deadline is None:
            operation_deadline = invocation.deadline
        if cancel_event is None:
            cancel_event = invocation.cancel_event

    session = _DeviceHttpSession(
        f"http://{ip}",
        default_timeout=timeout,
        operation_deadline=operation_deadline,
        cancel_event=cancel_event,
    )
    socket_transport = DirectHttpSocket(cancel_event)
    try:
        status, body = session.get_text("/api/info", allow_redirects=False)
        if status == 200:
            data = json.loads(body)
            if isinstance(data, dict) and "build" in data:
                return "openbk"
    except (DeviceConnectionError, json.JSONDecodeError):
        pass

    try:
        status, text = session.get_text("/index", allow_redirects=False)
        if status == 200 and ("openbeken" in text.lower() or "openshwprojects" in text.lower()):
            return "openbk"
    except DeviceConnectionError:
        pass

    try:
        status, text = session.get_text("/cm?cmnd=Status", allow_redirects=False)
        if status == 200 and '"Status"' in text:
            return "tasmota"
    except DeviceConnectionError:
        pass

    for port in (6668, 6667):
        if cancel_event is not None and cancel_event.is_set():
            return None
        remaining = 2.0
        if operation_deadline is not None:
            remaining = min(remaining, operation_deadline - time.monotonic())
        if remaining <= 0:
            return None
        probe_timeout = remaining
        try:
            socket_transport.connect_probe(ip, port, probe_timeout, operation_deadline)
            return "tuya"
        except DeviceConnectionError:
            if cancel_event is not None and cancel_event.is_set():
                return None
            if operation_deadline is not None and time.monotonic() >= operation_deadline:
                return None
        except OSError:
            continue

    try:
        status, body = session.get_text("/config.json", allow_redirects=False)
        if status == 200 and "hasp" in json.loads(body):
            return "openhasp"
    except (DeviceConnectionError, json.JSONDecodeError, TypeError):
        pass

    return None


def _probe_device_info(
    ip: str,
    device_type: str,
    timeout: int = 5,
    *,
    operation_deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Get basic info from a device.

    Args:
        ip: IP address of the device.
        device_type: "tasmota", "openbk", or "tuya".
        timeout: Request timeout in seconds.

    Returns:
        Dictionary with device information. "reachable" is False on error.
    """
    info: dict[str, Any] = {
        "ip": ip,
        "type": device_type,
        "reachable": False,
        "name": None,
        "version": None,
        "rssi": None,
        "mac": None,
    }
    from local_home_devices_mcp.policy import current_context

    invocation = current_context()
    if invocation is not None:
        if operation_deadline is None:
            operation_deadline = invocation.deadline
        if cancel_event is None:
            cancel_event = invocation.cancel_event
    session = _DeviceHttpSession(
        f"http://{ip}",
        default_timeout=timeout,
        operation_deadline=operation_deadline,
        cancel_event=cancel_event,
    )

    if device_type == "tasmota":
        try:
            data = session.get_json("/cm?cmnd=Status%200")
            if isinstance(data, dict):
                status = data.get("Status", {})
                info["reachable"] = True
                info["name"] = status.get("FriendlyName", ["Unknown"])[0]
                info["version"] = status.get("Version", "Unknown")
                info["device_name"] = status.get("DeviceName", "")
                info["topic"] = status.get("Topic", "")
                info["module"] = status.get("Module", 0)
                info["power_on_state"] = status.get("PowerOnState", 0)

                # BK7231N_/BK7231T_ MQTT topic prefix = OpenBK device
                # Re-classify even when Tasmota compatibility layer returns Status JSON
                if info["topic"] and (
                    info["topic"].startswith("BK7231N_") or info["topic"].startswith("BK7231T_")
                ):
                    info["type"] = "openbk"

                try:
                    wifi_data = session.get_json("/cm?cmnd=Status%205")
                    wifi = wifi_data.get("StatusSTS", {}).get("Wifi", {})
                    if wifi.get("RSSI") is not None:
                        info["rssi"] = wifi.get("RSSI")
                    if wifi.get("Mac"):
                        info["mac"] = wifi.get("Mac")
                    if wifi.get("SSId"):
                        info["ssid"] = wifi.get("SSId")
                except DeviceConnectionError:
                    pass
        except DeviceConnectionError:
            pass

    elif device_type == "openbk":
        try:
            status, text = session.get_text("/index")
            if status == 200:
                info["reachable"] = True
                title_match = re.search(r"<title>([^<]+)</title>", text)
                if title_match:
                    info["name"] = title_match.group(1).strip()

                ver_match = re.search(r"version\s+([\d.]+)", text)
                if ver_match:
                    info["version"] = ver_match.group(1)

                rssi_match = re.search(r"Wifi RSSI:\s+([\w\s]+)\s*\((-?\d+)dBm\)", text)
                if rssi_match:
                    info["rssi"] = int(rssi_match.group(2))
                    info["signal_quality"] = rssi_match.group(1).strip()

                mac_match = re.search(r"Device MAC:\s*([0-9A-Fa-f:]{17})", text)
                if mac_match:
                    info["mac"] = mac_match.group(1)

                channels = re.findall(r"Channel\s+(\d+)\s+=\s+([\d.]+)", text)
                info["channels"] = [{"channel": int(c[0]), "value": float(c[1])} for c in channels]
        except DeviceConnectionError:
            pass

    elif device_type == "tuya":
        info["reachable"] = True
        try:
            from tools.iot_tuya import (
                _find_tuya_in_cache,
                _get_tuya_local,
                _load_tuya_devices,
                _save_tuya_devices,
            )

            entry = _find_tuya_in_cache(ip)
            if entry and entry.get("device_id"):
                info["name"] = entry.get("name", "Tuya_Device")
                info["device_id"] = entry.get("device_id")
                info["version"] = f"protocol {entry.get('version', '3.3')}"
            else:
                cache = _load_tuya_devices()
                logger = get_logger("discovery")
                for did, dev_entry in cache.get("devices", {}).items():
                    local_key = dev_entry.get("local_key", "")
                    if not local_key:
                        continue
                    version = dev_entry.get("version", 3.3)
                    device = _get_tuya_local(did, ip, local_key, version)
                    if device is None:
                        continue
                    try:
                        data = device.status()
                        if data and "dps" in data and "Error" not in str(data):
                            cache["devices"][did]["ip"] = ip
                            _save_tuya_devices(cache)
                            info["name"] = dev_entry.get("name", "Tuya_Device")
                            info["device_id"] = did
                            info["version"] = f"protocol {version}"
                            logger.info(
                                "Identified Tuya device %s at %s (%d DPS)",
                                dev_entry.get("name", did),
                                ip,
                                len(data.get("dps", {})),
                            )
                            break
                    except Exception:
                        continue
                else:
                    info["name"] = "Tuya_Device"
                    info["requires_registration"] = True
        except Exception:
            info["name"] = "Tuya_Device"
            info["requires_registration"] = True

    elif device_type == "openhasp":
        info["reachable"] = True
        try:
            from tools.openhasp.http_client import OpenHASPHTTPClient

            client = OpenHASPHTTPClient(ip, timeout=5)
            config = client.get_json("/config.json")
            if config:
                info["name"] = config.get("mqtt", {}).get("name", "OpenHASP")
                info["version"] = config.get("hasp", {}).get("version", "unknown")
                info["bckl"] = config.get("gui", {}).get("bckl", 0)
                info["objects_count"] = client.count_objects()
            else:
                info["name"] = "OpenHASP"
        except Exception:
            info["name"] = "OpenHASP"

    return info


def _scan_network(network_range: str, timeout: int = 5) -> list[str]:
    """Scan network with nmap and return list of alive IPs.

    Args:
        network_range: CIDR range to scan (e.g. "192.168.1.0/24").
        timeout: Unused (kept for API compatibility).

    Returns:
        List of alive IP addresses.

    Raises:
        RuntimeError: If nmap is not installed or scan fails.
    """
    del timeout  # nmap has its own timeout handling
    try:
        network_range = validate_cidr(network_range)
        # TODO: [L3] Check cancellation signal before starting nmap
        result = subprocess.run(
            ["nmap", "-sn", "-oG", "-", network_range],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

        alive_ips: list[str] = []
        for line in result.stdout.splitlines():
            if "Host:" in line and "Status: Up" in line:
                ip_match = re.search(r"Host:\s+([\d.]+)", line)
                if ip_match:
                    alive_ips.append(ip_match.group(1))

        return alive_ips
    except FileNotFoundError as exc:
        raise RuntimeError("nmap is not installed. Install it with: apt-get install nmap") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("nmap scan timed out (>120s). Try a smaller network range.") from exc
    except Exception as exc:
        raise RuntimeError(f"nmap scan failed: {exc}") from exc


# =============================================================================
# INTERNAL TOOL IMPLEMENTATIONS (testable)
# =============================================================================


def _iot_discover_devices(network_range: str | None = None, timeout_seconds: int = 10) -> str:
    """Discover OpenBK and Tasmota devices on the network using nmap.

    Args:
        network_range: CIDR range to scan (defaults to NETWORK_RANGE env or 192.168.1.0/24).
        timeout_seconds: Timeout per device probe in seconds.

    Returns:
        JSON string with discovered devices list and scan summary.
    """
    if network_range is None:
        network_range = DEFAULT_NETWORK_RANGE
    # Check nmap availability before attempting scan
    if not shutil.which("nmap"):
        return _error_response_extended(
            code="DEPENDENCY_MISSING",
            message="nmap is not installed. Install it with: apt-get install nmap",
            suggestion="Install nmap via your package manager (apt, dnf, brew). "
            "The Docker image includes it automatically.",
        )

    try:
        alive_ips = _scan_network(network_range, timeout_seconds)

        if not alive_ips:
            return _success_response(
                {
                    "total_found": 0,
                    "scanned_ips": 0,
                    "note": "No alive hosts found in the network range",
                }
            )

        devices: list[dict[str, Any]] = []
        for ip in alive_ips:
            # TODO: [L3] Check cancellation signal here for long scans
            device_type = _detect_device_type(ip, timeout_seconds)
            if device_type:
                info = _probe_device_info(ip, device_type, timeout_seconds)
                if info["reachable"]:
                    devices.append(info)

        _save_cache(devices)

        by_type: dict[str, list[dict[str, Any]]] = {}
        for device in devices:
            t = device["type"]
            by_type.setdefault(t, []).append(
                {
                    "ip": device["ip"],
                    "name": device.get("name", "Unknown"),
                    "rssi": device.get("rssi"),
                }
            )

        return _success_response(
            {
                "total_found": len(devices),
                "scanned_ips": len(alive_ips),
                "network_range": network_range,
                "cache_file": CACHE_FILE,
                "by_type": by_type,
                "devices": devices,
            }
        )

    except RuntimeError as exc:
        return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))
    except Exception as exc:
        return _error_response_extended(code="INTERNAL_ERROR", message=f"Discovery failed: {exc}")


def _iot_list_devices() -> str:
    """List historic discovery observations; never claim current reachability.

    Restricted principals see only records inside their authorized target
    namespace (review thread PRRT_kwDOSSqfeM6XoYux); counts describe the
    visible set only. Historical reachability/RSSI evidence is reported as
    last-known observations, never as current reachability (#24/#25).

    Returns:
        JSON string with cached devices or suggestion to run discovery.
    """
    try:
        cache = _load_cache()
        devices, restricted = _project_devices(cache.get("devices", []))

        if not devices:
            return _success_response(
                {
                    "device_count": 0,
                    "cached": False,
                    "principal_projected": restricted,
                    "suggestion": (
                        "No devices in cache. Run iot_discover_devices() to scan the network."
                    ),
                    "devices": [],
                }
            )

        summary = [
            {
                key: observation.get(key)
                for key in (
                    "ip",
                    "name",
                    "type",
                    "last_known_rssi",
                    "last_known_reachable",
                    "last_discovery_scan_at",
                    "cache_age_seconds",
                    "cache_freshness",
                    "current_reachability",
                    "current_probe_at",
                    "observation_source",
                )
            }
            for d in devices
            if isinstance(d, dict)
            for observation in [_project_cached_observation(d, cache.get("last_scan"))]
        ]

        return _success_response(
            {
                "device_count": len(devices),
                "cached": True,
                "last_scan": cache.get("last_scan"),
                "cache_file": CACHE_FILE,
                "cache_fresh": _is_cache_fresh(),
                "principal_projected": restricted,
                "devices": summary,
            }
        )

    except Exception as exc:
        return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))


def _iot_check_device(ip_address: str, timeout_seconds: int = 10) -> str:
    """Check if a specific IP is an IoT device and identify its type.

    Args:
        ip_address: IP address to check.
        timeout_seconds: Request timeout in seconds.

    Returns:
        JSON string with device identification.
    """
    try:
        device_type = _detect_device_type(ip_address, timeout_seconds)

        if not device_type:
            return _success_response(
                {
                    "is_iot_device": False,
                    "ip": ip_address,
                    "note": "No IoT device detected at this IP",
                }
            )

        info = _probe_device_info(ip_address, device_type, timeout_seconds)

        return _success_response({"is_iot_device": True, "device": info})

    except Exception as exc:
        return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))


def _iot_find_device_by_name(name: str) -> str:
    """Find cached identity by friendly name; reachability remains unverified.

    Restricted principals search only their authorized namespace; a hidden
    record and an absent record produce the identical NAME_NOT_RESOLVED
    response (review thread PRRT_kwDOSSqfeM6XoYux). The returned identity
    carries historical cache observations, never current reachability
    (#24/#25).

    Args:
        name: Device name or part of it (case-insensitive).

    Returns:
        JSON string with matching device or error if not found.
    """
    try:
        device = _find_device_by_identifier(name)

        if not device:
            return _error_response_extended(
                code="NAME_NOT_RESOLVED",
                message=f"Device '{name}' not found in cache",
                suggestion=(
                    "Run iot_discover_devices() first, or check "
                    "iot_list_devices() for available names"
                ),
            )

        allowed = _principal_target_allowlist()
        if allowed is not None and not _record_matches_allowlist(device, allowed):
            # Hidden by the principal's target ACL: report exactly the
            # same not-found response as an absent name.
            return _error_response_extended(
                code="NAME_NOT_RESOLVED",
                message=f"Device '{name}' not found in cache",
                suggestion=(
                    "Run iot_discover_devices() first, or check "
                    "iot_list_devices() for available names"
                ),
            )

        cache = _load_cache()
        return _success_response(
            {
                "device": _project_cached_observation(device, cache.get("last_scan")),
                "cache_fresh": _is_cache_fresh(),
            }
        )

    except Exception as exc:
        return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))


# =============================================================================
# MCP TOOL REGISTRATION
# =============================================================================


def register_iot_discovery_tools(mcp: Any) -> None:
    """Register IoT device discovery tools with the MCP server."""

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_discover_devices(network_range: str | None = None, timeout_seconds: int = 10) -> str:
        """Discover OpenBK and Tasmota devices on the network using nmap.

        Results are saved to a local cache file for fast lookups.
        The default scan range is configured via NETWORK_RANGE, START_IP, and END_IP env vars.

        Args:
            network_range: CIDR range to scan (e.g. "192.168.1.0/24"). Uses env default if not set.
            timeout_seconds: Timeout per device probe in seconds (default 10).

        Returns:
            JSON with discovered devices list and scan summary.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_discover_devices")
            return _iot_discover_devices(network_range, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_list_devices() -> str:
        """List all discovered IoT devices from the local cache.

        If the cache is empty, suggests running iot_discover_devices first.

        Returns:
            JSON with cached devices or suggestion to run discovery.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_list_devices")
            return _iot_list_devices()
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_check_device(ip_address: str, timeout_seconds: int = 10) -> str:
        """Check if a specific IP is an IoT device and identify its type.

        Args:
            ip_address: IP address to check.
            timeout_seconds: Request timeout in seconds (default 10).

        Returns:
            JSON with device identification.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_check_device")
            return _iot_check_device(ip_address, timeout_seconds)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))

    @mcp.tool()
    @inject_tool_risk_prefix
    def iot_find_device_by_name(name: str) -> str:
        """Find a device in the cache by its friendly name (partial match).

        Args:
            name: Device name or part of it (case-insensitive).

        Returns:
            JSON with matching device or error if not found.

        @since v1.2.0
        """
        try:
            start_tool_context()
            increment_tool_count("iot_find_device_by_name")
            return _iot_find_device_by_name(name)
        except Exception as exc:
            return _error_response_extended(code="INTERNAL_ERROR", message=str(exc))
