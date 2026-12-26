#!/usr/bin/env python3
"""Attach the deploy-attempt classification to ``deploy.yml`` run records.

FAR-2152: a throttled ``deploy.yml`` run concludes **SUCCESS** while shipping
nothing - every downstream job, including ``Deploy to staging`` and
``Deploy to control.farna.dev``, is skipped. Any consumer that reads the RUN
conclusion therefore cannot tell a real deploy from a no-op, and (2026-10-25)
four "successful" deploy runs between 12:03Z and 12:44Z shipped nothing while
a regression stayed invisible.

FAR-3502: a skipped production deploy job is not by itself a throttled no-op.
A run that deployed to staging and then failed staging E2E also leaves
``Deploy to control.farna.dev`` skipped, but it is a real deploy attempt whose
failure must count. A run is NEUTRAL (``deploy_job_conclusion == "skipped"``)
ONLY when BOTH the staging and production deploy jobs were skipped.

The deploy JOB conclusions can tell those apart: ``skipped`` for both jobs
means nothing was deployed, while any non-skipped deploy job means a deploy was
attempted. This script enriches a ``gh run list --json ...`` payload with both
deploy-job conclusions (``staging_deploy_job_conclusion``,
``production_deploy_job_conclusion``) and the combined deploy-attempt
conclusion in ``deploy_job_conclusion`` - the key the escalation consumers
read - so they classify an *attempt* by the artefact rather than by the run's
colour:

- ``.github/scripts/deploy_health.py`` (deploy-staleness-check.yml)
- ``deploy-watchdog.yml``'s inline failure-streak walk

It shells out to ``gh`` (``GH_TOKEN`` from the environment) and FAILS OPEN: a
lookup failure (or a missing deploy job conclusion) leaves the fields absent,
which the consumers read as UNKNOWN and handle by falling back to the run
conclusion - never by inventing a deploy. Enrichment is bounded (``--limit``,
default 5 completed runs) because a consumer only ever needs enough history to
find the streak it is measuring.

Tested by ``backend/tests/unit/scripts/test_deploy_run_attempts.py``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

#: The staging deploy job. A run that deployed here is a deploy attempt even
#: when the production deploy job is skipped (e.g. staging E2E failed).
STAGING_DEPLOY_JOB_NAME = "Deploy to staging"

#: The production-deploy job. Kept as ``DEPLOY_JOB_NAME`` for existing callers.
PRODUCTION_DEPLOY_JOB_NAME = "Deploy to control.farna.dev"
DEPLOY_JOB_NAME = PRODUCTION_DEPLOY_JOB_NAME

#: Enough completed runs to find a 2-failure streak even when throttled no-ops
#: are interleaved (a throttled run is neutral, so the walk skips past it).
DEFAULT_LIMIT = 5

#: Job conclusions that mean "the lookup could not tell".
_UNKNOWN_CONCLUSIONS = frozenset({"", "unknown", "missing", "none", "null"})

_JQ_PROGRAM = '{staging: ([.jobs[] | select(.name == "' + STAGING_DEPLOY_JOB_NAME + '") | .conclusion] | .[0] // ""), production: ([.jobs[] | select(.name == "' + PRODUCTION_DEPLOY_JOB_NAME + '") | .conclusion] | .[0] // "")}'


def _normalise_conclusion(raw: object) -> str | None:
    conclusion = str(raw or "").strip().lower()
    if conclusion in _UNKNOWN_CONCLUSIONS:
        return None
    return conclusion


def classify_attempt_conclusion(staging: str, production: str) -> str:
    """Combined deploy-attempt conclusion from the two deploy-job conclusions.

    ``skipped`` ONLY when BOTH the staging and production deploy jobs were
    skipped (FAR-3502). Otherwise the result is a non-skipped conclusion:
    production's when production ran, else staging's - a staging deploy that
    succeeded before staging E2E failed leaves production skipped but IS a
    deploy attempt whose failure must count.
    """
    if staging == "skipped" and production == "skipped":
        return "skipped"
    if production != "skipped":
        return production
    return staging


def _deploy_job_conclusions(
    repo: str,
    run_id: object,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, str] | None:
    """The (staging, production) deploy-job conclusions, or ``None`` if unreadable.

    ``None`` is deliberately distinct from ``("skipped", "skipped")``: the
    caller must leave the classification ABSENT so consumers fall back to the
    run conclusion on UNKNOWN, never treat an unreadable lookup (or a missing
    deploy job) as "nothing was deployed" - which would hide a real failure.
    """
    endpoint = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    try:
        completed = runner(
            ["gh", "api", endpoint, "--jq", _JQ_PROGRAM],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    raw_output = (completed.stdout or "").strip()
    if not raw_output:
        return None
    try:
        payload = json.loads(raw_output)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    staging = _normalise_conclusion(payload.get("staging"))
    production = _normalise_conclusion(payload.get("production"))
    if staging is None or production is None:
        return None
    return staging, production


def enrich(
    runs: Sequence[dict[str, Any]],
    *,
    repo: str,
    limit: int = DEFAULT_LIMIT,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[dict[str, Any]]:
    """Return ``runs`` with the deploy-attempt classification attached.

    Each enriched run gains ``staging_deploy_job_conclusion``,
    ``production_deploy_job_conclusion`` and the combined
    ``deploy_job_conclusion`` (``skipped`` only when BOTH deploy jobs were
    skipped). Ordering is preserved (the consumers walk newest-first) and
    unrecognised fields are untouched. Only completed runs are looked up, and
    at most ``limit`` of them.
    """
    enriched = [dict(run) for run in runs]
    looked_up = 0
    for run in enriched:
        if str(run.get("status") or "").lower() != "completed":
            continue
        if looked_up >= limit:
            break
        run_id = run.get("databaseId")
        if run_id in (None, ""):
            continue
        looked_up += 1
        conclusions = _deploy_job_conclusions(repo, run_id, runner=runner)
        if conclusions is None:
            continue
        staging, production = conclusions
        run["staging_deploy_job_conclusion"] = staging
        run["production_deploy_job_conclusion"] = production
        run["deploy_job_conclusion"] = classify_attempt_conclusion(staging, production)
    return enriched


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    enrich_cmd = sub.add_parser("enrich", help="attach deploy_job_conclusion to a run list")
    enrich_cmd.add_argument("--runs-json", required=True, help="input gh run list JSON")
    enrich_cmd.add_argument("--out", required=True, help="output path for enriched JSON")
    enrich_cmd.add_argument("--repo", required=True, help="owner/repo")
    enrich_cmd.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)

    if args.command != "enrich":  # pragma: no cover - argparse enforces the one command
        parser.error(f"unknown command {args.command!r}")

    # ``args.runs_json`` is a CLI argument supplied by the calling workflow
    # (deploy-watchdog.yml and deploy-staleness-check.yml pass a ``mktemp``
    # path); it is never user- or model-supplied, so this S8707 taint flow is a
    # false positive.
    runs = json.loads(Path(args.runs_json).read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707
    if not isinstance(runs, list):
        print(f"deploy_run_attempts: {args.runs_json} is not a JSON list", file=sys.stderr)
        return 2
    result = enrich(runs, repo=args.repo, limit=args.limit)
    # ``args.out`` is likewise a ``mktemp`` path supplied by the calling
    # workflow, never user- or model-supplied, so the S2083/S8707 taint flow is
    # a false positive.
    Path(args.out).write_text(json.dumps(result), encoding="utf-8")  # NOSONAR pythonsecurity:S2083 pythonsecurity:S8707
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by the workflows
    raise SystemExit(main())
