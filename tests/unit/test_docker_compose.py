from __future__ import annotations

from pathlib import Path


def test_docker_socket_mount_is_confined_to_proxy_service() -> None:
    compose = (Path(__file__).parents[2] / "docker-compose.yml").read_text()
    app_service = compose.split("  docker-socket-proxy:", maxsplit=1)[0]
    proxy_service = compose.split("  docker-socket-proxy:", maxsplit=1)[1].split(
        "  hikvision-docker-sidecar:", maxsplit=1
    )[0]
    sidecar_service = compose.split("  hikvision-docker-sidecar:", maxsplit=1)[1].split(
        "\nvolumes:", maxsplit=1
    )[0]

    assert "/var/run/docker.sock" not in app_service
    assert "/var/run/docker.sock" in proxy_service
    assert "/var/run/docker.sock" not in sidecar_service
    assert "docker-sidecar-api:/run/docker-api" not in app_service
    assert "ports:" not in proxy_service
    assert "BIND_CONFIG: unix@/run/docker-api/docker.sock" in proxy_service
    assert 'POST: "0"' in proxy_service
    assert 'ALLOW_RESTARTS: "0"' in proxy_service
