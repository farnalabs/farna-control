"""GraphValidator gate for the pipeline config_json endpoint-profile selection."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from farna.core.graph_validator import GraphValidator, ValidationResult
from tests.unit.graph_validator._helpers import codes_of, session_returning, snapshot

_VALID_GRAPH: dict[str, Any] = {"nodes": [{"id": "A"}], "edges": []}
_VALID_PROFILE: dict[str, Any] = {
    "endpoint_profile": {
        "profile": "gateway",
        "base_url": "https://gateway.example.test",
    }
}
_INVALID_PROFILE: dict[str, Any] = {
    "endpoint_profile": {
        "profile": "gateway",
        "base_url": "http://example.com",
    }
}


def _snapshot_with_config(config: Any) -> Any:
    snap = snapshot(_VALID_GRAPH, created_at=datetime(2027, 1, 1, tzinfo=UTC))
    snap.config_json = config
    return snap


def test_direct_endpoint_profile_check_reports_the_named_error_code() -> None:
    result = ValidationResult()
    GraphValidator._check_endpoint_profile_config(_INVALID_PROFILE, result)
    assert result.is_valid is False
    assert result.issues[0].code == "ENDPOINT_PROFILE_CONFIG_INVALID"
    assert "endpoint_profile.invalid_endpoint" in result.issues[0].message

    valid = ValidationResult()
    GraphValidator._check_endpoint_profile_config(_VALID_PROFILE, valid)
    assert valid.is_valid
    valid_absent = ValidationResult()
    GraphValidator._check_endpoint_profile_config({}, valid_absent)
    assert valid_absent.is_valid


async def test_validate_definition_rejects_an_invalid_endpoint_profile() -> None:
    result = await GraphValidator().validate_definition(
        _VALID_GRAPH,
        session_returning([]),
        pipeline_config=_INVALID_PROFILE,
    )
    assert not result.is_valid
    assert "ENDPOINT_PROFILE_CONFIG_INVALID" in codes_of(result)


async def test_validate_for_run_reads_the_endpoint_profile_from_snapshot_config() -> None:
    invalid = await GraphValidator().validate_for_run(
        _snapshot_with_config(_INVALID_PROFILE),
        {},
        session_returning([]),
    )
    assert "ENDPOINT_PROFILE_CONFIG_INVALID" in codes_of(invalid)

    valid = await GraphValidator().validate_for_run(
        _snapshot_with_config(_VALID_PROFILE),
        {},
        session_returning([]),
    )
    assert "ENDPOINT_PROFILE_CONFIG_INVALID" not in codes_of(valid)
