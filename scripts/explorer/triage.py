"""FAR-2707 - turn raw evidence plus the findings store into a run summary.

The summary is the only thing the nightly job needs to read: it answers "what
is new", "what keeps recurring" and "how much of this store is noise". The
issue body is derived from the summary and is capped at the top
``MAX_NEW_FINDINGS`` new findings so one bad night cannot open a wall of text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import evidence

#: The issue body never lists more than this many new findings.
MAX_NEW_FINDINGS = 10

#: Repeat findings shown in the body (the store keeps them all).
MAX_REPEAT_FINDINGS = 5


def _escape(value: Any) -> str:
    """Make ``value`` safe inside a Markdown table cell."""

    text = " ".join(str(value if value is not None else "").split())
    return text.replace("|", "\\|")


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else f"{value[: limit - 1]}..."


def build_summary(
    records: Sequence[Mapping[str, Any]],
    update: evidence.StoreUpdate,
    run_meta: Mapping[str, Any],
    *,
    rejected_count: int = 0,
    store: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the run summary from this run's valid records and the store delta."""

    routes: list[str] = []
    for record in records:
        route = str(record.get("route") or "")
        if route and route not in routes:
            routes.append(route)

    counts = {"ok": 0, "error": 0, "skipped": 0}
    actions_clicked = 0
    for record in records:
        kind = str(record.get("kind") or "")
        if kind in counts:
            counts[kind] += 1
        if record.get("action") == "click" and kind != "skipped":
            actions_clicked += 1

    findings_store = store if store is not None else {"findings": {}}
    new_findings = [dict(finding) for finding in update.new]
    repeated_findings = [dict(finding) for finding in update.repeated]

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
        "actions_skipped": counts["skipped"],
        "new_findings": new_findings,
        "repeated_findings": repeated_findings,
        "new_count": len(new_findings),
        "repeated_count": len(repeated_findings),
        "total_findings": len(findings_store.get("findings") or {}),
        "accepted_findings": sum(1 for finding in (findings_store.get("findings") or {}).values() if finding.get("accepted")),
        "false_positive_rate": evidence.false_positive_rate(findings_store),
        "has_new": bool(new_findings),
        "issue_body_cap": MAX_NEW_FINDINGS,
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
        f"| records rejected by the evidence schema | {summary.get('rejected_records', 0)} |",
        f"| false-positive rate | {float(summary.get('false_positive_rate', 0.0)):.1%} ({summary.get('accepted_findings', 0)} of {summary.get('total_findings', 0)} accepted) |",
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
            f"- false-positive rate: {float(summary.get('false_positive_rate', 0.0)):.1%}",
            "",
        ]
    )
