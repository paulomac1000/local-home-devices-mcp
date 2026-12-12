from __future__ import annotations

import json
import os
import socketserver
import subprocess
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.e2e, pytest.mark.real_system]

_IMAGE = "local-home-devices-mcp:agent-refactor"
_TEST_TOKEN = "e2e-sidecar-token"
_INSPECT_PATH = "/v1.41/containers/hikvision-doorbell/json"


class _FakeDockerHandler(BaseHTTPRequestHandler):
    calls: ClassVar[list[tuple[str, str]]] = []
    log_frames: ClassVar[tuple[tuple[int, bytes], ...]] = ()

    def do_GET(self) -> None:
        self.calls.append(("GET", self.path))
        if self.path == _INSPECT_PATH:
            body = json.dumps(
                {
                    "State": {
                        "Running": True,
                        "Status": "running",
                        "StartedAt": "2026-12-04T09:00:00Z",
                        "Health": {"Status": "healthy"},
                    }
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/v1.41/containers/hikvision-doorbell/logs?"):
            since = int(parse_qs(urlsplit(self.path).query)["since"][0])
            body = b"".join(frame for timestamp, frame in self.log_frames if timestamp >= since)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        self.calls.append(("POST", self.path))
        self.send_error(405)

    def log_message(self, _format: str, *_args: str | int) -> None:
        return


class _FakeDockerServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


def _compose(
    root: Path,
    overlay: Path,
    project: str,
    env: dict[str, str],
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(root / ".env.example"),
            "-p",
            project,
            "-f",
            str(root / "docker-compose.yml"),
            "-f",
            str(overlay),
            "--profile",
            "hikvision-docker-sidecar",
            *arguments,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )


def _app_request(
    root: Path,
    overlay: Path,
    project: str,
    env: dict[str, str],
    operation: str,
    **fields: str | int,
) -> dict[str, object]:
    payload: dict[str, str | int] = {"operation": operation, "target": "hikvision-doorbell"}
    payload.update(fields)
    encoded_payload = json.dumps(json.dumps(payload))
    script = (
        "import json, os, time; from docker_sidecar.engine import UnixHTTPConnection; "
        f"payload=json.loads({encoded_payload}); payload['deadline']=time.monotonic()+5; "
        "connection=UnixHTTPConnection('/run/hikvision-sidecar/sidecar.sock', "
        "deadline=payload['deadline']); "
        "connection.request('POST', '/v1/operation', body=json.dumps(payload), headers={"
        "'Authorization': 'Bearer '+os.environ['HIKVISION_DOCKER_SIDECAR_TOKEN'], "
        "'Content-Type': 'application/json'}); "
        "response=connection.getresponse(); "
        "print(json.dumps({'status': response.status, 'body': response.read().decode()})); "
        "connection.close()"
    )
    result = _compose(
        root,
        overlay,
        project,
        env,
        "run",
        "--rm",
        "--no-deps",
        "local-home-devices-mcp",
        "-c",
        script,
    )
    assert result.returncode == 0, "sidecar socket client execution failed"
    return json.loads(result.stdout)


def test_disposable_compose_sidecar_enforces_docker_boundary(tmp_path: Path) -> None:
    if os.getenv("RUN_REAL_SYSTEM_TESTS") != "1":
        pytest.skip("docker compose probes are opt-in via RUN_REAL_SYSTEM_TESTS=1")
    root = Path(__file__).parents[2]
    image = subprocess.run(
        ["docker", "image", "inspect", _IMAGE],
        capture_output=True,
        check=False,
        timeout=15,
    )
    if image.returncode != 0:
        pytest.skip(f"disposable sidecar image is not present: {_IMAGE}")

    socket_path = tmp_path / "fake-docker.sock"
    http_socket_dir = tmp_path / "sidecar-http"
    http_socket_dir.mkdir()
    os.chmod(http_socket_dir, 0o777)
    _FakeDockerHandler.calls = []
    now = int(time.time())
    old_timestamp = datetime.fromtimestamp(now - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_timestamp = datetime.fromtimestamp(now - 5, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_line = f"{old_timestamp} Motion detected from Gate\n".encode()
    recent_line = f"{recent_timestamp} Doorbell ringing\n".encode()
    old_frame = b"\x01\x00\x00\x00" + len(old_line).to_bytes(4, "big") + old_line
    recent_frame = b"\x02\x00\x00\x00" + len(recent_line).to_bytes(4, "big") + recent_line
    _FakeDockerHandler.log_frames = ((now - 60, old_frame), (now - 5, recent_frame))
    fake_docker = _FakeDockerServer(str(socket_path), _FakeDockerHandler)
    os.chmod(socket_path, 0o666)
    worker = threading.Thread(target=fake_docker.serve_forever, daemon=True)
    worker.start()

    overlay = tmp_path / "compose.override.yml"
    overlay.write_text(
        "services:\n"
        "  local-home-devices-mcp:\n"
        f"    image: {_IMAGE}\n"
        "    env_file: !override\n"
        "      - ${SOURCE_ROOT}/.env.example\n"
        "    entrypoint: [python]\n"
        "    volumes: !override\n"
        "      - ${SIDECAR_HTTP_DIR}:/run/hikvision-sidecar\n"
        "  hikvision-docker-sidecar:\n"
        f"    image: {_IMAGE}\n"
        "    entrypoint: [python, -m, docker_sidecar.server]\n"
        "    volumes: !override\n"
        "      - ${DOCKER_ENGINE_SOCKET}:/var/run/docker.sock:ro\n"
        "      - ${SIDECAR_HTTP_DIR}:/run/hikvision-sidecar\n",
        encoding="utf-8",
    )
    project = f"sidecar-e2e-{os.getpid()}"
    env = {
        **os.environ,
        "DOCKER_ENGINE_SOCKET": str(socket_path),
        "HIKVISION_DOCKER_SIDECAR_ENABLED": "1",
        "HIKVISION_DOCKER_SIDECAR_TOKEN": _TEST_TOKEN,
        "SIDECAR_HTTP_DIR": str(http_socket_dir),
        "SOURCE_ROOT": str(root),
    }

    try:
        compose_config = _compose(root, overlay, project, env, "config", "--format", "json")
        assert compose_config.returncode == 0
        service_config = json.loads(compose_config.stdout)["services"]["hikvision-docker-sidecar"]
        assert service_config.get("ports", []) == []
        started = _compose(
            root,
            overlay,
            project,
            env,
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "45",
            "hikvision-docker-sidecar",
        )
        assert started.returncode == 0, "Compose sidecar did not start; error output was captured"
        status = _app_request(root, overlay, project, env, "status")
        logs = _app_request(root, overlay, project, env, "logs", since="30s", tail=100)
        assert status["status"] == 200
        assert json.loads(status["body"])["running"] is True
        assert json.loads(logs["body"])["events"] == [
            {
                "event": "Doorbell ringing",
                "timestamp": recent_timestamp,
            }
        ]
        assert all(method == "GET" for method, _path in _FakeDockerHandler.calls)
        assert _FakeDockerHandler.calls[0] == ("GET", _INSPECT_PATH)
        assert _FakeDockerHandler.calls[1][1].startswith(
            "/v1.41/containers/hikvision-doorbell/logs?"
        )
        rejected = _app_request(root, overlay, project, env, "restart")
        assert rejected["status"] == 400
        assert all(method == "GET" for method, _path in _FakeDockerHandler.calls)
    finally:
        _compose(root, overlay, project, env, "down", "--volumes", "--remove-orphans")
        fake_docker.shutdown()
        fake_docker.server_close()
        worker.join(timeout=2)
