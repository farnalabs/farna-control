"""FAR-1694 fail-closed coverage for ``escalate`` guardrails.

An ``escalate`` guardrail has no suspension primitive at a synchronous seam,
so it must fail closed exactly like ``block`` — including when its regex
detector cannot compile and when a required capability is absent/unknown.
"""

from __future__ import annotations

import uuid

import pytest

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.guardrails import (
    GuardrailConfigError,
    evaluate_guardrails,
    non_conformant_blocking_guardrails,
    run_interception_pass_async,
)
from farna.core.guardrails.conformance import evaluate_conformance

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_MALFORMED_PATTERN = "SECRET_[A-Z0-9{"


def _guardrail(
    *,
    name: str = "g_escalate",
    action: str = "escalate",
    pattern: object = r"SECRET_[A-Z0-9]{8}",
    required_capabilities: list[str] | None = None,
) -> CheckDefinition:
    config: dict[str, object] = {
        "action": action,
        "interception_point": "input",
        "type": "regex",
        "field": "body",
        "pattern": pattern,
    }
    if required_capabilities is not None:
        config["required_capabilities"] = required_capabilities
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        name=name,
        check_type=CheckType.GUARDRAIL,
        config=config,
        failure_behaviour="warn",
    )


def test_escalate_uncompilable_regex_raises_at_sync_seam() -> None:
    bad = _guardrail(name="escalate-bad-regex", pattern=_MALFORMED_PATTERN)

    with pytest.raises(GuardrailConfigError, match="does not compile"):
        evaluate_guardrails(CheckEngine(), [bad], {"body": "clean"})


def test_escalate_non_string_pattern_raises_at_sync_seam() -> None:
    bad = _guardrail(name="escalate-non-string", pattern=123)

    with pytest.raises(GuardrailConfigError, match="must be a string"):
        evaluate_guardrails(CheckEngine(), [bad], {"body": "clean"})


async def test_escalate_uncompilable_regex_fails_closed_in_async_pass() -> None:
    bad = _guardrail(name="escalate-bad-regex", pattern=_MALFORMED_PATTERN)

    outcome = await run_interception_pass_async(
        CheckEngine(),
        [bad],
        {"body": "clean"},
        timeout_seconds=5.0,
    )

    assert outcome.blocked is True
    assert outcome.blocking_check_name == "escalate-bad-regex"
    assert "mechanism error" in outcome.block_message


def test_evaluate_conformance_escalate_fail_closed_absent() -> None:
    guardrail = _guardrail(name="g_escalate_absent", required_capabilities=["read"])

    result = evaluate_conformance([guardrail], {"read": False})

    assert result.blocked is True
    assert result.state == "absent"
    assert result.review_id == "guardrail_conformance_g_escalate_absent"
    assert result.detail
    assert "read" in result.detail


def test_evaluate_conformance_escalate_fail_closed_unknown() -> None:
    guardrail = _guardrail(name="g_escalate_unknown", required_capabilities=["read"])

    result = evaluate_conformance([guardrail], {"read": None})

    assert result.blocked is True
    assert result.state == "unknown"
    assert result.review_id == "guardrail_conformance_g_escalate_unknown"


def test_evaluate_conformance_escalate_present_continues() -> None:
    guardrail = _guardrail(name="g_escalate_present", required_capabilities=["read"])

    result = evaluate_conformance([guardrail], {"read": True})

    assert result.blocked is False
    assert result.state == "present"


def test_non_conformant_blocking_guardrails_includes_escalate() -> None:
    guardrail = _guardrail(name="g_escalate", required_capabilities=["read"])

    absent = non_conformant_blocking_guardrails([guardrail], {"read": False})
    unknown = non_conformant_blocking_guardrails([guardrail], {"read": None})

    assert [g.name for g, _derivation in absent] == ["g_escalate"]
    assert absent[0][1].state == "absent"
    assert [g.name for g, _derivation in unknown] == ["g_escalate"]
    assert unknown[0][1].state == "unknown"


def test_non_conformant_blocking_guardrails_escalate_satisfied_not_reported() -> None:
    guardrail = _guardrail(name="g_escalate", required_capabilities=["read"])

    assert not non_conformant_blocking_guardrails([guardrail], {"read": True})
