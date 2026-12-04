from __future__ import annotations

import hmac
import http.client
import json
import os
import re
import socket
import socketserver
import stat
import time
from http.server import BaseHTTPRequestHandler
from typing import Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict

from docker_sidecar.contract import parse_request
from docker_sidecar.service import ContainerState, DockerOperations, LogEvent

_MAX_REQUEST_BYTES: Final = 2048
_MAX_RESPONSE_BYTES: Final = 65536
_DOCKER_API_VERSION: Final = "v1.41"
_INSPECT_PATH: Final = f"/{_DOCKER_API_VERSION}/containers/hikvision-doorbell/json"
_LOGS_PATH: Final = f"/{_DOCKER_API_VERSION}/containers/hikvision-doorbell/logs"
_ALLOWED_LOG_QUERY: Final = frozenset({"stdout", "stderr", "timestamps", "tail", "since"})
_DOCKER_TIMESTAMP: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


def _validate_docker_request(method: str, path: str) -> None:
    if method != "GET":
        raise PermissionError("Docker API method is not allowlisted")
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment or path.startswith("//"):
        raise PermissionError("Docker API path must be origin-form")
    if path == _INSPECT_PATH:
        return
    if parsed.path != _LOGS_PATH:
        raise PermissionError("Docker API path is not allowlisted")
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    query = dict(pairs)
    if len(pairs) != len(query) or set(query) != _ALLOWED_LOG_QUERY:
        raise PermissionError("Docker API log query is not allowlisted")
    if (
        query["stdout"] != "true"
        or query["stderr"] != "true"
        or query["timestamps"] != "true"
        or not query["tail"].isdecimal()
        or not 1 <= int(query["tail"]) <= 200
        or not query["since"].isdecimal()
        or int(query["since"]) < 0
    ):
        raise PermissionError("Docker API log query is not allowlisted")
    expected_query = urlencode(
        {
            "stdout": "true",
            "stderr": "true",
            "timestamps": "true",
            "tail": query["tail"],
            "since": query["since"],
        }
    )
    if parsed.query != expected_query:
        raise PermissionError("Docker API log query encoding is not allowlisted")


def decode_log_frames(body: bytes) -> list[LogEvent]:
    events: list[LogEvent] = []
    cursor = 0
    while cursor < len(body):
        if len(body) - cursor < 8:
            raise ValueError("Docker log frame header is incomplete")
        stream_id = body[cursor]
        if stream_id not in {1, 2} or body[cursor + 1 : cursor + 4] != b"\x00\x00\x00":
            raise ValueError("Docker log frame header is invalid")
        length = int.from_bytes(body[cursor + 4 : cursor + 8], "big")
        cursor += 8
        end = cursor + length
        if end > len(body):
            raise ValueError("Docker log frame payload is incomplete")
        stream: Literal["stdout", "stderr"] = "stdout" if stream_id == 1 else "stderr"
        for line in body[cursor:end].decode("utf-8", "replace").splitlines():
            timestamp, separator, message = line.partition(" ")
            if not separator or not message or not _DOCKER_TIMESTAMP.fullmatch(timestamp):
                raise ValueError("Docker log event did not contain a valid timestamp")
            events.append({"stream": stream, "timestamp": timestamp, "message": message})
        cursor = end
    return events


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, *, timeout: float) -> None:
        super().__init__("docker-engine", timeout=timeout)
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


class DockerEngineClient:
    def __init__(self) -> None:
        self._socket_path = os.getenv("DOCKER_ENGINE_SOCKET", "/var/run/docker.sock")

    def _request(self, method: str, path: str, *, timeout: float) -> tuple[int, bytes]:
        _validate_docker_request(method, path)
        request_timeout = min(timeout, 2.0)
        if request_timeout <= 0:
            raise TimeoutError("Docker API request deadline expired")
        deadline = time.monotonic() + request_timeout
        connection = UnixHTTPConnection(self._socket_path, timeout=request_timeout)
        try:
            connection.request(method, path, headers={"Connection": "close"})
            response = connection.getresponse()
            body = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Docker API request exceeded its total deadline")
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                chunk = response.read(min(8192, _MAX_RESPONSE_BYTES + 1 - len(body)))
                if time.monotonic() >= deadline:
                    raise TimeoutError("Docker API request exceeded its total deadline")
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise ValueError("Docker API response exceeded limit")
            return response.status, bytes(body)
        finally:
            connection.close()

    def inspect(self, container: str, *, timeout: float) -> ContainerState:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        status, body = self._request("GET", _INSPECT_PATH, timeout=timeout)
        if status != 200:
            raise LookupError("container status unavailable")
        state = _DockerInspection.model_validate_json(body).State
        return {
            "running": state.Running,
            "status": state.Status,
            "started_at": state.StartedAt,
            "health": state.Health.Status if state.Health else "no_healthcheck",
        }

    def logs(self, container: str, since: str, tail: int, *, timeout: float) -> list[LogEvent]:
        if container != "hikvision-doorbell":
            raise ValueError("unknown target")
        time_value = int(since[:-1])
        unit = since[-1]
        multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
        since_seconds = time_value * multiplier
        query = urlencode(
            {
                "stdout": "true",
                "stderr": "true",
                "timestamps": "true",
                "tail": tail,
                "since": since_seconds,
            }
        )
        status, body = self._request("GET", f"{_LOGS_PATH}?{query}", timeout=timeout)
        if status != 200:
            raise LookupError("container logs unavailable")
        return decode_log_frames(body)


def make_handler(operations: DockerOperations, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(2.0)

        def respond(self, status: int, value: dict[str, object]) -> None:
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
            try:
                request = parse_request(json.loads(self.rfile.read(int(declared_length))))
                result = operations.execute(request)
                body = json.dumps(result, separators=(",", ":")).encode()
            except TimeoutError:
                self.respond(504, {"code": "DEADLINE_EXCEEDED"})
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
    socket_path = os.getenv("DOCKER_SIDECAR_HTTP_SOCKET", "/run/hikvision-sidecar/sidecar.sock")
    if os.path.lexists(socket_path):
        if not stat.S_ISSOCK(os.stat(socket_path, follow_symlinks=False).st_mode):
            raise RuntimeError("sidecar HTTP socket path exists and is not a socket")
        os.unlink(socket_path)
    server = socketserver.UnixStreamServer(
        socket_path,
        make_handler(DockerOperations(DockerEngineClient()), token),
    )
    os.chmod(socket_path, 0o660)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        os.unlink(socket_path)


if __name__ == "__main__":
    main()
