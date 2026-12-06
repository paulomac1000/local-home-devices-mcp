from __future__ import annotations

import time

from docker_sidecar.contract import parse_request
from docker_sidecar.service import ContainerState, DockerOperations


def test_validated_request_preserves_invocation_deadline() -> None:
    deadline = time.monotonic() + 10

    request = parse_request(
        {
            "operation": "status",
            "target": "hikvision-doorbell",
            "deadline": deadline,
        }
    )

    assert request.deadline == deadline


def test_docker_operation_forwards_original_deadline() -> None:
    deadline = time.monotonic() + 10

    class FixtureDocker:
        def __init__(self) -> None:
            self.observed_deadlines: list[float] = []

        def inspect(self, container: str, *, deadline: float) -> ContainerState:
            self.observed_deadlines.append(deadline)
            return {
                "running": True,
                "status": "running",
                "started_at": "2026-12-04T10:00:00Z",
                "health": "healthy",
            }

        def logs(
            self,
            container: str,
            duration_seconds: int,
            tail: int,
            *,
            deadline: float,
        ) -> list[dict[str, str]]:
            raise AssertionError("status operation must not fetch logs")

    client = FixtureDocker()
    request = parse_request(
        {
            "operation": "status",
            "target": "hikvision-doorbell",
            "deadline": deadline,
        }
    )

    DockerOperations(client).execute(request)

    assert client.observed_deadlines == [deadline]
