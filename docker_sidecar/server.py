from __future__ import annotations

import hmac
import http.client
import ipaddress
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Final
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict

from docker_sidecar.contract import SidecarRequest, parse_request
from docker_sidecar.service import ContainerState, DockerOperations

_MAX_REQUEST_BYTES: Final = 2048
_MAX_RESPONSE_BYTES: Final = 65536
_LOG_SECRET_PATTERN: Final = re.compile(r"(?i)(bearer\s+|password[=:]\s*|token[=:]\s*)\S+")


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, *, timeout: float) -> None:
        super().__init__("docker-socket-proxy", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


class _DockerHealth(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    Status: str = "no_healthcheck"


class _DockerState(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    Running: bool = False
    Status: str = "unknown"
    StartedAt: str = ""
    Health: _DockerHealth | None = None


class _DockerInspection(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    State: _DockerState


class DockerApiProxy:
    def __init__(self) -> None:
        self._socket_path = os.getenv("DOCKER_API_PROXY_SOCKET", "/run/docker-api/docker.sock")

    def _request(self, method: str, path: str, *, timeout: float) -> tuple[int, bytes]:
        connection = UnixHTTPConnection(self._socket_path, timeout=timeout)
        try:
            connection.request(method, path, headers={"Connection": "close"})
            response = connection.getresponse()
            body = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("Docker API response exceeded limit")
            return response.status, body
        except OSError as exc:
            if method == "POST":
                raise TimeoutError("Docker mutation completion is unknown") from exc
            raise
        finally:
            connection.close()

    def inspect(self, container: str, *, timeout: float) -> ContainerState:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        status, body = self._request("GET", "/containers/hikvision-doorbell/json", timeout=timeout)
        if status != 200:
            raise LookupError("container status unavailable")
        state = _DockerInspection.model_validate_json(body).State
        return {
            "running": state.Running,
            "status": state.Status,
            "started_at": state.StartedAt,
            "health": state.Health.Status if state.Health else "no_healthcheck",
        }

    def logs(self, container: str, since: str, tail: int, *, timeout: float) -> str:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        time_value = int(since[:-1])
        unit = since[-1]
        multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
        since_seconds = time_value * multiplier
        query = urlencode(
            {"stdout": "true", "stderr": "true", "tail": tail, "since": since_seconds}
        )
        status, body = self._request(
            "GET", f"/containers/hikvision-doorbell/logs?{query}", timeout=timeout
        )
        if status != 200:
            raise LookupError("container logs unavailable")
        return _LOG_SECRET_PATTERN.sub(r"\1<REDACTED>", body.decode("utf-8", "replace"))

    def restart(self, container: str, *, timeout: float) -> bool:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        status, _body = self._request(
            "POST", "/containers/hikvision-doorbell/restart", timeout=timeout
        )
        if status >= 500:
            raise TimeoutError("Docker restart completion is unknown")
        return status in {200, 204}


def private_bind_host() -> str:
    address = ipaddress.ip_address(socket.gethostbyname(socket.gethostname()))
    if not address.is_private or address.is_loopback or address.is_unspecified:
        raise RuntimeError("sidecar must bind to its private container-network address")
    return str(address)


def make_handler(operations: DockerOperations, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(2.0)

        def respond(self, status: int, value: dict[str, str | bool]) -> None:
            body = json.dumps(value, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/v1/operation":
                self.respond(404, {"code": "RESOURCE_NOT_FOUND"})
                return
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth, f"Bearer {token}"):
                self.respond(403, {"code": "AUTHORIZATION_DENIED"})
                return
            declared_length = self.headers.get("Content-Length", "")
            if not declared_length.isdecimal() or int(declared_length) > _MAX_REQUEST_BYTES:
                self.respond(413, {"code": "VALIDATION_ERROR"})
                return
            request: SidecarRequest | None = None
            try:
                request: SidecarRequest = parse_request(
                    json.loads(self.rfile.read(int(declared_length)))
                )
                result = operations.execute(request)
                body = json.dumps(result, separators=(",", ":")).encode()
            except TimeoutError:
                code = (
                    "UNKNOWN_OUTCOME"
                    if request and request.operation == "restart"
                    else "DEADLINE_EXCEEDED"
                )
                self.respond(504, {"code": code})
                return
            except PermissionError:
                self.respond(403, {"code": "AUTHORIZATION_DENIED"})
                return
            except ValueError:
                self.respond(400, {"code": "VALIDATION_ERROR"})
                return
            except LookupError:
                self.respond(404, {"code": "RESOURCE_NOT_FOUND"})
                return
            except OSError:
                self.respond(503, {"code": "DEPENDENCY_UNAVAILABLE"})
                return
            if len(body) > _MAX_RESPONSE_BYTES:
                self.respond(502, {"code": "UPSTREAM_FAILURE"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: str | int) -> None:
            return

    return Handler


def main() -> None:
    token = os.getenv("HIKVISION_DOCKER_SIDECAR_TOKEN", "")
    if not token:
        raise RuntimeError("sidecar token is required")
    host = private_bind_host()
    server = HTTPServer((host, 9120), make_handler(DockerOperations(DockerApiProxy()), token))
    server.serve_forever()


if __name__ == "__main__":
    main()
