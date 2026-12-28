#!/usr/bin/env python3
"""Report retry-masked integration flakes from junit artifacts (FAR-3159).

Two integration surfaces retry a failed shard and preserve the attempt-1 junit
XML as flake evidence: the merge train (``merge-validate.yml``, run from the
merge pipeline) and the deploy gate (``deploy.yml``). On an attempt-1 failure of a
retrying shard they copy that XML to a ``flake-*.xml`` file uploaded as an
artifact named ``integration-flake-shard-<n>`` (merge train) or
``deploy-integration-flake-shard-<n>`` (deploy gate). Those artifacts are the
raw evidence this script turns into a measurable report. The main-integration
workflow does not retry, so it uploads only ``junit-integration-main`` and never
produces flake evidence.

Classification
--------------
* ``run_conclusion == "success"`` with a flake artifact means the shard failed
  attempt 1 and passed on the retry: each failing test id is a **retry-masked
  flake**.
* ``run_conclusion`` in (``failure``, ``cancelled``, ``timed_out``) means the
  retry did not save it: those test ids are reported separately as **attempt-1
  failures in a failed run**, never as a flake.

Granularity
-----------
``run_conclusion`` is the conclusion of the *whole workflow run* that produced
the artifact, not of the individual shard job. For the deploy gate that run is
the deploy workflow; the merge train (``merge-validate.yml``) is a reusable
workflow run inside the composed-branch validation, so its conclusion aggregates every job
in that queue run. A retry-masked flake in a train that failed for an unrelated
reason is therefore classified as an attempt-1 failure in a failed run, not as a
flake: a known granularity limitation of the run (not job) conclusion.

Inputs
------
``--inputs`` is a JSON array of objects::

    [{"artifact_id": 123, "artifact_name": "integration-flake-shard-2",
      "run_id": 456, "head_sha": "abcdef", "run_conclusion": "success",
      "run_created_at": "2026-12-11T12:20:10Z"}]

``--artifacts-root/<artifact_id>/`` holds the downloaded XML files (any
filenames). Missing directories, missing or malformed XML, malformed input
entries, and entries whose ``run_conclusion`` is unknown or could not be resolved
are tolerated: each contributes nothing and is counted in an ``unreadable``
tally printed at the end (so a transient API/rate-limit failure is visible,
never silently dropped).

Output is a short markdown block (also appended to ``--summary-file`` when
given, for ``$GITHUB_STEP_SUMMARY``). Exit 0 on any non-crash outcome, including
zero findings; exit 2 only when ``--inputs`` cannot be read or
``--artifacts-root`` is missing.

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeGuard

FLAKE_PREFIXES = ("integration-flake-shard-", "deploy-integration-flake-shard-")
DEPLOY_PREFIX = "deploy-integration-flake-shard-"
SUCCESS_CONCLUSION = "success"
FAILED_RUN_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out"})
DEFAULT_WINDOW_DAYS = 7


@dataclass
class Aggregate:
    """Per-test-id evidence accumulated across flake artifacts."""

    masked_flakes: int = 0
    failed_attempt1: int = 0
    commits: set[str] = field(default_factory=set)
    surfaces: set[str] = field(default_factory=set)
    last_seen: datetime | None = None


def _surface_for(artifact_name: str) -> str:
    """Map an artifact name to the integration surface that produced it."""
    return "deploy" if artifact_name.startswith(DEPLOY_PREFIX) else "integration"


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp, or return None when it is unparseable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _is_flake_artifact(name: Any) -> TypeGuard[str]:
    """True when an artifact name is flake evidence (never any other artifact)."""
    return isinstance(name, str) and name.startswith(FLAKE_PREFIXES)


def _failing_test_ids(xml_path: Path) -> list[str]:
    """Return ``classname::name`` for every testcase with a failure/error child."""
    # Junit XML written by our own CI runs (not external input); ElementTree is
    # the mandated parser and the artifacts are downloaded from this repo only.
    root = ET.parse(xml_path).getroot()  # noqa: S314
    ids: list[str] = []
    for testcase in root.iter("testcase"):
        has_failure = testcase.find("failure") is not None
        has_error = testcase.find("error") is not None
        if not (has_failure or has_error):
            continue
        classname = testcase.get("classname", "")
        name = testcase.get("name", "")
        ids.append(f"{classname}::{name}" if classname else name)
    return ids


def _classify(conclusion: Any) -> tuple[bool, bool] | None:
    """Return ``(is_masked_flake, is_failed_run)`` for a conclusion, else None."""
    if conclusion == SUCCESS_CONCLUSION:
        return True, False
    if conclusion in FAILED_RUN_CONCLUSIONS:
        return False, True
    return None


@dataclass
class _Selection:
    """The artifact selection resolved from one input entry."""

    artifact_dir: Path
    surface: str
    head_sha: Any
    created: datetime
    is_masked_flake: bool


def _select_entry(entry: Any, artifacts_root: Path, cutoff: datetime) -> tuple[_Selection | None, int]:
    """Resolve one input entry into a selection plus its unreadable tally delta.

    A ``None`` selection means the entry is ignored (not flake evidence or
    outside the window); a delta of 1 means the entry was malformed, had an
    unclassifiable conclusion, or its artifact directory is missing.
    """
    if not isinstance(entry, dict):
        return None, 1
    name = entry.get("artifact_name")
    if not _is_flake_artifact(name):
        # Non-flake artifacts are ignored, not counted as unreadable.
        return None, 0
    created = _parse_timestamp(entry.get("run_created_at"))
    if created is None:
        return None, 1
    if created < cutoff:
        return None, 0
    classification = _classify(entry.get("run_conclusion"))
    if classification is None:
        # An unknown or unresolved conclusion (the workflow stores "" when the
        # gh api lookup fails) cannot be classified: count it as unreadable so a
        # transient API/rate-limit error is visible, never silently under-counted.
        return None, 1
    artifact_dir = artifacts_root / str(entry.get("artifact_id"))
    if not artifact_dir.is_dir():
        return None, 1
    is_masked_flake, _ = classification
    return _Selection(
        artifact_dir=artifact_dir,
        surface=_surface_for(name),
        head_sha=entry.get("head_sha"),
        created=created,
        is_masked_flake=is_masked_flake,
    ), 0


def _accumulate(
    aggregates: dict[str, Aggregate],
    test_id: str,
    *,
    surface: str,
    head_sha: Any,
    created: datetime,
    is_masked_flake: bool,
) -> None:
    """Fold one failing test id (from one artifact) into its aggregate."""
    aggregate = aggregates.setdefault(test_id, Aggregate())
    if is_masked_flake:
        aggregate.masked_flakes += 1
    else:
        aggregate.failed_attempt1 += 1
    if isinstance(head_sha, str):
        aggregate.commits.add(head_sha)
    aggregate.surfaces.add(surface)
    if aggregate.last_seen is None or created > aggregate.last_seen:
        aggregate.last_seen = created


def _record_artifact(
    aggregates: dict[str, Aggregate],
    selection: _Selection,
) -> int:
    """Aggregate every failing test id in one artifact; return the unreadable tally."""
    unreadable = 0
    for xml_file in sorted(path for path in selection.artifact_dir.iterdir() if path.is_file()):
        try:
            test_ids = _failing_test_ids(xml_file)
        except (ET.ParseError, OSError):
            unreadable += 1
            continue
        for test_id in test_ids:
            _accumulate(
                aggregates,
                test_id,
                surface=selection.surface,
                head_sha=selection.head_sha,
                created=selection.created,
                is_masked_flake=selection.is_masked_flake,
            )
    return unreadable


def _collect(
    inputs: Sequence[Any],
    artifacts_root: Path,
    window_days: int,
    now: datetime,
) -> tuple[dict[str, Aggregate], int]:
    """Aggregate flake evidence from the inputs and downloaded artifact tree."""
    aggregates: dict[str, Aggregate] = {}
    unreadable = 0
    cutoff = now - timedelta(days=window_days)

    # ``entry["run_conclusion"]`` is the producing run's conclusion, not the
    # shard job's (see the Granularity note in the module docstring).
    for entry in inputs:
        selection, delta = _select_entry(entry, artifacts_root, cutoff)
        unreadable += delta
        if selection is None:
            continue
        unreadable += _record_artifact(aggregates, selection)

    return aggregates, unreadable


def _format_last_seen(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _render_table(rows: list[tuple[str, Aggregate]], count_label: str) -> list[str]:
    lines = [
        f"| Test | {count_label} | Commits | Surfaces | Last seen |",
        "| --- | --- | --- | --- | --- |",
    ]
    for test_id, aggregate in rows:
        count = aggregate.masked_flakes if count_label == "Masked flakes" else aggregate.failed_attempt1
        surfaces = ", ".join(sorted(aggregate.surfaces))
        lines.append(f"| {test_id} | {count} | {len(aggregate.commits)} | {surfaces} | {_format_last_seen(aggregate.last_seen)} |")
    return lines


def _render(aggregates: dict[str, Aggregate], window_days: int, unreadable: int) -> str:
    """Render the markdown report block."""
    flake_rows = sorted(
        ((test_id, aggregate) for test_id, aggregate in aggregates.items() if aggregate.masked_flakes > 0),
        key=lambda item: (-item[1].masked_flakes, item[0]),
    )
    failed_rows = sorted(
        ((test_id, aggregate) for test_id, aggregate in aggregates.items() if aggregate.failed_attempt1 > 0),
        key=lambda item: (-item[1].failed_attempt1, item[0]),
    )

    lines: list[str] = []
    if flake_rows:
        total_events = sum(aggregate.masked_flakes for _, aggregate in flake_rows)
        lines.append(f"Retry-masked integration flakes (window: {window_days} days): {total_events} events across {len(flake_rows)} tests.")
        lines.append("")
        lines.extend(_render_table(flake_rows, "Masked flakes"))
    else:
        lines.append("No retry-masked integration flakes were recorded in the window.")

    if failed_rows:
        lines.extend(["", "Attempt-1 failures in failed runs (not flakes):", ""])
        lines.extend(_render_table(failed_rows, "Attempt-1 failures"))

    if unreadable:
        lines.append("")
        lines.append(f"Unreadable inputs skipped: {unreadable}")

    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Report retry-masked integration flakes from junit artifacts (FAR-3159).")
    parser.add_argument("--inputs", required=True, help="Path to the JSON array of flake-artifact inputs.")
    parser.add_argument("--artifacts-root", required=True, help="Directory holding <artifact_id>/ downloaded XML.")
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS, help="Look-back window in days (default: 7).")
    parser.add_argument("--summary-file", default=None, help="Append the report block to this file (e.g. $GITHUB_STEP_SUMMARY).")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: read inputs, aggregate, print (and optionally append) the report."""
    args = _parse_args(argv)

    inputs_path = Path(args.inputs)
    # ``--inputs`` is a path the calling workflow fixes with ``mktemp``
    # (flake-report.yml passes ``${ROOT}/inputs.json``); it is never user- or
    # model-supplied, so this S8707 taint flow is a false positive.
    try:
        raw_inputs = json.loads(inputs_path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read --inputs {args.inputs}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(raw_inputs, list):
        print(f"error: --inputs {args.inputs} must be a JSON array", file=sys.stderr)
        return 2

    artifacts_root = Path(args.artifacts_root)
    if not artifacts_root.is_dir():
        print(f"error: --artifacts-root {args.artifacts_root} does not exist or is not a directory", file=sys.stderr)
        return 2

    now = datetime.now(UTC)
    aggregates, unreadable = _collect(raw_inputs, artifacts_root, args.window_days, now)
    block = _render(aggregates, args.window_days, unreadable)

    print(block)
    if args.summary_file:
        # ``--summary-file`` is ``$GITHUB_STEP_SUMMARY`` supplied by the calling
        # workflow, never user- or model-supplied, so this S8707 taint flow is a
        # false positive.
        with Path(args.summary_file).open("a", encoding="utf-8") as handle:  # NOSONAR pythonsecurity:S8707
            handle.write(block + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
