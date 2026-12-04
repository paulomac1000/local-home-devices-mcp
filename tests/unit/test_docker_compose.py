from __future__ import annotations

from pathlib import Path


def test_docker_socket_mount_is_confined_to_read_only_sidecar_service() -> None:
    compose = (Path(__file__).parents[2] / "docker-compose.yml").read_text()
    app_service = compose.split("  hikvision-docker-sidecar:", maxsplit=1)[0]
    sidecar_service = compose.split("  hikvision-docker-sidecar:", maxsplit=1)[1].split(
        "\nvolumes:", maxsplit=1
    )[0]

    assert "/var/run/docker.sock" not in app_service
    assert "docker-socket-proxy" not in compose
    assert (
        "${DOCKER_ENGINE_SOCKET:-/var/run/docker.sock}:/var/run/docker.sock:ro" in sidecar_service
    )
    assert "docker-sidecar-http:/run/hikvision-sidecar" in app_service
    assert "docker-sidecar-http:/run/hikvision-sidecar" in sidecar_service
    assert "ports:" not in sidecar_service
    assert 'entrypoint: ["python", "-m", "docker_sidecar.server"]' in sidecar_service
    assert "profiles: [hikvision-docker-sidecar]" in sidecar_service
    assert "HIKVISION_DOCKER_SIDECAR_TOKEN" in sidecar_service
    assert "DOCKER_SIDECAR_ALLOW_RESTART" not in sidecar_service
