"""Typed server configuration loaded once at the composition root."""

from __future__ import annotations

import ipaddress
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

Transport = Literal["stdio", "http"]


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _token(value: str | None, name: str) -> str | None:
    if not value:
        return None
    if len(value) < 32:
        raise ValueError(f"{name} must contain at least 32 characters")
    return value


def _csv(name: str, default: str = "") -> tuple[str, ...]:
    values = tuple(item.strip() for item in os.getenv(name, default).split(",") if item.strip())
    if len(values) != len(set(values)):
        raise ValueError(f"{name} must not contain duplicates")
    return values


def _reject_duplicate_json_keys(
    name: str,
) -> Callable[[list[tuple[str, Any]]], dict[str, Any]]:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{name} must not contain duplicate target_id keys")
            result[key] = value
        return result

    return hook


def _validate_topic_mapping(mapping: Mapping[str, str], name: str) -> None:
    """Validate an operator-owned target-to-topic mapping; fail closed."""
    if not isinstance(mapping, Mapping):
        raise ValueError(f"{name} must be a JSON object mapping target_id to topic_prefix")
    topics: set[str] = set()
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{name} target_id keys must be non-empty strings")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} topic values must be non-empty strings")
        if value in topics:
            raise ValueError(f"{name} must not map two targets to the same topic")
        topics.add(value)


def _json_topic_mapping(name: str) -> dict[str, str]:
    """Parse the MQTT_TARGET_TOPICS JSON mapping from the environment."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys(name))
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"{name} must be valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{name} must be a JSON object mapping target_id to topic_prefix")
    _validate_topic_mapping(parsed, name)
    return {key: value.strip() for key, value in parsed.items()}


def _validate_https_url(value: str, name: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{name} must be an absolute https URL")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError(f"{name} must not contain credentials or a fragment")


@dataclass(frozen=True, slots=True)
class Settings:
    transport: Transport
    bind_host: str
    port: int
    mcp_path: str
    write_enabled: bool
    dangerous_enabled: bool
    allow_direct_ip_targets: bool
    allowed_networks: tuple[ipaddress.IPv4Network, ...]
    artifact_root: Path
    max_artifact_bytes: int
    max_artifact_store_bytes: int
    artifact_retention_seconds: int
    read_token: str | None
    write_token: str | None
    admin_token: str | None
    trusted_proxy_tls: bool
    mock_mode: bool
    sensitive_token: str | None = None
    dangerous_token: str | None = None
    max_response_bytes: int = 1024 * 1024
    http_development_mode: bool = False
    jwt_jwks_uri: str | None = None
    jwt_issuer: str | None = None
    jwt_audience: str | None = None
    allowed_origins: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    http_max_body_bytes: int = 1024 * 1024
    http_max_header_bytes: int = 32 * 1024
    http_max_connections: int = 64
    http_queue_limit: int = 32
    http_queue_wait_ms: int = 1000
    http_ingress_timeout_ms: int = 5000
    pilot_mutations_enabled: bool = False
    pilot_mutation_targets: tuple[str, ...] = ()
    pilot_mutation_grant_json: str | None = None
    pilot_grant_ledger_path: Path | None = None
    mqtt_target_topics: Mapping[str, str] = field(default_factory=dict)
    camera_target_id: str | None = None

    @property
    def is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.bind_host).is_loopback
        except ValueError:
            return self.bind_host == "localhost"

    @property
    def auth_token(self) -> str | None:
        """Compatibility alias for the legacy single read token."""
        return self.read_token

    @property
    def has_static_auth(self) -> bool:
        return any(
            (
                self.read_token,
                self.sensitive_token,
                self.write_token,
                self.dangerous_token,
                self.admin_token,
            )
        )

    @property
    def has_jwt_auth(self) -> bool:
        return all((self.jwt_jwks_uri, self.jwt_issuer, self.jwt_audience))

    @property
    def has_auth(self) -> bool:
        return self.has_static_auth or self.has_jwt_auth

    @property
    def auth_profile(self) -> str:
        if self.has_jwt_auth:
            return "jwt-jwks"
        if self.has_static_auth:
            return "static-development"
        return "stdio-local-process"

    def validate(self) -> None:
        jwt_values = (self.jwt_jwks_uri, self.jwt_issuer, self.jwt_audience)
        if any(jwt_values) and not all(jwt_values):
            raise ValueError(
                "MCP_AUTH_JWT_JWKS_URI, MCP_AUTH_JWT_ISSUER, and "
                "MCP_AUTH_JWT_AUDIENCE must be configured together"
            )
        _validate_topic_mapping(self.mqtt_target_topics, "MQTT_TARGET_TOPICS")
        if self.jwt_jwks_uri:
            _validate_https_url(self.jwt_jwks_uri, "MCP_AUTH_JWT_JWKS_URI")
        if self.has_jwt_auth and self.has_static_auth:
            raise ValueError("JWT and static HTTP authentication are mutually exclusive")

        if self.transport == "http":
            if not self.has_auth:
                raise ValueError(
                    "HTTP transport requires a configured JWT/JWKS provider or "
                    "development-only scoped static token"
                )
            if self.has_static_auth and not (self.http_development_mode or self.mock_mode):
                raise ValueError(
                    "static HTTP tokens are development/test only; configure "
                    "MCP_HTTP_DEVELOPMENT_MODE=1 or a JWT/JWKS provider"
                )
            if not self.is_loopback and not self.trusted_proxy_tls:
                raise ValueError(
                    "non-loopback HTTP requires MCP_TRUSTED_PROXY_TLS=1 "
                    "and a TLS-terminating trusted proxy"
                )
            if not self.allowed_hosts:
                raise ValueError("MCP_ALLOWED_HOSTS must not be empty for HTTP")
            if any(host == "*" for host in self.allowed_hosts):
                raise ValueError("MCP_ALLOWED_HOSTS must not use wildcard hosts")

        for origin in self.allowed_origins:
            parsed = urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("MCP_ALLOWED_ORIGINS entries must be absolute http(s) origins")
            if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError("MCP_ALLOWED_ORIGINS entries must not include path/query/fragment")

        if not self.mcp_path.startswith("/") or "?" in self.mcp_path or "#" in self.mcp_path:
            raise ValueError("MCP_PATH must be an absolute URL path without query or fragment")
        if self.artifact_root == Path("/"):
            raise ValueError("MCP_ARTIFACT_ROOT cannot be the filesystem root")

        tokens = [
            token
            for token in (
                self.read_token,
                self.sensitive_token,
                self.write_token,
                self.dangerous_token,
                self.admin_token,
            )
            if token
        ]
        if len(tokens) != len(set(tokens)):
            raise ValueError("MCP auth tokens must be distinct")
        if not 1 <= self.max_response_bytes <= 16 * 1024 * 1024:
            raise ValueError("MCP_MAX_RESPONSE_BYTES must be between 1 and 16777216")

    def static_tokens(self) -> dict[str, dict[str, object]]:
        """Return development principals with explicit, independent scopes."""
        tokens: dict[str, dict[str, object]] = {}
        if self.read_token:
            tokens[self.read_token] = {
                "client_id": "local-home-devices-reader",
                "scopes": ["devices:read"],
            }
        if self.sensitive_token:
            tokens[self.sensitive_token] = {
                "client_id": "local-home-devices-sensitive-reader",
                "scopes": [
                    "devices:read",
                    "devices:sensitive",
                    "camera:snapshot:sensitive",
                ],
            }
        if self.write_token:
            tokens[self.write_token] = {
                "client_id": "local-home-devices-writer",
                "scopes": [
                    "devices:read",
                    "devices:write",
                    "devices:power:write",
                    "devices:brightness:write",
                    "devices:mqtt:write",
                    "devices:mqtt:publish",
                ],
            }
        if self.dangerous_token:
            tokens[self.dangerous_token] = {
                "client_id": "local-home-devices-dangerous-operator",
                "scopes": [
                    "devices:read",
                    "devices:write",
                    "devices:dangerous",
                    "camera:gate:write",
                    "devices:credentials:write",
                ],
            }
        if self.admin_token:
            tokens[self.admin_token] = {
                "client_id": "local-home-devices-admin",
                "scopes": [
                    "devices:read",
                    "devices:sensitive",
                    "devices:write",
                    "devices:dangerous",
                    "devices:admin",
                ],
            }
        return tokens

    @classmethod
    def for_mock(cls) -> Settings:
        """Return deterministic zero-I/O settings for tests and smoke checks."""
        return cls(
            transport="stdio",
            bind_host="127.0.0.1",
            port=9102,
            mcp_path="/mcp",
            write_enabled=True,
            dangerous_enabled=False,
            allow_direct_ip_targets=False,
            allowed_networks=(
                ipaddress.ip_network("192.168.0.0/16", strict=False),  # type: ignore[arg-type]
            ),
            artifact_root=Path("data/artifacts").resolve(),
            max_artifact_bytes=8 * 1024 * 1024,
            max_artifact_store_bytes=128 * 1024 * 1024,
            artifact_retention_seconds=86400,
            read_token=None,
            write_token=None,
            admin_token=None,
            trusted_proxy_tls=False,
            mock_mode=True,
        )


def _default_allowed_hosts(bind_host: str) -> tuple[str, ...]:
    if bind_host in {"127.0.0.1", "localhost"}:
        return ("127.0.0.1", "localhost")
    return (bind_host,)


def load_settings() -> Settings:
    transport_raw = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    if transport_raw in {"streamable-http", "streamable_http"}:
        transport_raw = "http"
    if transport_raw not in {"stdio", "http"}:
        raise ValueError("MCP_TRANSPORT must be 'stdio' or 'http'; legacy SSE is not supported")

    raw_networks = os.getenv(
        "MCP_ALLOWED_TARGET_NETWORKS",
        "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16",
    )
    networks: list[ipaddress.IPv4Network] = []
    for item in raw_networks.split(","):
        item = item.strip()
        if not item:
            continue
        network = ipaddress.ip_network(item, strict=False)
        if not isinstance(network, ipaddress.IPv4Network):
            raise ValueError("Only IPv4 target networks are currently supported")
        networks.append(network)
    if not networks:
        raise ValueError("MCP_ALLOWED_TARGET_NETWORKS must contain at least one network")

    legacy = _token(os.getenv("MCP_AUTH_TOKEN"), "MCP_AUTH_TOKEN")
    read_token = _token(
        os.getenv("MCP_AUTH_READ_TOKEN") or legacy,
        "MCP_AUTH_READ_TOKEN",
    )
    bind_host = os.getenv("BIND_HOST", "127.0.0.1")
    allowed_hosts = _csv("MCP_ALLOWED_HOSTS") or _default_allowed_hosts(bind_host)

    settings = Settings(
        transport=transport_raw,  # type: ignore[arg-type]
        bind_host=bind_host,
        port=_int("MCP_PORT", 9102, minimum=1, maximum=65535),
        mcp_path=os.getenv("MCP_PATH", "/mcp"),
        write_enabled=_bool("ENABLE_WRITE_OPERATIONS", False),
        dangerous_enabled=_bool("ENABLE_DANGEROUS_OPERATIONS", False),
        allow_direct_ip_targets=_bool("MCP_ALLOW_DIRECT_IP_TARGETS", False),
        allowed_networks=tuple(networks),
        artifact_root=Path(os.getenv("MCP_ARTIFACT_ROOT", "data/artifacts")).resolve(),
        max_artifact_bytes=_int(
            "MCP_MAX_ARTIFACT_BYTES",
            8 * 1024 * 1024,
            minimum=1024,
            maximum=64 * 1024 * 1024,
        ),
        max_artifact_store_bytes=_int(
            "MCP_MAX_ARTIFACT_STORE_BYTES",
            128 * 1024 * 1024,
            minimum=1024,
            maximum=4 * 1024 * 1024 * 1024,
        ),
        artifact_retention_seconds=_int(
            "MCP_ARTIFACT_RETENTION_SECONDS",
            86400,
            minimum=60,
            maximum=31 * 86400,
        ),
        read_token=read_token,
        sensitive_token=_token(
            os.getenv("MCP_AUTH_SENSITIVE_TOKEN"),
            "MCP_AUTH_SENSITIVE_TOKEN",
        ),
        write_token=_token(
            os.getenv("MCP_AUTH_WRITE_TOKEN"),
            "MCP_AUTH_WRITE_TOKEN",
        ),
        dangerous_token=_token(
            os.getenv("MCP_AUTH_DANGEROUS_TOKEN"),
            "MCP_AUTH_DANGEROUS_TOKEN",
        ),
        admin_token=_token(
            os.getenv("MCP_AUTH_ADMIN_TOKEN"),
            "MCP_AUTH_ADMIN_TOKEN",
        ),
        trusted_proxy_tls=_bool("MCP_TRUSTED_PROXY_TLS", False),
        mock_mode=_bool("MCP_MOCK_MODE", False),
        max_response_bytes=_int(
            "MCP_MAX_RESPONSE_BYTES",
            1024 * 1024,
            minimum=1,
            maximum=16 * 1024 * 1024,
        ),
        http_development_mode=_bool("MCP_HTTP_DEVELOPMENT_MODE", False),
        jwt_jwks_uri=os.getenv("MCP_AUTH_JWT_JWKS_URI") or None,
        jwt_issuer=os.getenv("MCP_AUTH_JWT_ISSUER") or None,
        jwt_audience=os.getenv("MCP_AUTH_JWT_AUDIENCE") or None,
        allowed_origins=_csv("MCP_ALLOWED_ORIGINS"),
        allowed_hosts=allowed_hosts,
        http_max_body_bytes=_int(
            "MCP_HTTP_MAX_BODY_BYTES",
            1024 * 1024,
            minimum=1024,
            maximum=16 * 1024 * 1024,
        ),
        http_max_header_bytes=_int(
            "MCP_HTTP_MAX_HEADER_BYTES",
            32 * 1024,
            minimum=1024,
            maximum=256 * 1024,
        ),
        http_max_connections=_int(
            "MCP_HTTP_MAX_CONNECTIONS",
            64,
            minimum=1,
            maximum=4096,
        ),
        http_queue_limit=_int(
            "MCP_HTTP_QUEUE_LIMIT",
            32,
            minimum=0,
            maximum=4096,
        ),
        http_queue_wait_ms=_int(
            "MCP_HTTP_QUEUE_WAIT_MS",
            1000,
            minimum=1,
            maximum=60_000,
        ),
        http_ingress_timeout_ms=_int(
            "MCP_HTTP_INGRESS_TIMEOUT_MS",
            5000,
            minimum=100,
            maximum=60_000,
        ),
        pilot_mutations_enabled=_bool("MCP_PILOT_MUTATIONS_ENABLED", False),
        pilot_mutation_targets=_csv("MCP_PILOT_MUTATION_TARGETS"),
        pilot_mutation_grant_json=os.getenv("MCP_PILOT_MUTATION_GRANT") or None,
        mqtt_target_topics=_json_topic_mapping("MQTT_TARGET_TOPICS"),
        camera_target_id=os.getenv("HIKVISION_CAMERA_TARGET_ID") or None,
    )
    settings.validate()
    ledger_env = os.getenv("MCP_PILOT_GRANT_LEDGER")
    settings = dataclass_replace(
        settings,
        pilot_grant_ledger_path=(
            Path(ledger_env)
            if ledger_env
            else Path(settings.artifact_root) / "pilot-grant-ledger.json"
        ),
        mqtt_target_topics=_json_topic_mapping("MQTT_TARGET_TOPICS"),
        camera_target_id=settings.camera_target_id,
    )
    from local_home_devices_mcp.pilot_grant import parse_grant, set_active_grant

    set_active_grant(parse_grant(settings.pilot_mutation_grant_json, "MCP_PILOT_MUTATION_GRANT"))
    return settings
