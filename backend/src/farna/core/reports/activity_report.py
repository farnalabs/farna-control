"""Agent activity report: a period view of what agents did and how it is known.

The report answers "what did the agents change this period, under which model
and policy, and who approved it" from Farna Control's own run records. It is a
product surface, not a pipeline: every fact is read from a row Farna Control
already observed, and the report never reaches into an agent runtime or invents a field.

Provenance is a first-class field of the report (FAR-2924). Every fact carries
one of three grades:

* :data:`PROVENANCE_OBSERVED` — Farna Control itself recorded the value (a run status,
  the model and policy pinned into the run's immutable snapshot, an autonomy
  decision on the audit chain, a human decision on a HITL claim).
* :data:`PROVENANCE_DERIVED` — the value is computed from observed rows (the
  terminal classification verdict, the summary counts, the section buckets).
* :data:`PROVENANCE_SELF_REPORTED` — the value is the agent's own account of
  what it did. The pull-request URLs in ``run_classification`` are harvested
  from the agent's output and are never verified against an SCM of record, so
  they stay self-reported and :class:`Fact` refuses to surface them as observed.
  The run record carries no commit reference; that is listed in the gaps.

The report is also honest about what it cannot see: :func:`build_gaps` lists the
fields that were unobservable in the period and why.

The same generator backs both the on-demand API view and a scheduled export
(registered as report type ``activity`` in
:mod:`farna.core.reports.scheduler`), so a scheduled export and an on-demand
view of the same period carry the same content.
"""

from __future__ import annotations

import csv
import html
import io
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.email_service import EmailSendingError, send_email
from farna.settings import get_settings

PROVENANCE_OBSERVED = "observed"
PROVENANCE_DERIVED = "derived"
PROVENANCE_SELF_REPORTED = "self_reported"

PROVENANCE_GRADES: frozenset[str] = frozenset({PROVENANCE_OBSERVED, PROVENANCE_DERIVED, PROVENANCE_SELF_REPORTED})

_SUPPORTED_FORMATS: frozenset[str] = frozenset({"json", "csv"})
_DEFAULT_PERIOD_DAYS = 7
_MAX_PERIOD_DAYS = 366
_FAILED_STATUSES: frozenset[str] = frozenset({"failed", "stalled", "compensation_failed"})
#: Statuses that mean a guardrail/eval gate (the policy in force) stopped or
#: escalated the work rather than the agent failing on its own.
_POLICY_STOP_STATUSES: frozenset[str] = frozenset({"eval_failed"})
#: Decision vocabulary on ``hitl_claims`` (mirrors ck_hitl_claims_decision).
_DECISION_APPROVED = "approved"
_DECISION_REJECTED = "rejected"
_DECISION_MANUAL = "deliver_manual"


class ProvenanceError(ValueError):
    """A fact was asked to render at a provenance grade it does not hold."""


@dataclass(frozen=True, slots=True)
class Fact:
    """One reported value plus the grade that says how it is known.

    ``as_observed`` is the only accessor that returns the raw value, and it
    raises unless the fact is genuinely observed. That is the structural guard
    behind the acceptance rule "a self-reported field cannot render as
    observed": the PR links are self-reported, so asking this report for their
    observed value fails loudly instead of mislabelling the agent's claim.
    """

    value: Any
    provenance: str
    source: str

    def __post_init__(self) -> None:
        if self.provenance not in PROVENANCE_GRADES:
            raise ProvenanceError(f"unknown provenance grade: {self.provenance!r}")
        if not self.source:
            raise ProvenanceError("a fact must name its source")

    def as_observed(self) -> Any:
        if self.provenance != PROVENANCE_OBSERVED:
            raise ProvenanceError(f"fact from {self.source!r} is {self.provenance}, not observed")
        return self.value

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "provenance": self.provenance, "source": self.source}


def make_fact(value: Any, provenance: str, source: str) -> dict[str, Any]:
    """Build a serialised, provenance-graded fact."""
    return Fact(value=value, provenance=provenance, source=source).to_dict()


@dataclass(frozen=True, slots=True)
class _LoadedRun:
    """A run and its snapshot with the fact sources extracted once."""

    run: Any
    snapshot: Any

    @property
    def run_id(self) -> uuid.UUID:
        return uuid.UUID(str(self.run.id))


@dataclass(frozen=True, slots=True)
class _Approval:
    claim: Any
    account: Any | None


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _classification(run: Any) -> Mapping[str, Any]:
    record = getattr(run, "run_classification", None)
    return record if isinstance(record, Mapping) else {}


def _pins(snapshot: Any, attribute: str) -> list[Any]:
    value = getattr(snapshot, attribute, None)
    return value if isinstance(value, list) else []


def _model_ids(snapshot: Any) -> list[str]:
    return sorted({str(pin["model_id"]) for pin in _pins(snapshot, "model_backend_pins_json") if isinstance(pin, Mapping) and pin.get("model_id")})


def _policy_in_force(snapshot: Any) -> dict[str, Any]:
    guardrails = _pins(snapshot, "guardrail_pins_json")
    policy_gates = _pins(snapshot, "policy_gate_pins_json")
    return {
        "guardrails": make_fact(guardrails, PROVENANCE_OBSERVED, "pipeline_snapshots.guardrail_pins_json"),
        "policy_gates": make_fact(policy_gates, PROVENANCE_OBSERVED, "pipeline_snapshots.policy_gate_pins_json"),
        "guardrail_count": make_fact(len(guardrails), PROVENANCE_DERIVED, "count of pinned guardrails"),
        "policy_gate_count": make_fact(len(policy_gates), PROVENANCE_DERIVED, "count of pinned policy gates"),
        "autonomy_default": make_fact(
            getattr(snapshot, "default_autonomy_level", None),
            PROVENANCE_OBSERVED,
            "pipeline_snapshots.default_autonomy_level",
        ),
        "autonomy_ceiling": make_fact(
            getattr(snapshot, "max_autonomy_level", None),
            PROVENANCE_OBSERVED,
            "pipeline_snapshots.max_autonomy_level",
        ),
    }


def _autonomy_by_run(events: Iterable[Any]) -> dict[uuid.UUID, Mapping[str, Any]]:
    """Map each run to its LATEST autonomy decision (events are pre-sorted)."""
    latest: dict[uuid.UUID, Mapping[str, Any]] = {}
    for event in events:
        payload = getattr(event, "payload_json", None)
        resource_id = getattr(event, "resource_id", None)
        if isinstance(payload, Mapping) and isinstance(resource_id, uuid.UUID):
            latest[resource_id] = payload
    return latest


def _autonomy_fact(run_id: uuid.UUID, autonomy: Mapping[uuid.UUID, Mapping[str, Any]]) -> dict[str, Any]:
    payload = autonomy.get(run_id)
    if payload is None:
        return make_fact(None, PROVENANCE_OBSERVED, "audit_events: no run.autonomy_level_applied event")
    return make_fact(
        {
            "level": payload.get("autonomy_level"),
            "gate_outcome": payload.get("gate_outcome"),
            "human_only": payload.get("human_only"),
        },
        PROVENANCE_OBSERVED,
        "audit_events:run.autonomy_level_applied",
    )


def _delivery_fact(run: Any) -> dict[str, Any]:
    record = _classification(run)
    # The URLs, the commit references and the confidence are the agent's own
    # report. Nothing cross-checks them against an SCM, so they are graded
    # self-reported and can never be surfaced as observed.
    return make_fact(
        {
            "pr_urls": list(record.get("delivered_pr_urls") or []),
            "delivery_confidence": record.get("delivery_confidence"),
            "pr_url_provenance": dict(record.get("pr_url_provenance") or {}),
        },
        PROVENANCE_SELF_REPORTED,
        "runs.run_classification.delivered_pr_urls (agent output, unverified against an SCM)",
    )


def _change_fact(run: Any) -> dict[str, Any]:
    record = _classification(run)
    return make_fact(
        {
            "classification_value": record.get("value"),
            "classification_reason": record.get("reason"),
        },
        PROVENANCE_DERIVED,
        "runs.run_classification (Farna Control's classifier over observed run data)",
    )


def _run_row(loaded: _LoadedRun, autonomy: Mapping[uuid.UUID, Mapping[str, Any]]) -> dict[str, Any]:
    run = loaded.run
    change = _change_fact(run)
    return {
        "run_id": make_fact(str(run.id), PROVENANCE_OBSERVED, "runs.id"),
        "run_number": make_fact(run.run_number, PROVENANCE_OBSERVED, "runs.run_number"),
        "pipeline_id": make_fact(str(run.pipeline_id), PROVENANCE_OBSERVED, "runs.pipeline_id"),
        "status": make_fact(run.status, PROVENANCE_OBSERVED, "runs.status"),
        "trigger_type": make_fact(run.trigger_type, PROVENANCE_OBSERVED, "runs.trigger_type"),
        "created_at": make_fact(_iso(getattr(run, "created_at", None)), PROVENANCE_OBSERVED, "runs.created_at"),
        "completed_at": make_fact(_iso(getattr(run, "completed_at", None)), PROVENANCE_OBSERVED, "runs.completed_at"),
        "error_code": make_fact(getattr(run, "error_code", None), PROVENANCE_OBSERVED, "runs.error_code"),
        "change": change,
        "delivery": _delivery_fact(run),
        "model": make_fact(_model_ids(loaded.snapshot), PROVENANCE_OBSERVED, "pipeline_snapshots.model_backend_pins_json"),
        "autonomy": _autonomy_fact(run.id, autonomy),
        "policy": _policy_in_force(loaded.snapshot),
        # There is no platform-side commit-to-run link yet, so the row links to
        # the run and surfaces the agent-reported commit refs in ``delivery``.
        "links": make_fact(
            {"run": f"/runs/{run.id}", "commit_links_available": False},
            PROVENANCE_DERIVED,
            "run id",
        ),
    }


def _approval_row(approval: _Approval) -> dict[str, Any]:
    claim = approval.claim
    account = approval.account
    approver = None
    if account is not None:
        approver = {
            "account_id": str(account.id),
            "display_name": account.display_name,
            "email": account.email,
        }
    return {
        "run_id": make_fact(str(claim.run_id), PROVENANCE_OBSERVED, "hitl_claims.run_id"),
        "review_id": make_fact(claim.review_id, PROVENANCE_OBSERVED, "hitl_claims.review_id"),
        "decision": make_fact(claim.decision, PROVENANCE_OBSERVED, "hitl_claims.decision"),
        "decided_at": make_fact(_iso(claim.decision_at), PROVENANCE_OBSERVED, "hitl_claims.decision_at"),
        "approver": make_fact(approver, PROVENANCE_OBSERVED, "accounts (hitl_claims.decided_by)"),
        "links": make_fact({"run": f"/runs/{claim.run_id}"}, PROVENANCE_DERIVED, "run id"),
    }


def _observed_fact(fact: Mapping[str, Any]) -> Any:
    """Read a fact's value, asserting it is genuinely observed.

    Section membership keys off observed run facts (the run id, its status); if
    one were ever mislabelled the section would silently mis-sort. Routing the
    read through :meth:`Fact.as_observed` turns that into a loud failure.
    """
    return Fact(value=fact["value"], provenance=fact["provenance"], source=fact["source"]).as_observed()


def _compact(run_row: Mapping[str, Any], *, category: str) -> dict[str, Any]:
    _observed_fact(run_row["run_id"])
    return {
        "run_id": run_row["run_id"],
        "run_number": run_row["run_number"],
        "status": run_row["status"],
        "error_code": run_row["error_code"],
        "created_at": run_row["created_at"],
        "change": run_row["change"],
        "delivery": run_row["delivery"],
        "category": make_fact(category, PROVENANCE_DERIVED, "activity report section derivation"),
        "links": run_row["links"],
    }


def build_gaps(
    runs: Sequence[_LoadedRun],
    approval_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """List what the report could not observe in this period, and why."""
    gaps: list[dict[str, Any]] = []
    missing_model = [str(item.run_id) for item in runs if not _model_ids(item.snapshot)]
    if missing_model:
        gaps.append(
            {
                "field": "model",
                "reason": "the run snapshot carries no model-backend pins (agent nodes with no bound model, or a pre-pin snapshot)",
                "run_count": len(missing_model),
                "run_ids": missing_model[:50],
                "provenance_grade_of_gap": PROVENANCE_OBSERVED,
            }
        )
    missing_policy = [str(item.run_id) for item in runs if not _pins(item.snapshot, "guardrail_pins_json") and not _pins(item.snapshot, "policy_gate_pins_json")]
    if missing_policy:
        gaps.append(
            {
                "field": "policy",
                "reason": "the snapshot carries no guardrail or policy-gate pins (nothing pinned, or a snapshot predating the pin columns)",
                "run_count": len(missing_policy),
                "run_ids": missing_policy[:50],
                "provenance_grade_of_gap": PROVENANCE_OBSERVED,
            }
        )
    with_pr_claims = [str(item.run_id) for item in runs if _classification(item.run).get("delivered_pr_urls")]
    if with_pr_claims:
        gaps.append(
            {
                "field": "delivery.pr_urls",
                "reason": "agent-reported pull-request URLs, never verified against an SCM of record; graded self-reported",
                "run_count": len(with_pr_claims),
                "run_ids": with_pr_claims[:50],
                "provenance_grade_of_gap": PROVENANCE_OBSERVED,
            }
        )
    if not approval_rows:
        gaps.append(
            {
                "field": "approvals",
                "reason": "no human decision was recorded in this period (an autonomous run never reaches a HITL gate, and an auto-approved gate has no human approver)",
                "run_count": 0,
                "run_ids": [],
                "provenance_grade_of_gap": PROVENANCE_OBSERVED,
            }
        )
    gaps.append(
        {
            "field": "commit_links",
            "reason": "the run record carries no commit reference and there is no platform-side commit-to-run link; only agent-reported pull-request URLs exist, so the row links to its run",
            "run_count": 0,
            "run_ids": [],
            "provenance_grade_of_gap": PROVENANCE_OBSERVED,
        }
    )
    gaps.append(
        {
            "field": "history",
            "reason": "only retained run rows appear; runs purged by retention are outside this report",
            "run_count": 0,
            "run_ids": [],
            "provenance_grade_of_gap": PROVENANCE_OBSERVED,
        }
    )
    return gaps


def _status_of(row: Mapping[str, Any]) -> Any:
    status = row.get("status")
    return _observed_fact(status) if isinstance(status, Mapping) else None


def build_activity_report(
    runs: Sequence[_LoadedRun],
    approvals: Sequence[_Approval],
    autonomy_events: Sequence[Any],
    *,
    organisation_id: uuid.UUID,
    date_from: datetime,
    date_to: datetime,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """Assemble the report from already-loaded rows (pure, no I/O)."""
    autonomy = _autonomy_by_run(autonomy_events)
    run_rows = [_run_row(item, autonomy) for item in runs]
    approval_rows = [_approval_row(item) for item in approvals]

    failures = [_compact(row, category="failed") for row in run_rows if _status_of(row) in _FAILED_STATUSES]
    policy_stops = [_compact(row, category="refused_by_policy") for row in run_rows if _status_of(row) in _POLICY_STOP_STATUSES]
    refusals = [_compact(row, category="refused") for row in run_rows if (row.get("change") or {}).get("value", {}).get("classification_value") == "excluded"]
    escalations = [_compact(row, category="escalated") for row in run_rows if isinstance((row.get("autonomy") or {}).get("value"), Mapping) and (row["autonomy"]["value"] or {}).get("gate_outcome") == "fired"]
    changed = [_compact(row, category="changed") for row in run_rows if (row.get("change") or {}).get("value", {}).get("classification_value") == "delivered"]

    summary = {
        "total_runs": make_fact(len(run_rows), PROVENANCE_DERIVED, "count of retained runs in the period"),
        "runs_failed": make_fact(len(failures), PROVENANCE_DERIVED, "runs with a failed-family terminal status"),
        "changes_made": make_fact(len(changed), PROVENANCE_DERIVED, "runs classified delivered"),
        "changes_refused": make_fact(len(refusals), PROVENANCE_DERIVED, "runs whose classification verdict is excluded"),
        "policy_stops": make_fact(len(policy_stops), PROVENANCE_DERIVED, "runs stopped by a guardrail/eval gate"),
        "escalations": make_fact(len(escalations), PROVENANCE_DERIVED, "runs whose autonomy gate outcome was fired to a human"),
        "approvals": make_fact(len(approval_rows), PROVENANCE_DERIVED, "human HITL decisions recorded in the period"),
    }

    return {
        "report": "activity",
        "organisation_id": str(organisation_id),
        "generated_at": (generated_at or datetime.now(UTC)).isoformat(),
        "period": {"start": date_from.isoformat(), "end": date_to.isoformat()},
        "summary": summary,
        "runs": run_rows,
        "changes": changed,
        "failures": failures,
        "refusals": refusals,
        "policy_stops": policy_stops,
        "escalations": escalations,
        "approvals": approval_rows,
        "gaps": build_gaps(runs, approval_rows),
    }


def _parse_datetime(value: Any, *, key: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(f"Invalid activity report {key}: {value!r}") from None
    else:
        raise ValueError(f"Invalid activity report {key}: {value!r}")
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _resolve_period(config: Mapping[str, Any], *, now: datetime) -> tuple[datetime, datetime]:
    start_raw = config.get("start") or config.get("date_from")
    end_raw = config.get("end") or config.get("date_to")
    if start_raw is None and end_raw is None:
        end = now
        start = end - timedelta(days=_DEFAULT_PERIOD_DAYS)
    else:
        end = _parse_datetime(end_raw, key="end") if end_raw is not None else now
        start = _parse_datetime(start_raw, key="start") if start_raw is not None else end - timedelta(days=_DEFAULT_PERIOD_DAYS)
    if start >= end:
        raise ValueError("activity report start must be before end")
    if end - start > timedelta(days=_MAX_PERIOD_DAYS):
        raise ValueError(f"activity report period may not exceed {_MAX_PERIOD_DAYS} days")
    return start, end


def _resolve_format(config: Mapping[str, Any]) -> str:
    report_format = config.get("format", "json")
    if report_format not in _SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported activity report format: {report_format}")
    return str(report_format)


async def generate_activity_report(
    session: AsyncSession,
    org_id: uuid.UUID,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate the activity report for a period (shared by view and export)."""
    from farna.db.crud.activity_report import (
        list_activity_approvals,
        list_activity_autonomy_events,
        list_activity_runs,
    )

    resolved = config or {}
    report_format = _resolve_format(resolved)
    date_from, date_to = _resolve_period(resolved, now=datetime.now(UTC))

    loaded = [_LoadedRun(run=run, snapshot=snapshot) for run, snapshot in await list_activity_runs(session, organisation_id=org_id, date_from=date_from, date_to=date_to)]
    run_ids = [item.run_id for item in loaded]
    # Approvals are decisions recorded in the period, not merely decisions on
    # runs that started in it, so they are bounded by ``decision_at`` directly.
    approvals = [_Approval(claim=claim, account=account) for claim, account in await list_activity_approvals(session, organisation_id=org_id, date_from=date_from, date_to=date_to)]
    autonomy_events = await list_activity_autonomy_events(session, organisation_id=org_id, run_ids=run_ids)

    report = build_activity_report(
        loaded,
        approvals,
        autonomy_events,
        organisation_id=org_id,
        date_from=date_from,
        date_to=date_to,
    )
    # Carry the resolved format so a scheduled export formats with the same
    # value the generator validated (the route used to inject it for on-demand
    # calls only, so a scheduled CSV export silently fell back to JSON).
    report["format"] = report_format
    return report


_CSV_COLUMNS: tuple[str, ...] = (
    "run_id",
    "run_number",
    "status",
    "created_at",
    "error_code",
    "classification",
    "category",
    "model",
    "autonomy_level",
    "approver",
)


def _render_csv(report: Mapping[str, Any]) -> str:
    approval_by_run = {row["run_id"]["value"]: row["approver"]["value"] for row in report.get("approvals", [])}
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(_CSV_COLUMNS)
    for row in report.get("runs", []):
        run_id = row["run_id"]["value"]
        approver = approval_by_run.get(run_id)
        approver_name = approver.get("display_name") if isinstance(approver, Mapping) else None
        writer.writerow(
            [
                run_id,
                row["run_number"]["value"],
                row["status"]["value"],
                row["created_at"]["value"] or "",
                row["error_code"]["value"] or "",
                row["change"]["value"].get("classification_value") or "",
                "",  # category is a section label, not a per-run field
                "; ".join(row["model"]["value"]),
                (row["autonomy"]["value"] or {}).get("level") or "",
                approver_name or "",
            ]
        )
    return output.getvalue()


def format_activity_report(report: dict[str, Any]) -> dict[str, str]:
    """Format a generated report into an email/export payload."""
    report_format = report.get("format") or "json"
    if report_format not in _SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported activity report format: {report_format}")

    period = report.get("period", {})
    subject = f"Farna Control activity report {period.get('start', '')} to {period.get('end', '')}"
    body = _render_csv(report) if report_format == "csv" else json.dumps(report, indent=2, sort_keys=True, default=str)
    return {
        "subject": subject,
        "body_text": body,
        "body_html": f"<html><body><h2>{html.escape(subject)}</h2><pre>{html.escape(body)}</pre></body></html>",
    }


async def deliver_activity_report(
    payload: dict[str, str],
    recipient_config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Deliver a formatted activity report to its configured email recipients."""
    if recipient_config.get("type") != "email":
        raise ValueError("Scheduled activity reports require an email recipient configuration")
    raw_emails = recipient_config.get("emails")
    if not isinstance(raw_emails, list):
        raise ValueError("Scheduled activity report recipients must be a list")
    emails = [email for email in raw_emails if isinstance(email, str) and email]
    if len(emails) != len(raw_emails) or not emails:
        raise ValueError("Scheduled activity report recipients must be non-empty email strings")

    import asyncio

    delivered = await asyncio.to_thread(
        send_email,
        get_settings(),
        emails,
        payload["subject"],
        payload["body_html"],
        payload["body_text"],
    )
    if not delivered:
        raise EmailSendingError("SMTP is not configured for scheduled activity reports")
    return [{"type": "email", "status": "delivered", "recipient_count": len(emails)}]
