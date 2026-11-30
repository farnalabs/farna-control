"""Unit tests for the forge review-decision publishing helpers (FAR-2932)."""

import pytest

from farna.core.review_publish import (
    PublishRefusedError,
    ReviewDecision,
    ReviewFinding,
    ReviewPublishInput,
    build_decision_record,
    compute_inputs_digest,
    derive_decision,
    parse_review_input,
    publish_review_decision,
    render_review_body,
    verify_reproducible,
)


def _input(**overrides):
    base = {"question_set_version": "qs-3", "model": "gpt-x", "tier": "standard"}
    base.update(overrides)
    return ReviewPublishInput(**base)


class _FakeConnector:
    def __init__(self, *, result=None, exc=None):
        self.calls = []
        self._result = result
        self._exc = exc

    async def write(self, payload):
        self.calls.append(payload)
        if self._exc is not None:
            raise self._exc
        return self._result


# ---------------------------------------------------------------------------
# derive_decision
# ---------------------------------------------------------------------------


def test_derive_approves_with_only_non_critical_findings():
    # Non-critical findings do not force request_changes: with the reviewer's
    # explicit APPROVE verdict they yield APPROVE.
    inputs = _input(decision="approve", findings=[ReviewFinding(severity="major", message="nit")])
    assert derive_decision(inputs) is ReviewDecision.APPROVE


def test_derive_approves_on_explicit_approve_decision():
    assert derive_decision(_input(decision="approve")) is ReviewDecision.APPROVE


def test_derive_approves_on_summary_without_decision():
    # A summary proves the review ran, so an approve verdict is safe.
    assert derive_decision(_input(summary="All good")) is ReviewDecision.APPROVE


def test_derive_refuses_when_no_decision_or_summary():
    # A disconnected / misrouted review node supplies no verdict at all: never
    # default to approve an unreviewed PR.
    with pytest.raises(PublishRefusedError, match="no review verdict"):
        derive_decision(_input())


def test_derive_refuses_findings_only_without_decision_or_summary():
    # Findings alone are not a verdict - an empty-findings list is
    # indistinguishable from "the review never ran", so require a decision or
    # summary before approving.
    with pytest.raises(PublishRefusedError, match="no review verdict"):
        derive_decision(_input(findings=[ReviewFinding(severity="major", message="nit")]))


def test_derive_request_changes_on_critical_finding():
    inputs = _input(findings=[ReviewFinding(severity="critical", message="boom")])
    assert derive_decision(inputs) is ReviewDecision.REQUEST_CHANGES


def test_derive_request_changes_on_veto_reason():
    assert derive_decision(_input(veto_reason="secret leaked")) is ReviewDecision.REQUEST_CHANGES


def test_derive_respects_proposed_request_changes():
    assert derive_decision(_input(decision="request_changes")) is ReviewDecision.REQUEST_CHANGES


def test_derive_critical_overrides_proposed_approve():
    inputs = _input(decision="approve", findings=[ReviewFinding(severity="critical", message="x")])
    assert derive_decision(inputs) is ReviewDecision.REQUEST_CHANGES


# ---------------------------------------------------------------------------
# digest / reproducibility
# ---------------------------------------------------------------------------


def test_digest_is_stable_for_equal_inputs():
    a = _input(findings=[ReviewFinding(severity="major", message="m", file="a.py", line=3)])
    b = _input(findings=[ReviewFinding(severity="major", message="m", file="a.py", line=3)])
    assert compute_inputs_digest(a) == compute_inputs_digest(b)


def test_record_reproduces_from_its_inputs():
    inputs = _input(findings=[ReviewFinding(severity="critical", message="boom")])
    record = build_decision_record(
        forge="github",
        pr_ref={"repo": "o/r", "pull_number": 1},
        inputs=inputs,
        posted_review_id="42",
        body="reason",
    )
    assert record.decision is ReviewDecision.REQUEST_CHANGES
    assert record.inputs_digest == compute_inputs_digest(inputs)
    verify_reproducible(record)  # must not raise


def test_verify_reproducible_rejects_tampered_decision():
    record = build_decision_record(
        forge="gitlab",
        pr_ref={"project": "g/p", "iid": 2},
        inputs=_input(decision="approve"),
        posted_review_id="9",
        body="ok",
    )
    tampered = record.model_copy(update={"decision": ReviewDecision.REQUEST_CHANGES})
    with pytest.raises(PublishRefusedError, match="does not reproduce"):
        verify_reproducible(tampered)


# ---------------------------------------------------------------------------
# body rendering
# ---------------------------------------------------------------------------


def test_render_body_lists_summary_and_findings():
    inputs = _input(
        summary="Overall fine",
        findings=[ReviewFinding(severity="major", message="rename me", file="a.py", line=3)],
    )
    body = render_review_body(inputs, ReviewDecision.REQUEST_CHANGES)
    assert "Overall fine" in body
    assert "[major] rename me (a.py:3)" in body


# ---------------------------------------------------------------------------
# shipped pr-review-decision contract
# ---------------------------------------------------------------------------


def _shipped_review_schema() -> dict:
    from farna.core.seed_data.library_schemas import SCHEMAS

    return next(s for s in SCHEMAS if s["name"] == "pr-review-decision")["definition"]


def test_parse_accepts_shipped_pr_review_decision_shape():
    schema = _shipped_review_schema()
    # Pin the SHAPE this parser must accept: uppercase verdict, finding key `comment`.
    assert set(schema["properties"]["decision"]["enum"]) == {"APPROVE", "REQUEST_CHANGES"}
    assert "comment" in schema["properties"]["findings"]["items"]["properties"]

    payload = {
        "decision": "REQUEST_CHANGES",
        "summary": "Needs work",
        "findings": [
            {"severity": "critical", "file": "a.py", "line": 2, "comment": "boom"},
            {"severity": "minor", "comment": "nit"},
        ],
        "question_set_version": "qs-3",
        "model": "gpt-x",
        "tier": "standard",
    }
    parsed = parse_review_input(payload)

    assert parsed.decision is ReviewDecision.REQUEST_CHANGES
    assert parsed.findings[0].message == "boom"
    assert parsed.findings[1].message == "nit"
    assert derive_decision(parsed) is ReviewDecision.REQUEST_CHANGES


def test_parse_accepts_uppercase_approve():
    parsed = parse_review_input(
        {
            "decision": "APPROVE",
            "summary": "Looks good",
            "findings": [],
            "question_set_version": "qs-3",
            "model": "gpt-x",
            "tier": "standard",
        },
    )
    assert parsed.decision is ReviewDecision.APPROVE


# ---------------------------------------------------------------------------
# publish_review_decision (forge mapping + refusal paths)
# ---------------------------------------------------------------------------


async def test_publish_github_maps_to_pr_review():
    connector = _FakeConnector(result={"id": 7, "state": "CHANGES_REQUESTED"})
    inputs = _input(findings=[ReviewFinding(severity="critical", message="boom")])
    record = await publish_review_decision(
        connector,
        connector_type="github",
        pr_ref={"repo": "o/r", "pull_number": 5},
        inputs=inputs,
    )
    assert connector.calls[0].resource == "pr_review"
    assert connector.calls[0].data["event"] == "REQUEST_CHANGES"
    assert connector.calls[0].data["pull_number"] == 5
    assert record.forge == "github"
    assert record.posted_review_id == "7"


async def test_publish_gitlab_maps_to_mr_review():
    connector = _FakeConnector(result={"id": 88, "decision": "approve"})
    record = await publish_review_decision(
        connector,
        connector_type="gitlab",
        pr_ref={"project": "g/p", "iid": 3},
        inputs=_input(decision="approve"),
    )
    assert connector.calls[0].resource == "mr_review"
    assert connector.calls[0].data["decision"] == "approve"
    assert record.forge == "gitlab"
    assert record.posted_review_id == "88"


async def test_publish_unsupported_forge_refuses():
    with pytest.raises(PublishRefusedError, match="unsupported forge"):
        await publish_review_decision(
            _FakeConnector(),
            connector_type="bitbucket",
            pr_ref={},
            inputs=_input(),
        )


async def test_publish_connector_error_is_refusal_with_reason():
    connector = _FakeConnector(exc=RuntimeError("403 missing scope"))
    with pytest.raises(PublishRefusedError, match="403 missing scope"):
        await publish_review_decision(
            connector,
            connector_type="github",
            pr_ref={"repo": "o/r", "pull_number": 1},
            inputs=_input(decision="approve"),
        )


async def test_publish_missing_review_id_refuses():
    connector = _FakeConnector(result={"state": "APPROVED"})
    with pytest.raises(PublishRefusedError, match="did not return a review id"):
        await publish_review_decision(
            connector,
            connector_type="github",
            pr_ref={"repo": "o/r", "pull_number": 1},
            inputs=_input(decision="approve"),
        )


async def test_publish_missing_target_ref_refuses():
    connector = _FakeConnector(result={"id": 1})
    with pytest.raises(PublishRefusedError, match="pull_number"):
        await publish_review_decision(
            connector,
            connector_type="github",
            pr_ref={"repo": "o/r"},
            inputs=_input(decision="approve"),
        )
