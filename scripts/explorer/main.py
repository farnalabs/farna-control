"""FAR-2707 - nightly read-only explorer entry point.

Wires the pieces together:

1. run the deterministic Playwright driver (``drive.mjs``) or consume a raw
   JSONL file replayed with ``--raw-jsonl``;
2. redact and validate every record against the evidence schema, writing valid
   evidence and rejected records with reasons;
3. fold the run into the findings store (``first_seen`` / ``last_seen`` /
   ``count``);
4. triage into a summary with new fingerprints, repeat counts and the
   false-positive rate;
5. optionally open or refresh ONE de-duplicated GitHub issue found by its title
   prefix. ``--report-only`` skips the issue entirely.

The LLM-driven agent driver is a follow-up. ``--driver agent`` raises a clear
"agent driver not configured" error unless ``EXPLORER_AGENT_CMD`` names the
command to run; nothing is faked.

Usage::

    python scripts/explorer/main.py --stage run --report-only
    python scripts/explorer/main.py --stage report
    python scripts/explorer/main.py --raw-jsonl fixtures.jsonl --print-issue-body
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PACKAGE_PARENT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_PARENT))

from explorer import evidence, triage

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVE_SCRIPT = Path(__file__).resolve().parent / "drive.mjs"
DEFAULT_REPO = "farnalabs/modulo"
DEFAULT_ISSUE_PREFIX = "[nightly-explorer]"
EXIT_OK = 0
EXIT_FAILURE = 2
EXIT_NEW_FINDINGS = 3


class ExplorerError(RuntimeError):
    """A failure that must fail the run loudly, never pass as clean."""


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _load_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ExplorerError(f"config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ExplorerError(f"config is not valid JSON: {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ExplorerError(f"config must be a JSON object: {path}")
    return config


def _run_process(argv: Sequence[str], *, env: dict[str, str] | None = None) -> int:
    try:
        completed = subprocess.run(list(argv), check=False, env=env)
    except FileNotFoundError as exc:
        raise ExplorerError(f"cannot run {argv[0]!r}: {exc}") from exc
    return int(completed.returncode)


def _run_deterministic_driver(args: argparse.Namespace, config: dict[str, Any], raw_path: Path, screenshot_dir: Path) -> int:
    node = shutil.which("node")
    if node is None:
        raise ExplorerError("node is not installed; the deterministic driver needs Node and Playwright")
    argv = [
        node,
        str(DRIVE_SCRIPT),
        "--config",
        str(Path(args.config).resolve()),
        "--out",
        str(raw_path),
        "--screenshots",
        str(screenshot_dir),
        "--run-id",
        args.run_id,
        "--build-sha",
        args.build_sha,
        "--environment",
        args.environment,
    ]
    if args.base_url:
        argv.extend(["--base-url", args.base_url])
    return _run_process(argv)


def _run_agent_driver(args: argparse.Namespace, raw_path: Path) -> int:
    command = os.environ.get("EXPLORER_AGENT_CMD", "").strip()
    if not command:
        raise ExplorerError(
            "agent driver not configured: set EXPLORER_AGENT_CMD to a command that writes redacted evidence "
            "JSONL to $EXPLORER_RAW_JSONL and exits 0. The LLM-driven driver is a documented follow-up; the "
            "deterministic driver is what ships."
        )
    argv = shlex.split(command)
    if not argv:
        raise ExplorerError("EXPLORER_AGENT_CMD is empty after parsing")
    env = dict(os.environ)
    env.update(
        {
            "EXPLORER_RAW_JSONL": str(raw_path),
            "EXPLORER_RUN_ID": args.run_id,
            "EXPLORER_BUILD_SHA": args.build_sha,
            "EXPLORER_ENVIRONMENT": args.environment,
            "EXPLORER_CONFIG": str(Path(args.config).resolve()),
            "EXPLORER_BASE_URL": args.base_url,
        }
    )
    return _run_process(argv, env=env)


def _write_github_output(path: str, values: dict[str, Any]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in values.items())


def _gh(argv: Sequence[str], *, body: str | None = None) -> str:
    gh = shutil.which("gh")
    if gh is None:
        raise ExplorerError("gh is not installed; cannot create or refresh the explorer issue")
    completed = subprocess.run(
        [gh, *argv],
        capture_output=True,
        text=True,
        check=False,
        input=body,
    )
    if completed.returncode != 0:
        raise ExplorerError(f"gh {' '.join(argv[:2])} failed ({completed.returncode}): {completed.stderr.strip()}")
    return completed.stdout


def upsert_issue(*, repo: str, prefix: str, title: str, body: str) -> str:
    """Create one issue, or refresh the existing one found by ``prefix``.

    Never one ticket per finding: the open issue whose title starts with the
    prefix is reused and retitled so the next run finds it again.
    """

    listed = _gh(["issue", "list", "--repo", repo, "--state", "open", "--limit", "1000", "--json", "number,title"])
    issues = json.loads(listed) if listed.strip() else []
    existing = sorted(
        (issue for issue in issues if str(issue.get("title", "")).startswith(prefix)),
        key=lambda issue: int(issue.get("number", 0)),
    )
    if existing:
        number = str(existing[0]["number"])
        _gh(["issue", "comment", number, "--repo", repo, "--body-file", "-"], body=body)
        _gh(["issue", "edit", number, "--repo", repo, "--title", title])
        return f"updated #{number}"
    created = _gh(["issue", "create", "--repo", repo, "--title", title, "--body-file", "-"], body=body)
    return f"created {created.strip()}"


def _issue_title(prefix: str, summary: dict[str, Any]) -> str:
    build = str(summary.get("build_sha", ""))[:7]
    return (
        f"{prefix} {summary.get('new_count', 0)} new finding(s) on "
        f"{summary.get('environment', '')} (build {build})"
    )


def _prepare_summary(
    records: list[dict[str, Any]],
    update: evidence.StoreUpdate,
    store: dict[str, Any],
    run_meta: dict[str, Any],
    *,
    rejected_count: int,
    cap: int,
) -> dict[str, Any]:
    summary = triage.build_summary(records, update, run_meta, rejected_count=rejected_count, store=store)
    summary["issue_body"] = triage.render_issue_body(summary, cap=cap)
    summary["issue_title"] = _issue_title(str(run_meta["issue_prefix"]), summary)
    return summary


def run_stage(args: argparse.Namespace) -> int:
    config = _load_config(Path(args.config))
    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    screenshots_dir = evidence_dir / "screenshots"

    raw_path = Path(args.raw_jsonl) if args.raw_jsonl else evidence_dir / "raw.jsonl"
    if not args.raw_jsonl:
        exit_code = _run_agent_driver(args, raw_path) if args.driver == "agent" else _run_deterministic_driver(args, config, raw_path, screenshots_dir)
        if exit_code != 0:
            raise ExplorerError(f"driver exited {exit_code}; evidence may be partial at {raw_path}")

    if not raw_path.exists():
        raise ExplorerError(f"no raw evidence at {raw_path}")

    raw_records, parse_rejected = evidence.read_jsonl(raw_path)
    redacted = [evidence.redact_record(record) for record in raw_records]
    partition = evidence.partition_records(redacted)
    rejected = [*parse_rejected, *partition.rejected]
    evidence.write_jsonl(evidence_dir / "evidence.jsonl", partition.valid)
    evidence.write_jsonl(evidence_dir / "rejected.jsonl", rejected)

    if not partition.valid:
        _write_github_output(args.github_output, {"has_new": "false", "new_count": 0, "rejected": len(rejected)})
        raise ExplorerError(
            f"no record met the evidence schema ({len(rejected)} rejected); a run with no valid evidence is not clean"
        )

    store_path = Path(args.store)
    store = evidence.load_store(store_path)
    update = evidence.update_store(store, partition.valid, run_id=args.run_id, now=_utc_now())
    evidence.save_store(store_path, store)

    run_meta = {
        "run_id": args.run_id,
        "build_sha": args.build_sha,
        "environment": args.environment,
        "generated_at": _utc_now().isoformat(),
        "issue_prefix": args.issue_prefix,
    }
    summary = _prepare_summary(partition.valid, update, store, run_meta, rejected_count=len(rejected), cap=args.max_issue_findings)
    (evidence_dir / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (evidence_dir / "summary.md").write_text(triage.render_markdown_summary(summary), encoding="utf-8")

    _write_github_output(
        args.github_output,
        {
            "has_new": "true" if summary["has_new"] else "false",
            "new_count": summary["new_count"],
            "repeated_count": summary["repeated_count"],
            "rejected": len(rejected),
            "summary_path": str(evidence_dir / "summary.json"),
        },
    )

    if args.print_issue_body:
        sys.stdout.write(summary["issue_body"])
    elif summary["has_new"] and not args.report_only:
        outcome = upsert_issue(
            repo=args.repo,
            prefix=args.issue_prefix,
            title=summary["issue_title"],
            body=summary["issue_body"],
        )
        sys.stdout.write(f"explorer issue: {outcome}\n")

    if args.fail_on_new and summary["has_new"]:
        return EXIT_NEW_FINDINGS
    return EXIT_OK


def report_stage(args: argparse.Namespace) -> int:
    summary_path = Path(args.evidence_dir) / "summary.json"
    if not summary_path.exists():
        raise ExplorerError(f"no summary at {summary_path}; run --stage run first")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if args.report_only:
        sys.stdout.write("report-only: no issue will be opened or refreshed\n")
        return EXIT_OK
    if not summary.get("has_new"):
        sys.stdout.write("all clear: no new findings, no issue opened\n")
        return EXIT_OK
    outcome = upsert_issue(
        repo=args.repo,
        prefix=args.issue_prefix,
        title=str(summary.get("issue_title") or _issue_title(args.issue_prefix, summary)),
        body=str(summary.get("issue_body") or ""),
    )
    sys.stdout.write(f"explorer issue: {outcome}\n")
    return EXIT_OK


def _default_run_id(build_sha: str) -> str:
    stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{build_sha[:7] or 'unknown'}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Nightly read-only explorer (FAR-2707).")
    parser.add_argument("--stage", choices=("run", "report"), default="run")
    parser.add_argument("--config", default="configs/nightly-explorer.json")
    parser.add_argument("--evidence-dir", default=".nightly-explorer")
    parser.add_argument("--store", default=str(Path(".nightly-explorer") / "findings-store.json"))
    parser.add_argument("--driver", choices=("deterministic", "agent"), default="deterministic")
    parser.add_argument("--raw-jsonl", default="", help="consume an existing raw JSONL instead of crawling")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--build-sha", default=os.environ.get("BUILD_SHA") or os.environ.get("GITHUB_SHA") or "unknown")
    parser.add_argument("--environment", default="control.farna.dev")
    parser.add_argument("--base-url", default=os.environ.get("EXPLORER_BASE_URL", ""))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO))
    parser.add_argument("--issue-prefix", default=DEFAULT_ISSUE_PREFIX)
    parser.add_argument("--max-issue-findings", type=int, default=triage.MAX_NEW_FINDINGS)
    parser.add_argument("--report-only", action="store_true", help="never open or refresh the issue")
    parser.add_argument("--print-issue-body", action="store_true", help="print the capped issue body and exit")
    parser.add_argument("--github-output", default="")
    parser.add_argument("--fail-on-new", action="store_true", help="exit 3 when new findings are present")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run_id:
        args.run_id = _default_run_id(args.build_sha)
    try:
        if args.stage == "report":
            return report_stage(args)
        return run_stage(args)
    except (ExplorerError, evidence.EvidenceError, evidence.StoreError, OSError, ValueError) as exc:
        sys.stderr.write(f"nightly explorer failed: {exc}\n")
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover - exercised by the workflow, not pytest
    raise SystemExit(main())
