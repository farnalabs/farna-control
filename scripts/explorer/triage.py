"""FAR-2707 - turn raw evidence plus the findings store into a run summary.

The summary is the only thing the nightly job needs to read: it answers "what
is new", "what keeps recurring" and "how much of this store is noise". The
issue body is derived from the summary and is capped at the top
``MAX_NEW_FINDINGS`` new findings by default - ``--max-issue-findings`` /
``triage.top_n_new_findings`` may lower or raise it, and the summary's
``issue_body_cap`` records the cap actually used.

Two honesty rules matter here:

* ``actions_skipped`` counts ONLY safety-policy skips. A control the driver
  failed to re-find on reload is crawler mechanics, not evidence that the
  read-only guard refused a write, and is reported separately.
* The false-positive rate is ``None`` (rendered "untriaged") until at least one
  finding has been judged. A zero-finding or unjudged store never prints a
  measured-looking ``0.0%``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import evidence

#: The issue body never lists more than this many new findings.
MAX_NEW_FINDINGS = 10

#: Repeat findings shown in the body (the store keeps them all).
MAX_REPEAT_FINDINGS = 5

#: Characters that would change Markdown/HTML structure if left raw.
_MARKDOWN_ESCAPES = {
    "\\": "\\\\",
    "|": "\\|",
    "`": "\\`",
    "*": "\\*",
    "_": "\\_",
    "[": "\\[",
    "]": "\\]",
    "<": "&lt;",
    ">": "&gt;",
    "#": "\\#",
    "~": "\\~",
}


def _escape(value: Any) -> str:
    """Make ``value`` safe inside a Markdown table cell or list item."""

    text = " ".join(str(value if value is not None else "").split())
    return "".join(_MARKDOWN_ESCAPES.get(char, char) for char in text)


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else f"{value[: limit - 1]}..."


def _render_rate(summary: Mapping[str, Any]) -> str:
    """Render the false-positive rate, or the honest untriaged statement."""

    rate = summary.get("false_positive_rate")
    total = int(summary.get("total_findings", 0))
    triaged = int(summary.get("triaged_findings", 0))
    if rate is None or triaged == 0:
        return f"untriaged ({total} findings, 0 triaged)"
    accepted = int(summary.get("accepted_findings", 0))
    return f"{float(rate):.1%} ({accepted} of {triaged} triaged findings accepted)"


def build_summary(  # NOSONAR python:S3776 - single fold over the run's records; the counting order is the contract
    records: Sequence[Mapping[str, Any]],
    update: evidence.StoreUpdate,
    run_meta: Mapping[str, Any],
    *,
    rejected_count: int = 0,
    store: Mapping[str, Any] | None = None,
    issue_body_cap: int = MAX_NEW_FINDINGS,
) -> dict[str, Any]:
    """Build the run summary from this run's valid records and the store delta.

    ``issue_body_cap`` is the cap the caller will render the issue body with
    (``--max-issue-findings`` / ``triage.top_n_new_findings``); the summary
    records THAT value, so ``summary.json`` never claims a cap the body was not
    rendered with.
    """

    routes: list[str] = []
    for record in records:
        route = str(record.get("route") or "")
        if route and route not in routes:
            routes.append(route)

    counts = {"ok": 0, "error": 0, "skipped": 0}
    actions_clicked = 0
    policy_skips = 0
    driver_skips = 0
    for record in records:
        kind = str(record.get("kind") or "")
        if kind in counts:
            counts[kind] += 1
        if record.get("action") == "click" and kind != "skipped":
            actions_clicked += 1
        if kind == "skipped":
            if record.get("skipped_by") == "policy":
                policy_skips += 1
            else:
                driver_skips += 1

    findings_store = store if store is not None else {"findings": {}}
    new_findings = [dict(finding) for finding in update.new]
    repeated_findings = [dict(finding) for finding in update.repeated]
    triage = evidence.triage_counts(findings_store)

    return {
        "run_id": str(run_meta.get("run_id", "")),
        "build_sha": str(run_meta.get("build_sha", "")),
        "environment": str(run_meta.get("environment", "")),
        "generated_at": str(run_meta.get("generated_at", "")),
        "routes_visited": routes,
        "records_total": len(records),
        "ok_records": counts["ok"],
        "error_records": counts["error"],
        "skipped_records": counts["skipped"],
        "rejected_records": rejected_count,
        "actions_clicked": actions_clicked,
        "actions_skipped": policy_skips,
        "actions_skipped_driver": driver_skips,
        "new_findings": new_findings,
        "repeated_findings": repeated_findings,
        "new_count": len(new_findings),
        "repeated_count": len(repeated_findings),
        "total_findings": triage["total"],
        "accepted_findings": triage["accepted"],
        "confirmed_findings": triage["confirmed"],
        "triaged_findings": triage["triaged"],
        "false_positive_rate": evidence.false_positive_rate(findings_store),
        "has_new": bool(new_findings),
        "issue_body_cap": max(0, int(issue_body_cap)),
    }


def render_issue_body(summary: Mapping[str, Any], *, cap: int = MAX_NEW_FINDINGS) -> str:
    """Render the de-duplicated issue body, never listing more than ``cap`` new findings."""

    new_findings = list(summary.get("new_findings") or [])
    shown = new_findings[: max(0, cap)]
    hidden = len(new_findings) - len(shown)

    lines: list[str] = [
        f"## Nightly read-only explorer: {summary.get('new_count', 0)} new finding(s)",
        "",
        "| field | value |",
        "| --- | --- |",
        f"| run | `{_escape(summary.get('run_id', ''))}` |",
        f"| build | `{_escape(summary.get('build_sha', ''))}` |",
        f"| environment | `{_escape(summary.get('environment', ''))}` |",
        f"| routes visited | {len(summary.get('routes_visited') or [])} |",
        f"| actions clicked | {summary.get('actions_clicked', 0)} |",
        f"| actions skipped by the safety policy | {summary.get('actions_skipped', 0)} |",
        f"| actions skipped by the driver | {summary.get('actions_skipped_driver', 0)} |",
        f"| records rejected by the evidence schema | {summary.get('rejected_records', 0)} |",
        f"| false-positive rate | {_escape(_render_rate(summary))} |",
        "",
        f"### New findings (showing {len(shown)} of {len(new_findings)})",
        "",
    ]

    if shown:
        lines.extend(
            [
                "| # | route | action | error signature | occurrences |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for position, finding in enumerate(shown, start=1):
            lines.append(
                "| {position} | `{route}` | `{action}` | {signature} | {count} |".format(
                    position=position,
                    route=_escape(finding.get("route", "")),
                    action=_escape(finding.get("action", "")),
                    signature=_escape(_truncate(str(finding.get("error_signature", "")), 140)),
                    count=finding.get("count", 0),
                )
            )
        if hidden:
            lines.extend(["", f"_{hidden} more new finding(s) omitted - see the workflow artifact's `summary.json`._"])
    else:
        lines.append("_No new findings._")

    repeated = list(summary.get("repeated_findings") or [])
    if repeated:
        lines.extend(["", f"### Recurring findings (showing {min(len(repeated), MAX_REPEAT_FINDINGS)} of {len(repeated)})", ""])
        lines.extend(
            "- `{route}` {action}: {signature} (seen {count} time(s) across {runs} run(s))".format(
                route=_escape(finding.get("route", "")),
                action=_escape(finding.get("action", "")),
                signature=_escape(_truncate(str(finding.get("error_signature", "")), 140)),
                count=finding.get("count", 0),
                runs=finding.get("run_count", 1),
            )
            for finding in repeated[:MAX_REPEAT_FINDINGS]
        )

    lines.extend(
        [
            "",
            "---",
            "Auto-managed by the nightly read-only explorer (`.github/workflows/nightly-explorer.yml`, FAR-2707).",
            "It runs against a dedicated read-only account, never performs a write action, and reuses this single",
            "issue found by its title prefix instead of opening one ticket per finding. Raw JSONL evidence and",
            "screenshots are attached to the workflow run as an artifact.",
            "",
        ]
    )
    return "\n".join(lines)


def render_markdown_summary(summary: Mapping[str, Any]) -> str:
    """Render a compact human-readable summary for the step page."""

    return "\n".join(
        [
            "# Nightly explorer run",
            "",
            f"- run: `{summary.get('run_id', '')}`",
            f"- build: `{summary.get('build_sha', '')}`",
            f"- environment: `{summary.get('environment', '')}`",
            f"- routes visited: {len(summary.get('routes_visited') or [])}",
            f"- records: {summary.get('records_total', 0)} total, {summary.get('error_records', 0)} error, {summary.get('skipped_records', 0)} skipped, {summary.get('rejected_records', 0)} rejected",
            f"- new findings: {summary.get('new_count', 0)}",
            f"- repeated findings: {summary.get('repeated_count', 0)}",
            f"- false-positive rate: {_render_rate(summary)}",
            "",
        ]
    )
