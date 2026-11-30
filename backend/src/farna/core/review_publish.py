"""Formal forge review-decision publishing for "review every pull request".

A review run produces a verdict (approve / request changes) from a set of
findings. This module is the ONE place that:

* derives the verdict deterministically from its inputs - an explicit veto
  reason, a ``critical`` finding, or a ``request_changes`` verdict from the
  reviewer each force ``request_changes``; an explicit ``approve`` verdict or a
  non-empty ``summary`` otherwise yields ``approve``. A payload with NEITHER a
  decision NOR a summary (an unconnected or misrouted review node) is REFUSED
  rather than defaulted to ``approve``, so an unreviewed PR is never silently
  approved. The stored decision always reproduces from the inputs it records;
* maps the verdict onto a forge write: GitHub ``pr_review``
  (``APPROVE`` / ``REQUEST_CHANGES``) or GitLab ``mr_review``
  (``approve`` / ``request_changes``), so one capability serves both forges;
* records the decision WITH the inputs it was based on (the findings, the
  question-set version, the model and the tier used) plus the posted review id,
  in a :class:`PublishDecisionRecord` that re-derives from those inputs.

A refusal to post is a typed :class:`PublishRefusedError` carrying a reason -
never a silent skip. The node wrapper (:mod:`farna.core.pipeline_engine.publish_review_node`)
turns it into a run failure.
"""

from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from farna.connectors.base import ConnectorPayload

__all__ = [
    "FindingSeverity",
    "PublishDecisionRecord",
    "PublishRefusedError",
    "ReviewDecision",
    "ReviewFinding",
    "ReviewPublishInput",
    "ReviewWritePlan",
    "build_decision_record",
    "compute_inputs_digest",
    "derive_decision",
    "parse_review_input",
    "plan_review_write",
    "publish_review_decision",
    "record_from_result",
    "render_review_body",
    "verify_reproducible",
]


class ReviewDecision(enum.StrEnum):
    """The formal verdict posted to the forge."""

    APPROVE = "approve"
    REQUEST_CHANGES = "request_changes"


class FindingSeverity(enum.StrEnum):
    """Severity of a single review finding."""

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"


#: A finding at one of these severities vetoes the verdict on its own.
_VETO_SEVERITIES: frozenset[FindingSeverity] = frozenset({FindingSeverity.CRITICAL})

#: Forge -> the connector type that serves it.
_FORGE_BY_CONNECTOR: dict[str, Literal["github", "gitlab"]] = {"github": "github", "gitlab": "gitlab"}

#: GitHub review event for each verdict.
_GITHUB_REVIEW_EVENT: dict[ReviewDecision, str] = {
    ReviewDecision.APPROVE: "APPROVE",
    ReviewDecision.REQUEST_CHANGES: "REQUEST_CHANGES",
}


class PublishRefusedError(Exception):
    """The decision could not be posted to the forge.

    ``reason`` is the human-readable cause, carried verbatim into the run
    failure so a refusal is never a silent skip.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ReviewFinding(BaseModel):
    """One issue found by the review, with its location when known.

    The shipped ``pr-review-decision`` schema calls the finding text ``comment``;
    accept that key and alias it to ``message`` so the stock review agent's real
    output parses without a translation layer.
    """

    model_config = ConfigDict(extra="ignore")

    severity: FindingSeverity
    message: str = Field(min_length=1)
    file: str | None = None
    line: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _alias_comment_to_message(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("message") and data.get("comment") is not None:
            return {**data, "message": data["comment"]}
        return data


class ReviewPublishInput(BaseModel):
    """The inputs a review decision is derived from and stored with.

    ``decision`` is the reviewer's proposed verdict (optional); the EFFECTIVE
    verdict is :func:`derive_decision` over these inputs, so a critical finding
    or an explicit veto reason can override a proposed ``approve``. The
    question-set version, model and tier are recorded verbatim so the decision
    is auditable and reproducible.
    """

    model_config = ConfigDict(extra="ignore")

    findings: list[ReviewFinding] = Field(default_factory=list)
    question_set_version: str = Field(min_length=1)
    model: str = Field(min_length=1)
    tier: str = Field(min_length=1)
    decision: ReviewDecision | None = None
    summary: str = ""
    veto_reason: str | None = None

    @field_validator("decision", mode="before")
    @classmethod
    def _normalise_decision(cls, value: Any) -> Any:
        """Accept the shipped schema's ``APPROVE`` / ``REQUEST_CHANGES`` casing.

        The stock ``pr-review-decision`` schema emits uppercase verdicts, while
        this model stores the lowercase ``ReviewDecision`` value. Normalise the
        separators too so ``Request Changes`` / ``request-changes`` all resolve.
        """
        if isinstance(value, str):
            return value.strip().lower().replace("-", "_").replace(" ", "_")
        return value


class PublishDecisionRecord(BaseModel):
    """A posted review decision, stored with the inputs it was derived from."""

    model_config = ConfigDict(extra="ignore")

    forge: Literal["github", "gitlab"]
    pr_ref: dict[str, Any]
    decision: ReviewDecision
    body: str
    posted_review_id: str
    inputs: ReviewPublishInput
    inputs_digest: str


def derive_decision(inputs: ReviewPublishInput) -> ReviewDecision:
    """Derive the formal verdict from *inputs* (pure and deterministic).

    Order of precedence: an explicit veto reason, then a ``critical`` finding,
    then the reviewer's proposed ``request_changes`` verdict each force
    ``request_changes``. Otherwise the verdict is ``approve`` - but ONLY when
    there is a genuine review signal: an explicit ``decision`` or a non-empty
    ``summary``. A payload carrying neither (a disconnected or misrouted review
    node that supplied no verdict at all) is refused with
    :class:`PublishRefusedError` rather than defaulted to ``approve``, so an
    unreviewed PR is never silently approved. Because every arm reads only
    ``inputs``, the stored decision reproduces from the inputs it records.
    """
    if inputs.veto_reason and inputs.veto_reason.strip():
        return ReviewDecision.REQUEST_CHANGES
    if any(finding.severity in _VETO_SEVERITIES for finding in inputs.findings):
        return ReviewDecision.REQUEST_CHANGES
    if inputs.decision is ReviewDecision.REQUEST_CHANGES:
        return ReviewDecision.REQUEST_CHANGES
    if inputs.decision is None and not inputs.summary.strip():
        raise PublishRefusedError(
            "no review verdict to publish: the review produced no decision or summary (refusing to default to approve)",
        )
    return ReviewDecision.APPROVE


def compute_inputs_digest(inputs: ReviewPublishInput) -> str:
    """A stable sha256 over the canonical form of *inputs*.

    Used to prove a stored record was built from exactly these inputs; the
    canonical JSON (sorted keys, no whitespace) makes the digest independent of
    dict ordering.
    """
    canonical = json.dumps(inputs.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _format_finding(finding: ReviewFinding) -> str:
    """Render one finding as a bullet line, with its location when known."""
    if not finding.file:
        return f"- [{finding.severity.value}] {finding.message}"
    location = f" ({finding.file}"
    if finding.line:
        location += f":{finding.line}"
    return f"- [{finding.severity.value}] {finding.message}{location})"


def _append_findings(lines: list[str], findings: list[ReviewFinding]) -> None:
    """Append the findings block to *lines*."""
    if lines:
        lines.append("")
    lines.append("Findings:")
    lines.extend(_format_finding(finding) for finding in findings)


def render_review_body(inputs: ReviewPublishInput, decision: ReviewDecision) -> str:
    """Render the human-readable reason posted with the decision.

    The summary, an explicit veto reason and every finding are laid out so the
    posted review carries the reasons a human can audit.
    """
    lines: list[str] = []
    summary = inputs.summary.strip()
    if summary:
        lines.append(summary)
    if inputs.veto_reason and inputs.veto_reason.strip():
        lines.append(f"Veto: {inputs.veto_reason.strip()}")
    if inputs.findings:
        _append_findings(lines, inputs.findings)
    if not lines:
        lines.append(
            "No blocking findings." if decision is ReviewDecision.APPROVE else "Changes requested.",
        )
    return "\n".join(lines).strip()


def build_decision_record(
    *,
    forge: Literal["github", "gitlab"],
    pr_ref: dict[str, Any],
    inputs: ReviewPublishInput,
    posted_review_id: str,
    body: str,
) -> PublishDecisionRecord:
    """Build a :class:`PublishDecisionRecord` and prove it reproduces from inputs."""
    record = PublishDecisionRecord(
        forge=forge,
        pr_ref=dict(pr_ref),
        decision=derive_decision(inputs),
        body=body,
        posted_review_id=str(posted_review_id),
        inputs=inputs,
        inputs_digest=compute_inputs_digest(inputs),
    )
    verify_reproducible(record)
    return record


def verify_reproducible(record: PublishDecisionRecord) -> None:
    """Raise :class:`PublishRefusedError` unless *record* reproduces from its inputs."""
    if record.decision != derive_decision(record.inputs):
        raise PublishRefusedError("stored decision does not reproduce from its recorded inputs")
    if record.inputs_digest != compute_inputs_digest(record.inputs):
        raise PublishRefusedError("stored decision inputs digest does not match its inputs")


def _require_ref(pr_ref: dict[str, Any], key: str, forge: str) -> Any:
    value = pr_ref.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise PublishRefusedError(f"{forge} review target is missing required reference {key!r}")
    return value


def _build_write_payload(
    forge: Literal["github", "gitlab"],
    pr_ref: dict[str, Any],
    decision: ReviewDecision,
    body: str,
) -> tuple[str, dict[str, Any]]:
    """Map a verdict onto the (resource, data) of the forge connector write."""
    if forge == "github":
        return (
            "pr_review",
            {
                "repo": _require_ref(pr_ref, "repo", "GitHub"),
                "pull_number": _require_ref(pr_ref, "pull_number", "GitHub"),
                "event": _GITHUB_REVIEW_EVENT[decision],
                "body": body,
            },
        )
    return (
        "mr_review",
        {
            "project": _require_ref(pr_ref, "project", "GitLab"),
            "iid": _require_ref(pr_ref, "iid", "GitLab"),
            "decision": decision.value,
            "body": body,
        },
    )


def _extract_posted_review_id(result: Any) -> str | None:
    if isinstance(result, dict):
        review_id = result.get("id")
        if review_id is not None and str(review_id).strip():
            return str(review_id)
    return None


@dataclass(frozen=True)
class ReviewWritePlan:
    """The resolved forge write a publish step will perform.

    Separating the plan from the write lets the node wrap the actual connector
    call in the shared FAR-458 idempotency gate (which derives its key from
    ``resource`` + ``data``) and the conformance gate, instead of posting outside
    those guards.
    """

    forge: Literal["github", "gitlab"]
    decision: ReviewDecision
    body: str
    resource: str
    data: dict[str, Any]
    pr_ref: dict[str, Any]
    inputs: ReviewPublishInput


def plan_review_write(
    connector_type: str,
    pr_ref: dict[str, Any],
    inputs: ReviewPublishInput,
    body: str | None = None,
) -> ReviewWritePlan:
    """Resolve the forge, verdict, body and connector write payload for *inputs*.

    Raises :class:`PublishRefusedError` on an unsupported forge or a missing
    target reference, before any side effect.
    """
    forge = _FORGE_BY_CONNECTOR.get(str(connector_type or "").strip().lower())
    if forge is None:
        raise PublishRefusedError(
            f"unsupported forge {connector_type!r}: expected one of {sorted(_FORGE_BY_CONNECTOR)}",
        )
    decision = derive_decision(inputs)
    rendered_body = body if body is not None else render_review_body(inputs, decision)
    resource, data = _build_write_payload(forge, pr_ref, decision, rendered_body)
    return ReviewWritePlan(
        forge=forge,
        decision=decision,
        body=rendered_body,
        resource=resource,
        data=data,
        pr_ref=dict(pr_ref),
        inputs=inputs,
    )


def record_from_result(plan: ReviewWritePlan, result: Any) -> PublishDecisionRecord:
    """Build (and verify) the stored record from a successful connector result.

    A forge that returns no review id is a refusal: the decision cannot be
    recorded as posted.
    """
    posted_review_id = _extract_posted_review_id(result)
    if posted_review_id is None:
        raise PublishRefusedError(f"{plan.forge} did not return a review id for the posted decision")
    return build_decision_record(
        forge=plan.forge,
        pr_ref=plan.pr_ref,
        inputs=plan.inputs,
        posted_review_id=posted_review_id,
        body=plan.body,
    )


async def publish_review_decision(
    connector: Any,
    *,
    connector_type: str,
    pr_ref: dict[str, Any],
    inputs: ReviewPublishInput,
    body: str | None = None,
) -> PublishDecisionRecord:
    """Post *inputs*' formal verdict to the forge and return the stored record.

    ``connector`` is a resolved forge connector (GitHub or GitLab). A refusal -
    an unsupported forge, a missing target reference, a connector error, or a
    forge that returns no review id - raises :class:`PublishRefusedError` with
    the reason; it never silently skips.
    """
    plan = plan_review_write(connector_type, pr_ref, inputs, body)
    try:
        result = await connector.write(ConnectorPayload(resource=plan.resource, data=plan.data))
    except PublishRefusedError:
        raise
    except Exception as exc:  # any connector failure is a refusal to post
        raise PublishRefusedError(f"{plan.forge} refused the review decision: {exc}") from exc
    return record_from_result(plan, result)


def parse_review_input(payload: dict[str, Any]) -> ReviewPublishInput:
    """Validate a raw decision payload into a :class:`ReviewPublishInput`.

    Raises :class:`PublishRefusedError` (never a bare ``ValidationError``) so a
    malformed payload is a refusal with a reason rather than an opaque failure.
    """
    try:
        return ReviewPublishInput.model_validate(payload)
    except ValidationError as exc:
        raise PublishRefusedError(f"review decision inputs are invalid: {exc}") from exc
