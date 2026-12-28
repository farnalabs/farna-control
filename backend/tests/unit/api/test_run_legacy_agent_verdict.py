"""Unit tests for the legacy agent-verdict projection on run outputs (FAR-3568)."""

from __future__ import annotations

from farna.api.routes.runs import _extract_legacy_agent_verdict


def test_legacy_verdict_ignores_missing_or_non_dict_outputs() -> None:
    assert _extract_legacy_agent_verdict(None) is None
    assert _extract_legacy_agent_verdict({"node": "not-a-dict"}) is None


def test_legacy_verdict_reads_direct_and_nested_agent_failure() -> None:
    direct = {"agent_status": "failed"}
    nested = {"output": {"agent_outcome": "failed"}}
    assert _extract_legacy_agent_verdict({"n1": direct}) == "failed"
    assert _extract_legacy_agent_verdict({"n1": nested}) == "failed"


def test_legacy_verdict_ignores_generic_status_field() -> None:
    assert _extract_legacy_agent_verdict({"n1": {"status": "failed"}}) is None
