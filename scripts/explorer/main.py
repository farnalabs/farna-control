"""FAR-2707 - nightly read-only explorer entry point.

Wires the pieces together:

1. run the deterministic Playwright driver (``drive.mjs``) or consume a raw
   JSONL file replayed with ``--raw-jsonl``;
2. redact and validate every record against the evidence schema, writing valid
   evidence and rejected records with reasons (and their source line);
3. fold the run into the findings store (``first_seen`` / ``last_seen`` /
   ``count``);
4. triage into a summary with new fingerprints, repeat counts and the
   false-positive rate (``None`` until something has actually been triaged);
5. optionally open or refresh ONE de-duplicated GitHub issue found by its title
   prefix across ALL states. ``--report-only`` skips the issue entirely;
6. ``--stage triage`` records a human verdict (``--accept`` / ``--confirm``) so
   the false-positive rate has a real denominator.

The LLM-driven agent driver is a follow-up. ``--driver agent`` raises a clear
"agent driver not configured" error unless ``EXPLORER_AGENT_CMD`` names the
command to run; nothing is faked.

Usage::

    python scripts/explorer/main.py --stage run --report-only
    python scripts/explorer/main.py --stage report
    python scripts/explorer/main.py --stage triage --accept <fingerprint>
    python scripts/explorer/main.py --raw-jsonl fixtures.jsonl --print-issue-body
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PACKAGE_PARENT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_PARENT))

from explorer import evidence, safety, triage

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVE_SCRIPT = Path(__file__).resolve().parent / "drive.mjs"
DEFAULT_REPO = "farnalabs/farna-control"
DEFAULT_ISSUE_PREFIX = "[nightly-explorer]"
DEFAULT_EVIDENCE_DIR = ".nightly-explorer"
DEFAULT_AGENT_TIMEOUT_SECONDS = 3600
EXIT_OK = 0
EXIT_FAILURE = 2
EXIT_NEW_FINDINGS = 3
SUMMARY_JSON = "summary.json"


class ExplorerError(RuntimeError):
    """A failure that must fail the run loudly, never pass as clean."""


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _config_path(raw: str) -> Path:
    """Resolve ``--config``: an absolute path, the CWD, then the repo root.

    The workflow runs from the repo root; the unit suite runs from ``backend/``.
    Both must find ``configs/nightly-explorer.json``.
    """

    candidate = Path(raw)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    from_root = REPO_ROOT / candidate
    return from_root if from_root.exists() else candidate


def _load_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707 - --config is operator/workflow-supplied, not untrusted input
    except FileNotFoundError as exc:
        raise ExplorerError(f"config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ExplorerError(f"config is not valid JSON: {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ExplorerError(f"config must be a JSON object: {path}")
    return config


def _issue_prefix(args: argparse.Namespace, config: dict[str, Any]) -> str:
    """The configured title prefix, unless the caller overrode it explicitly."""

    if args.issue_prefix:
        return str(args.issue_prefix)
    configured = (config.get("issue") or {}).get("title_prefix")
    return str(configured or DEFAULT_ISSUE_PREFIX)


def _issue_cap(args: argparse.Namespace, config: dict[str, Any]) -> int:
    """The configured issue-body cap, unless the caller overrode it explicitly."""

    if args.max_issue_findings:
        return int(args.max_issue_findings)
    configured = (config.get("triage") or {}).get("top_n_new_findings")
    return int(configured or triage.MAX_NEW_FINDINGS)


def _run_process(argv: Sequence[str], *, env: dict[str, str] | None = None, timeout: float | None = None) -> int:
    try:
        completed = subprocess.run(list(argv), check=False, env=env, timeout=timeout)
    except FileNotFoundError as exc:
        raise ExplorerError(f"cannot run {argv[0]!r}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExplorerError(f"{argv[0]!r} timed out after {timeout}s") from exc
    return int(completed.returncode)


def _run_deterministic_driver(args: argparse.Namespace, raw_path: Path, screenshot_dir: Path) -> int:
    node = shutil.which("node")
    if node is None:
        raise ExplorerError("node is not installed; the deterministic driver needs Node and Playwright")
    argv = [
        node,
        str(DRIVE_SCRIPT),
        "--config",
        str(_config_path(args.config).resolve()),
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
        # One source of truth for the evidence schema version: the Python
        # intake owns SCHEMA_VERSION and hands it to the driver, so the value
        # the driver writes can never drift from the value the intake validates.
        "--schema-version",
        str(evidence.SCHEMA_VERSION),
    ]
    if args.base_url:
        argv.extend(["--base-url", args.base_url])
    return _run_process(argv)


def _agent_timeout() -> float:
    raw = os.environ.get("EXPLORER_AGENT_TIMEOUT", "").strip()
    if not raw:
        return float(DEFAULT_AGENT_TIMEOUT_SECONDS)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ExplorerError(f"EXPLORER_AGENT_TIMEOUT is not a number: {raw!r}") from exc
    if value <= 0:
        raise ExplorerError("EXPLORER_AGENT_TIMEOUT must be positive")
    return value


def _run_agent_driver(args: argparse.Namespace, raw_path: Path) -> int:
    command = os.environ.get("EXPLORER_AGENT_CMD", "").strip()
    if not command:
        raise ExplorerError("agent driver not configured: set EXPLORER_AGENT_CMD to a command that writes redacted evidence JSONL to $EXPLORER_RAW_JSONL and exits 0. The LLM-driven driver is a documented follow-up; the deterministic driver is what ships.")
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
    return _run_process(argv, env=env, timeout=_agent_timeout())


def _write_github_output(path: str, values: dict[str, Any]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8", newline="\n") as handle:  # NOSONAR pythonsecurity:S8707 - --github-output is the workflow-provided $GITHUB_OUTPUT path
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


def _search_term(prefix: str) -> str:
    """A plain search word for the title prefix (search ignores punctuation)."""

    term = re.sub(r"[^A-Za-z0-9_-]+", " ", prefix).strip()
    return term or "nightly"


def upsert_issue(
    *,
    repo: str,
    prefix: str,
    title: str,
    body: str,
    run_gh: Callable[..., str] = _gh,
) -> str:
    """Create one issue, or refresh the existing one found by ``prefix``.

    The lookup is across ALL states (a human closing last night's issue must
    not make tonight's create a duplicate) and narrowed server-side by the
    prefix in the title so the 1000-row page cannot truncate the match. If the
    single match is closed it is reopened. Several matches reuse the lowest
    issue number and leave the rest alone.
    """

    listed = run_gh(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--limit",
            "1000",
            "--search",
            f'"{_search_term(prefix)}" in:title',
            "--json",
            "number,title,state",
        ]
    )
    issues = json.loads(listed) if listed.strip() else []
    existing = sorted(
        (issue for issue in issues if str(issue.get("title", "")).startswith(prefix)),
        key=lambda issue: int(issue.get("number", 0)),
    )
    if existing:
        number = str(existing[0]["number"])
        if str(existing[0].get("state", "")).upper() == "CLOSED":
            run_gh(["issue", "reopen", number, "--repo", repo])
        run_gh(["issue", "comment", number, "--repo", repo, "--body-file", "-"], body=body)
        run_gh(["issue", "edit", number, "--repo", repo, "--title", title])
        return f"updated #{number}"
    created = run_gh(["issue", "create", "--repo", repo, "--title", title, "--body-file", "-"], body=body)
    return f"created {created.strip()}"


def _issue_title(prefix: str, summary: dict[str, Any]) -> str:
    build = str(summary.get("build_sha", ""))[:7]
    return f"{prefix} {summary.get('new_count', 0)} new finding(s) on {summary.get('environment', '')} (build {build})"


def _prepare_summary(
    records: list[dict[str, Any]],
    update: evidence.StoreUpdate,
    store: dict[str, Any],
    run_meta: dict[str, Any],
    *,
    rejected_count: int,
    cap: int,
) -> dict[str, Any]:
    summary = triage.build_summary(records, update, run_meta, rejected_count=rejected_count, store=store, issue_body_cap=cap)
    summary["issue_body"] = triage.render_issue_body(summary, cap=cap)
    summary["issue_title"] = _issue_title(str(run_meta["issue_prefix"]), summary)
    return summary


def _check_config_routes(config: dict[str, Any]) -> None:
    """Fail before the browser opens when a configured route is denied."""

    routes = config.get("routes")
    if not isinstance(routes, list) or not routes:
        raise ExplorerError("config.routes must be a non-empty array")
    violations = safety.check_routes([route for route in routes if isinstance(route, dict)])
    if violations:
        detail = ", ".join(f"{violation['path']} ({violation['marker']})" for violation in violations)
        raise ExplorerError(f"configured routes hit the safety deny list: {detail}")


def run_stage(args: argparse.Namespace) -> int:  # NOSONAR python:S3776 - one linear fail-closed pipeline stage; the step order is the safety contract
    config = _load_config(_config_path(args.config))
    _check_config_routes(config)
    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR pythonsecurity:S8707 - --evidence-dir is the workflow artifact path
    screenshots_dir = evidence_dir / "screenshots"
    prefix = _issue_prefix(args, config)
    cap = _issue_cap(args, config)

    raw_path = Path(args.raw_jsonl) if args.raw_jsonl else evidence_dir / "raw.jsonl"
    if not args.raw_jsonl:
        exit_code = _run_agent_driver(args, raw_path) if args.driver == "agent" else _run_deterministic_driver(args, raw_path, screenshots_dir)
        if exit_code != 0:
            raise ExplorerError(f"driver exited {exit_code}; evidence may be partial at {raw_path}")

    if not raw_path.exists():
        raise ExplorerError(f"no raw evidence at {raw_path}")

    raw_records, parse_rejected = evidence.read_jsonl(raw_path)
    redacted = [evidence.redact_record(record) for record in raw_records]
    partition = evidence.partition_records(redacted)
    rejected = [*parse_rejected, *partition.rejected]
    valid = [evidence.strip_source_line(record) for record in partition.valid]
    evidence.write_jsonl(evidence_dir / "evidence.jsonl", valid)
    evidence.write_jsonl(evidence_dir / "rejected.jsonl", rejected)

    # A rejected error record is a lost finding: the store would see no errors,
    # has_new would be false and the workflow would be green. Fail instead.
    lost_errors = evidence.rejected_errors(rejected)
    if lost_errors:
        detail = ", ".join(f"line {entry.get('line', '?')} route {entry.get('route', '?')}" for entry in lost_errors[:5])
        raise ExplorerError(f"{len(lost_errors)} captured error record(s) were rejected by the evidence schema ({detail}); an error the schema drops must fail the run, never pass as an all-clear")

    if not valid:
        raise ExplorerError(f"no record met the evidence schema ({len(rejected)} rejected); a run with no valid evidence is not clean")

    store_path = Path(args.store)
    store = evidence.load_store(store_path)
    update = evidence.update_store(store, valid, run_id=args.run_id, now=_utc_now())
    evidence.save_store(store_path, store)

    run_meta = {
        "run_id": args.run_id,
        "build_sha": args.build_sha,
        "environment": args.environment,
        "generated_at": _utc_now().isoformat(),
        "issue_prefix": prefix,
    }
    summary = _prepare_summary(valid, update, store, run_meta, rejected_count=len(rejected), cap=cap)
    (evidence_dir / SUMMARY_JSON).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")  # NOSONAR pythonsecurity:S8707 - writes under the workflow artifact dir
    (evidence_dir / "summary.md").write_text(triage.render_markdown_summary(summary), encoding="utf-8")  # NOSONAR pythonsecurity:S8707 - writes under the workflow artifact dir

    _write_github_output(
        args.github_output,
        {
            "has_new": "true" if summary["has_new"] else "false",
            "new_count": summary["new_count"],
            "repeated_count": summary["repeated_count"],
            "rejected": len(rejected),
            "summary_path": str(evidence_dir / SUMMARY_JSON),
        },
    )

    if args.print_issue_body:
        sys.stdout.write(summary["issue_body"])
    elif (summary["has_new"] or summary["repeated_count"] > 0) and not args.report_only:
        outcome = upsert_issue(
            repo=args.repo,
            prefix=prefix,
            title=summary["issue_title"],
            body=summary["issue_body"],
        )
        sys.stdout.write(f"explorer issue: {outcome}\n")

    if args.fail_on_new and summary["has_new"]:
        return EXIT_NEW_FINDINGS
    return EXIT_OK


def report_stage(args: argparse.Namespace) -> int:
    summary_path = Path(args.evidence_dir) / SUMMARY_JSON
    if not summary_path.exists():
        raise ExplorerError(f"no summary at {summary_path}; run --stage run first")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707 - --evidence-dir is the workflow artifact path
    if args.report_only:
        sys.stdout.write("report-only: no issue will be opened or refreshed\n")
        return EXIT_OK
    if not summary.get("has_new") and int(summary.get("repeated_count", 0)) == 0:
        sys.stdout.write("all clear: no new or recurring findings, no issue opened\n")
        return EXIT_OK
    config = _load_config(_config_path(args.config))
    prefix = _issue_prefix(args, config)
    outcome = upsert_issue(
        repo=args.repo,
        prefix=prefix,
        title=str(summary.get("issue_title") or _issue_title(prefix, summary)),
        body=str(summary.get("issue_body") or ""),
    )
    sys.stdout.write(f"explorer issue: {outcome}\n")
    return EXIT_OK


def triage_stage(args: argparse.Namespace) -> int:  # NOSONAR python:S3776 - one linear verdict-recording stage; the accept/confirm order is the contract
    """Record a human verdict on one or more stored findings."""

    store_path = Path(args.store)
    store = evidence.load_store(store_path)
    if args.list_findings:
        for finding in sorted(store.get("findings", {}).values(), key=lambda item: (item.get("route", ""), item.get("error_signature", ""))):
            if finding.get("accepted"):
                verdict = "accepted"
            elif finding.get("confirmed"):
                verdict = "confirmed"
            else:
                verdict = "untriaged"
            sys.stdout.write(f"{finding.get('fingerprint')}  {verdict}  {finding.get('route')}  {finding.get('error_signature')}\n")
        return EXIT_OK
    if not args.accept and not args.confirm:
        raise ExplorerError("--stage triage needs --accept <fingerprint>, --confirm <fingerprint> or --list")
    changed = 0
    for fingerprint in args.accept or []:
        evidence.mark_finding(store, fingerprint, accepted=True)
        changed += 1
    for fingerprint in args.confirm or []:
        evidence.mark_finding(store, fingerprint, accepted=False, confirmed=True)
        changed += 1
    evidence.save_store(store_path, store)
    sys.stdout.write(f"triaged {changed} finding(s) in {store_path}\n")
    return EXIT_OK


def _default_run_id(build_sha: str) -> str:
    stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{build_sha[:7] or 'unknown'}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Nightly read-only explorer (FAR-2707).")
    parser.add_argument("--stage", choices=("run", "report", "triage"), default="run")
    parser.add_argument("--config", default="configs/nightly-explorer.json")
    parser.add_argument(
        "--evidence-dir",
        default=os.environ.get("EVIDENCE_DIR") or DEFAULT_EVIDENCE_DIR,
        help="artifact directory (defaults to $EVIDENCE_DIR, then .nightly-explorer)",
    )
    parser.add_argument("--store", default="", help="findings store (defaults to <evidence-dir>/findings-store.json)")
    parser.add_argument("--driver", choices=("deterministic", "agent"), default="deterministic")
    parser.add_argument("--raw-jsonl", default="", help="consume an existing raw JSONL instead of crawling")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--build-sha", default=os.environ.get("BUILD_SHA") or os.environ.get("GITHUB_SHA") or "unknown")
    parser.add_argument("--environment", default="control.farna.dev")
    parser.add_argument("--base-url", default=os.environ.get("EXPLORER_BASE_URL", ""))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO))
    parser.add_argument("--issue-prefix", default="", help="override issue.title_prefix from the config")
    parser.add_argument("--max-issue-findings", type=int, default=0, help="override triage.top_n_new_findings")
    parser.add_argument("--report-only", action="store_true", help="never open or refresh the issue")
    parser.add_argument("--print-issue-body", action="store_true", help="print the capped issue body and exit")
    parser.add_argument("--github-output", default="")
    parser.add_argument("--fail-on-new", action="store_true", help="exit 3 when new findings are present")
    parser.add_argument("--accept", action="append", default=[], help="fingerprint to mark as an accepted false positive")
    parser.add_argument("--confirm", action="append", default=[], help="fingerprint to mark as a confirmed real finding")
    parser.add_argument("--list", dest="list_findings", action="store_true", help="list the store's findings and verdicts")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run_id:
        args.run_id = _default_run_id(args.build_sha)
    if not args.store:
        args.store = str(Path(args.evidence_dir) / "findings-store.json")
    try:
        if args.stage == "report":
            return report_stage(args)
        if args.stage == "triage":
            return triage_stage(args)
        return run_stage(args)
    except (ExplorerError, evidence.EvidenceError, evidence.StoreError, OSError, ValueError) as exc:
        sys.stderr.write(f"nightly explorer failed: {exc}\n")
        return EXIT_FAILURE


if __name__ == "__main__":  # pragma: no cover - exercised by the workflow, not pytest
    raise SystemExit(main())
