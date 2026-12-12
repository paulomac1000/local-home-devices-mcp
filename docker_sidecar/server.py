from __future__ import annotations

import hmac
import json
import os
import socketserver
import stat
from http.server import BaseHTTPRequestHandler
from typing import Final

from docker_sidecar.contract import parse_request, remaining_seconds
from docker_sidecar.engine import DockerEngineClient
from docker_sidecar.service import DockerOperations

_MAX_REQUEST_BYTES: Final = 2048
_MAX_RESPONSE_BYTES: Final = 65536
_MAX_DRAIN_BYTES: Final = 65536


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

        def drain_request_body(self) -> None:
            """Consume the declared body before rejecting so the client's write completes.

            Rejecting without consuming the body closes the socket with unread
            data, which the peer can observe as a connection reset instead of
            the typed denial response.
            """
            declared = self.headers.get("Content-Length", "")
            if not declared.isdecimal():
                return
            remaining = min(int(declared), _MAX_DRAIN_BYTES)
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(8192, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                return

        def reject(self, status: int, value: dict[str, str]) -> None:
            self.drain_request_body()
            self.respond(status, value)

        def do_POST(self) -> None:
            if self.path != "/v1/operation":
                self.reject(404, {"code": "RESOURCE_NOT_FOUND"})
                return
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth, f"Bearer {token}"):
                self.reject(403, {"code": "AUTHORIZATION_DENIED"})
                return
            declared_length = self.headers.get("Content-Length", "")
            if not declared_length.isdecimal() or int(declared_length) > _MAX_REQUEST_BYTES:
                self.reject(413, {"code": "VALIDATION_ERROR"})
                return
            try:
                payload = json.loads(self.rfile.read(int(declared_length)))
                request = parse_request(payload)
                remaining_seconds(request.deadline)
                result = operations.execute(request)
                remaining_seconds(request.deadline)
                body = json.dumps(result, separators=(",", ":")).encode()
                remaining_seconds(request.deadline)
                if len(body) > _MAX_RESPONSE_BYTES:
                    self.respond(502, {"code": "UPSTREAM_FAILURE"})
                    return
                self.connection.settimeout(remaining_seconds(request.deadline))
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
