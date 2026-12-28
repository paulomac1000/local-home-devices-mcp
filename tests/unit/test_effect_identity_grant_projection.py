"""The real pilot_grant_token must not change a logical effect identity."""

from __future__ import annotations

from local_home_devices_mcp.effect_identity import canonical_effect_identity


def _identity(**overrides: object) -> str:
    arguments: dict[str, object] = {"identifier": "lamp", "state": "ON", "channel": 1}
    arguments.update(overrides)
    return canonical_effect_identity("openbk:lamp", "iot_set_power", arguments)


def test_real_pilot_grant_token_rotation_keeps_identity() -> None:
    assert _identity(pilot_grant_token="a" * 32) == _identity(pilot_grant_token="b" * 64)


def test_request_id_and_timeout_keep_identity() -> None:
    base = _identity()
    assert base == _identity(request_id="req_2")
    assert base == _identity(timeout_seconds=1)
    assert base == _identity(timeout_seconds=99, pilot_grant_token="c" * 40)


def test_effect_bearing_values_change_identity() -> None:
    assert _identity() != _identity(state="OFF")
    assert _identity() != _identity(channel=2)
    # identifier is a selector alias only; the bound target is the effect identity
    assert _identity() == _identity(identifier="fan")


def test_whitespace_in_payload_is_significant() -> None:
    first = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": " ON "}
    )
    second = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    assert first != second


def test_defaults_and_aliases_share_the_same_effect_identity() -> None:
    """An explicit default and an omitted argument are the same physical effect."""
    explicit = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON", "channel": 1}
    )
    omitted = canonical_effect_identity(
        "openbk:lamp", "iot_set_power", {"identifier": "lamp", "state": "ON"}
    )
    assert explicit == omitted


def test_unlisted_capability_keeps_effect_arguments() -> None:
    first = canonical_effect_identity("t", "custom_write", {"foo": "bar", "pilot_grant_token": "x"})
    second = canonical_effect_identity("t", "custom_write", {"foo": "bar"})
    assert first == second
