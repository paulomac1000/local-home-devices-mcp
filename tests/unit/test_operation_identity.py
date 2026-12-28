"""Operation, idempotency, correlation, causation and trace identities stay distinct."""

from __future__ import annotations

from local_home_devices_mcp.policy import Principal, derive_identities

PRINCIPAL = Principal(subject="principal:a", scopes=frozenset({"write"}), transport="stdio")


def _ids(
    *,
    principal: Principal = PRINCIPAL,
    capability: str = "iot_set_power",
    arguments: dict[str, object] | None = None,
    target: str | None = "openbk:lamp",
    kind: str = "write",
    request_id: str = "req_1",
) -> dict[str, str | None]:
    return derive_identities(
        principal=principal,
        capability_name=capability,
        arguments=arguments or {"on": True},
        target_id=target,
        operation_kind=kind,
        request_id=request_id,
    )


def test_independent_operations_have_distinct_operation_ids() -> None:
    first = _ids(arguments={"identifier": "lamp", "state": "ON"})
    second = _ids(arguments={"identifier": "lamp", "state": "OFF"})
    assert first["operation_id"] != second["operation_id"]


def test_retry_keeps_logical_operation_and_idempotency() -> None:
    first = _ids(request_id="req_1")
    retry = _ids(request_id="req_2")
    assert first["operation_id"] == retry["operation_id"]
    assert first["idempotency_key"] == retry["idempotency_key"]


def test_request_id_does_not_change_idempotency() -> None:
    first = _ids(request_id="req_a")["idempotency_key"]
    second = _ids(request_id="req_b")["idempotency_key"]
    assert first == second


def test_trace_ids_are_unique_per_invocation() -> None:
    assert _ids()["trace_id"] != _ids()["trace_id"]


def test_correlation_groups_one_principal_target_capability() -> None:
    first = _ids(arguments={"identifier": "lamp", "state": "ON"})["correlation_id"]
    second = _ids(arguments={"identifier": "lamp", "state": "OFF"})["correlation_id"]
    assert first == second
    other_principal = Principal(
        subject="principal:b",
        scopes=frozenset({"write"}),
        transport="stdio",
    )
    assert _ids(principal=other_principal)["correlation_id"] != _ids()["correlation_id"]


def test_model_supplied_identity_is_not_trusted() -> None:
    hostile = _ids(arguments={"on": True, "operation_id": "op_attacker", "idempotency_key": "evil"})
    assert hostile["operation_id"] != "op_attacker"
    assert hostile["idempotency_key"] != "evil"


def test_reads_have_no_idempotency_key() -> None:
    ids = _ids(capability="iot_get_device_info", arguments={}, kind="read")
    assert ids["idempotency_key"] is None
    assert ids["operation_id"] == "op_req_1"


def test_operation_identity_is_deterministic_across_restart() -> None:
    first = _ids(request_id="req_1")
    restarted = _ids(request_id="req_999")
    assert first["operation_id"] == restarted["operation_id"]
    assert first["idempotency_key"] == restarted["idempotency_key"]
