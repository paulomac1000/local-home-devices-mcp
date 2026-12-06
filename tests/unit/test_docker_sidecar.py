from __future__ import annotations

import json
import time

import pytest


def test_unknown_target_and_arbitrary_path_are_rejected() -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    deadline = time.monotonic() + 10
    with pytest.raises(InvalidRequest):
        parse_request({"operation": "status", "target": "other-container", "deadline": deadline})
    with pytest.raises(InvalidRequest):
        parse_request(
            {
                "operation": "GET",
                "target": "hikvision-doorbell",
                "path": "/containers/other/json",
                "deadline": deadline,
            }
        )


def test_sidecar_request_parses_relative_duration_into_seconds() -> None:
    from docker_sidecar.contract import parse_request

    request = parse_request(
        {
            "operation": "logs",
            "target": "hikvision-doorbell",
            "deadline": time.monotonic() + 10,
            "since": "30s",
            "tail": 20,
        }
    )

    assert request.since_seconds == 30


def test_restart_is_not_a_supported_sidecar_operation() -> None:
    from docker_sidecar.contract import InvalidRequest, parse_request

    with pytest.raises(InvalidRequest):
        parse_request(
            {
                "operation": "restart",
                "target": "hikvision-doorbell",
                "deadline": time.monotonic() + 10,
            }
        )


def test_status_is_scoped_to_the_fixed_container() -> None:
    from docker_sidecar.contract import parse_request
    from docker_sidecar.service import ContainerState, DockerOperations

    class FixtureDocker:
        def inspect(self, container: str, *, deadline: float) -> ContainerState:
            assert container == "hikvision-doorbell"
            assert deadline > time.monotonic()
            return {"running": True, "status": "running", "health": "healthy"}

    operations = DockerOperations(FixtureDocker())
    request = parse_request(
        {
            "operation": "status",
            "target": "hikvision-doorbell",
            "deadline": time.monotonic() + 10,
        }
    )

    assert operations.execute(request) == {
        "running": True,
        "status": "running",
        "started_at": "",
        "health": "healthy",
    }


def test_logs_are_event_allowlisted_and_byte_bounded() -> None:
    from docker_sidecar.contract import parse_request
    from docker_sidecar.service import ContainerState, DockerOperations

    class FixtureDocker:
        def inspect(self, container: str, *, deadline: float) -> ContainerState:
            raise AssertionError("logs operation must not inspect status")

        def logs(
            self,
            container: str,
            duration_seconds: int,
            tail: int,
            *,
            deadline: float,
        ) -> list[dict[str, str]]:
            assert (container, duration_seconds, tail) == ("hikvision-doorbell", 30, 200)
            assert deadline > time.monotonic()
            return [
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:00Z",
                    "message": "Private line",
                },
                {
                    "stream": "stderr",
                    "timestamp": "2026-12-04T10:00:01Z",
                    "message": "Authorization: Bearer topsecret",
                },
                {
                    "stream": "stdout",
                    "timestamp": "2026-12-04T10:00:02Z",
                    "message": "Doorbell ringing",
                },
                *(
                    [
                        {
                            "stream": "stdout",
                            "timestamp": "2026-12-04T10:00:03Z",
                            "message": "Motion detected from Gate",
                        }
                    ]
                    * 6000
                ),
            ]

    operations = DockerOperations(FixtureDocker())
    request = parse_request(
        {
            "operation": "logs",
            "target": "hikvision-doorbell",
            "deadline": time.monotonic() + 10,
            "since": "30s",
            "tail": 200,
        }
    )

    result = operations.execute(request)
    events = result["events"]
    assert len(json.dumps(events, separators=(",", ":")).encode()) <= 65536
    assert all(set(event) == {"event", "timestamp"} for event in events)
    assert all("Private line" not in json.dumps(events) for event in events)
    assert "topsecret" not in json.dumps(events)
    assert any(event["event"] == "Doorbell ringing" for event in events)
    assert any(event["event"] == "Motion detected from Gate" for event in events)
