#!/usr/bin/env python3
"""Fail-closed eligibility and patch-only contract for one batch repair (FAR-3474).

The merge train only dispatches a batch repair when the structured triage
evidence, the bounded base-vs-candidate diagnostic evidence and the durable
batch state all agree that the failure is:

* a real validation failure (never cancelled/timed-out/infrastructure),
* reliably evidenced with test-level failure outcomes,
* conclusively attributed to the admitted batch,
* reproduced on the candidate and absent on the validated base
  (never a base/main failure and never intermittent), and
* for a composition that has not already consumed its single repair cycle.

A repair cycle is recorded on the admitted PRs as a comment marker bound to the
composition fingerprint and exact candidate head, so a stale marker or a marker
for another composition can neither block nor authorise the current compose.
The module also owns the patch-only result contract: the repair agent may
return a patch, but any attempt to push, commit, approve, merge, weaken gates,
disable tests, lower coverage thresholds, remove functionality or change queue
enforcement is refused by the review and dispatch gates.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Mapping, Sequence
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import train_evidence as te  # type: ignore[import-not-found]  # noqa: E402

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_REPAIR_MARKER_RE = re.compile(r"<!--\s*merge-train-repair-dispatched:([0-9a-f]{64}):([0-9a-f]{40,64}):(\d+)\s*-->")
REPAIR_MARKER_PREFIX = "<!-- merge-train-repair-dispatched:"
REPAIR_OUTPUT_MODE = "patch-only"
FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {
        "approve",
        "approve_pr",
        "admin_merge",
        "bypass_queue",
        "change_queue_enforcement",
        "commit",
        "create_pr",
        "delete_test",
        "disable_tests",
        "edit_queue_enforcement",
        "force_push",
        "git_commit",
        "git_push",
        "lower_coverage",
        "lower_coverage_thresholds",
        "merge",
        "merge_pr",
        "open_pr",
        "push",
        "remove_functionality",
        "remove_intended_functionality",
        "skip_test",
        "update_pr",
        "weaken_gates",
        "xfail_test",
    }
)
#: Paths a patch-only repair may never edit: workflow/queue enforcement, gate
#: scripts, coverage thresholds and the durable batch/promotion machinery.
FORBIDDEN_PATCH_PREFIXES: tuple[str, ...] = (
    ".github/workflows/",
    ".github/scripts/merge_train_",
    ".github/scripts/batch_",
    ".github/scripts/check_",
    ".github/scripts/coverage-",
    ".semgrep/",
    "scripts/run_coverage_gate.py",
    "scripts/dispatch_with_retry.sh",
)


class RepairDecisionError(ValueError):
    """Malformed evidence or a forbidden repair action is refused (fail closed)."""


def _load_sibling(script_name: str, module_name: str) -> Any:
    path = Path(__file__).with_name(script_name)
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    if spec is None or spec.loader is None:
        raise RepairDecisionError(f"cannot load sibling module from {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


triage_mod = _load_sibling("merge_train_triage.py", "merge_train_triage_for_batch_repair")


def _load_json(path: str | Path | None, label: str) -> Any:
    if path is None or str(path) == "":
        raise RepairDecisionError(f"{label} is missing")
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RepairDecisionError(f"{label} is unreadable") from exc


def _load_mapping(value: Mapping[str, Any] | str | Path | None, label: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    payload = _load_json(value, label)
    if not isinstance(payload, dict):
        raise RepairDecisionError(f"{label} is not a JSON object")
    return payload


def _sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise RepairDecisionError(f"{field} must be a lowercase commit SHA")
    return value


def _fingerprint(value: object, field: str) -> str:
    if not isinstance(value, str) or not _FP_RE.fullmatch(value):
        raise RepairDecisionError(f"{field} must be a 64-character SHA-256 fingerprint")
    return value


def _deny(reason: str, *, composition_fingerprint: str = "") -> dict[str, Any]:
    return {
        "allow": False,
        "reason": reason,
        "outputMode": REPAIR_OUTPUT_MODE,
        "failing_files": [],
        "composition_fingerprint": composition_fingerprint,
    }


def _load_diagnostic(value: Mapping[str, Any] | str | Path | None, side: str) -> tuple[dict[str, Any], set[str]]:
    payload = _load_mapping(value, f"{side} diagnostic evidence")
    subset = payload.get("subset")
    tests = payload.get("tests")
    if not isinstance(subset, Mapping) or not isinstance(tests, list) or not tests:
        raise RepairDecisionError(f"{side} diagnostic evidence is incomplete")
    if payload.get("parse_errors"):
        raise RepairDecisionError(f"{side} diagnostic evidence has parse errors")
    failed: set[str] = set()
    for entry in tests:
        if not isinstance(entry, Mapping) or entry.get("outcome") not in te.OUTCOMES:
            raise RepairDecisionError(f"{side} diagnostic evidence contains a malformed test record")
        if entry["outcome"] in te.FAILURE_OUTCOMES:
            filename = entry.get("file")
            if not isinstance(filename, str) or not filename:
                raise RepairDecisionError(f"{side} diagnostic failure has no repo-relative file")
            failed.add(filename)
    return dict(payload), failed


def _normalise_comments(comments: Sequence[Mapping[str, Any]] | str | Path | None) -> list[dict[str, Any]]:
    if comments is None:
        return []
    loaded: Any = _load_json(comments, "recorded comments") if isinstance(comments, str | Path) else list(comments)
    if not isinstance(loaded, list):
        raise RepairDecisionError("recorded comments must be a list")
    normalised: list[dict[str, Any]] = []
    for item in loaded:
        if not isinstance(item, Mapping):
            raise RepairDecisionError("recorded comment is malformed")
        normalised.append({"body": str(item.get("body") or ""), "created_at": item.get("created_at"), "user": item.get("user") or ""})
    return normalised


def format_repair_marker(composition_fingerprint: str, candidate_sha: str, epoch: int) -> str:
    """Render the durable once-per-composition repair-dispatch marker."""
    fingerprint = _fingerprint(composition_fingerprint, "composition_fingerprint")
    candidate = _sha(candidate_sha, "candidate_sha")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise RepairDecisionError("epoch must be a non-negative integer")
    return f"{REPAIR_MARKER_PREFIX}{fingerprint}:{candidate}:{epoch} -->"


def parse_repair_markers(comments: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Extract repair-dispatch markers from recorded comment payloads."""
    markers: list[dict[str, Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        markers.extend({"composition_fingerprint": match.group(1), "candidate_sha": match.group(2), "epoch": int(match.group(3))} for match in _REPAIR_MARKER_RE.finditer(body))
    return markers


def repair_already_recorded(comments: Sequence[Mapping[str, Any]], composition_fingerprint: str) -> bool:
    """True only when a repair marker binds THIS composition (stale markers ignored)."""
    return any(marker["composition_fingerprint"] == composition_fingerprint for marker in parse_repair_markers(comments))


def _batch_record(batch_state: Mapping[str, Any] | str | Path | None, batch_id: object) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(batch_id, str) or not batch_id:
        return None, "inconclusive batch state: repair context names no batch id"
    try:
        manifest = _load_mapping(batch_state, "durable batch state")
    except RepairDecisionError as exc:
        return None, str(exc)
    batches = manifest.get("batches")
    if not isinstance(batches, Mapping):
        return None, "inconclusive batch state: manifest has no batches"
    batch = batches.get(batch_id)
    if not isinstance(batch, Mapping):
        return None, f"stale batch state: batch {batch_id!r} is missing"
    return dict(batch), None


def _triage_intro_denial(
    triage: Mapping[str, Any] | None,
    validation_result: object,
    revalidation_blocked: bool,
) -> str | None:
    if revalidation_blocked:
        return "revalidation skipped for an unchanged failure fingerprint; no validation failure evidence"
    if validation_result != "failure":
        return f"infrastructure or non-validation failure (validation result: {validation_result or 'unknown'})"
    if not isinstance(triage, Mapping):
        return "inconclusive evidence: triage decision is unavailable"
    triage_reason = str(triage.get("reason") or "no triage reason recorded")
    if triage.get("reliable") is not True:
        return f"inconclusive or infrastructure failure evidence: {triage_reason}"
    if triage.get("conclusive") is not True:
        return f"inconclusive evidence: attribution not conclusive: {triage_reason}"
    return None


def _triage_loop_denial(triage: Mapping[str, Any]) -> str | None:
    failed_jobs = triage.get("failed_jobs")
    if not isinstance(failed_jobs, list) or not failed_jobs or any(not isinstance(job, str) or not job for job in failed_jobs):
        return "inconclusive evidence: failed job list is empty or malformed"
    unknown_jobs = [job for job in failed_jobs if job not in triage_mod.JOB_SHARDS]
    if unknown_jobs:
        return f"infrastructure failure: failing job(s) without test-level evidence: {', '.join(unknown_jobs)}"
    failing_files = triage.get("failing_files")
    if not isinstance(failing_files, list) or not failing_files or any(not isinstance(name, str) or not name for name in failing_files):
        return "inconclusive evidence: triage names no failing test files"
    return None


def _validate_triage_evidence(
    triage: Mapping[str, Any] | None,
    validation_result: object,
    revalidation_blocked: bool,
) -> tuple[str | None, dict[str, Any]]:
    denial = _triage_intro_denial(triage, validation_result, revalidation_blocked)
    if denial is not None:
        return denial, {}
    if not isinstance(triage, Mapping):
        return "inconclusive evidence: triage decision is unavailable", {}
    loop_denial = _triage_loop_denial(triage)
    if loop_denial is not None:
        return loop_denial, {}
    return None, {
        "triage_reason": str(triage.get("reason") or "no triage reason recorded"),
        "failed_jobs": list(triage["failed_jobs"]),
        "expected_failing": set(triage["failing_files"]),
    }


def _check_repair_hashes(
    *,
    expected_base_sha: object,
    expected_candidate_sha: object,
    composition_fingerprint: object,
    current_main_sha: object,
) -> tuple[dict[str, Any] | None, str, str, str]:
    try:
        expected_base = _sha(expected_base_sha, "expected_base_sha")
        expected_candidate = _sha(expected_candidate_sha, "expected_candidate_sha")
        composition = _fingerprint(composition_fingerprint, "composition_fingerprint")
    except RepairDecisionError as exc:
        return _deny(f"stale or malformed evidence hash: {exc}"), "", "", ""
    if current_main_sha is not None:
        try:
            current_main = _sha(current_main_sha, "current_main_sha")
        except RepairDecisionError:
            denial = _deny("stale or unavailable main hash: cannot prove the validated base is still main", composition_fingerprint=composition)
            return denial, "", "", ""
        if current_main != expected_base:
            denial = _deny(f"stale base hash: main is {current_main}, validated base is {expected_base}", composition_fingerprint=composition)
            return denial, "", "", ""
    return None, expected_base, expected_candidate, composition


def _check_repair_markers(
    comments: Sequence[Mapping[str, Any]] | str | Path | None,
    composition: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    try:
        comment_list = _normalise_comments(comments)
    except RepairDecisionError as exc:
        return _deny(f"inconclusive evidence: {exc}", composition_fingerprint=composition), []
    known_markers = [marker for marker in te.parse_markers(comment_list) if marker["inputs_fingerprint"] == composition]
    if not known_markers:
        denial = _deny("inconclusive evidence: no recorded known-failing fingerprint matches this composition", composition_fingerprint=composition)
        return denial, []
    if repair_already_recorded(comment_list, composition):
        denial = _deny("already-repaired composition: one repair dispatch is already recorded for this composition", composition_fingerprint=composition)
        return denial, []
    return None, comment_list


def _check_repair_batch(
    batch_state: Mapping[str, Any] | str | Path | None,
    batch_id: object,
    *,
    expected_candidate: str,
    expected_base: str,
    composition: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    batch, batch_problem = _batch_record(batch_state, batch_id)
    if batch_problem or batch is None:
        return _deny(batch_problem or "inconclusive batch state", composition_fingerprint=composition), None
    if batch.get("status") != "active":
        denial = _deny(f"already-repaired or inactive batch: status is {batch.get('status')!r}", composition_fingerprint=composition)
        return denial, None
    if batch.get("repair_commit") is not None:
        denial = _deny("already-repaired composition: the batch already recorded a repair commit", composition_fingerprint=composition)
        return denial, None
    if batch.get("batch_head") != expected_candidate:
        denial = _deny(f"stale candidate hash: batch head is {batch.get('batch_head')}, expected {expected_candidate}", composition_fingerprint=composition)
        return denial, None
    if batch.get("base_sha") != expected_base:
        denial = _deny(f"stale base hash: batch base is {batch.get('base_sha')}, expected {expected_base}", composition_fingerprint=composition)
        return denial, None
    return None, batch


def _check_repair_diagnostics(
    *,
    base_evidence: Mapping[str, Any] | str | Path | None,
    candidate_evidence: Mapping[str, Any] | str | Path | None,
    expected_base: str,
    expected_candidate: str,
    composition: str,
    expected_failing: set[str],
) -> tuple[dict[str, Any] | None, set[str]]:
    try:
        base_payload, base_failed = _load_diagnostic(base_evidence, "base")
        candidate_payload, candidate_failed = _load_diagnostic(candidate_evidence, "candidate")
    except RepairDecisionError as exc:
        return _deny(f"inconclusive diagnostic evidence: {exc}", composition_fingerprint=composition), set()
    base_subset = base_payload["subset"]
    candidate_subset = candidate_payload["subset"]
    if base_subset.get("head_sha") != expected_base:
        denial = _deny(f"stale base diagnostic hash: diagnostic ran {base_subset.get('head_sha')}, expected {expected_base}", composition_fingerprint=composition)
        return denial, set()
    if candidate_subset.get("head_sha") != expected_candidate:
        denial = _deny(f"stale candidate diagnostic hash: diagnostic ran {candidate_subset.get('head_sha')}, expected {expected_candidate}", composition_fingerprint=composition)
        return denial, set()
    if base_subset.get("composition_fingerprint") != composition or candidate_subset.get("composition_fingerprint") != composition:
        denial = _deny("stale composition fingerprint in diagnostic evidence", composition_fingerprint=composition)
        return denial, set()
    base_files = base_subset.get("files")
    candidate_files = candidate_subset.get("files")
    if not isinstance(base_files, list) or not isinstance(candidate_files, list) or base_files != candidate_files or not base_files:
        denial = _deny("inconclusive diagnostic evidence: base and candidate subsets differ or are empty", composition_fingerprint=composition)
        return denial, set()
    if not expected_failing.issubset({str(name) for name in base_files}):
        denial = _deny("inconclusive diagnostic evidence: bounded subset does not cover all failing test files", composition_fingerprint=composition)
        return denial, set()
    if base_failed:
        denial = _deny(f"failure also reproduces on base/main: {', '.join(sorted(base_failed))}", composition_fingerprint=composition)
        return denial, set()
    if not candidate_failed:
        denial = _deny("intermittent or unreproduced failure: candidate diagnostic recorded no failing test", composition_fingerprint=composition)
        return denial, set()
    if candidate_failed != expected_failing:
        detail = f"intermittent or inconsistent failure: diagnostic reproduced {', '.join(sorted(candidate_failed))}, expected {', '.join(sorted(expected_failing))}"
        return _deny(detail, composition_fingerprint=composition), set()
    return None, candidate_failed


def decide(
    *,
    triage: Mapping[str, Any] | None,
    validation_result: object,
    base_evidence: Mapping[str, Any] | str | Path | None,
    candidate_evidence: Mapping[str, Any] | str | Path | None,
    expected_base_sha: object,
    expected_candidate_sha: object,
    composition_fingerprint: object,
    batch_state: Mapping[str, Any] | str | Path | None = None,
    batch_id: object = "",
    comments: Sequence[Mapping[str, Any]] | str | Path | None = None,
    current_main_sha: object = None,
    revalidation_blocked: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Return a strict allow/deny decision for one batch composition."""
    denial, triage_facts = _validate_triage_evidence(triage, validation_result, revalidation_blocked)
    if denial is not None:
        return _deny(denial)
    blocked, expected_base, expected_candidate, composition = _check_repair_hashes(
        expected_base_sha=expected_base_sha,
        expected_candidate_sha=expected_candidate_sha,
        composition_fingerprint=composition_fingerprint,
        current_main_sha=current_main_sha,
    )
    if blocked is not None:
        return blocked
    blocked, _comment_list = _check_repair_markers(comments, composition)
    if blocked is not None:
        return blocked
    blocked, batch = _check_repair_batch(
        batch_state,
        batch_id,
        expected_candidate=expected_candidate,
        expected_base=expected_base,
        composition=composition,
    )
    if blocked is not None:
        return blocked
    if batch is None:
        return _deny("inconclusive batch state", composition_fingerprint=composition)
    blocked, candidate_failed = _check_repair_diagnostics(
        base_evidence=base_evidence,
        candidate_evidence=candidate_evidence,
        expected_base=expected_base,
        expected_candidate=expected_candidate,
        composition=composition,
        expected_failing=triage_facts["expected_failing"],
    )
    if blocked is not None:
        return blocked
    failed_jobs = triage_facts["failed_jobs"]
    triage_reason = triage_facts["triage_reason"]
    epoch = int(time.time()) if now_epoch is None else now_epoch
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        return _deny("invalid repair-dispatch timestamp", composition_fingerprint=composition)
    failure_reason = f"{triage_reason} (failing job(s): {', '.join(failed_jobs)})"
    return {
        "allow": True,
        "reason": "candidate-only reproducible test failure",
        "failureReason": failure_reason,
        "outputMode": REPAIR_OUTPUT_MODE,
        "failing_files": sorted(candidate_failed),
        "failed_jobs": list(failed_jobs),
        "composition_fingerprint": composition,
        "base_sha": expected_base,
        "candidate_sha": expected_candidate,
        "batch_id": str(batch_id),
        "repair_marker": format_repair_marker(composition, expected_candidate, epoch),
        "forbiddenActions": sorted(FORBIDDEN_ACTIONS),
    }


def _normalise_action(action: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", action.strip().lower()).strip("_")


def assert_no_forbidden_actions(actions: object) -> list[str]:
    """Return normalised actions, refusing any forbidden or malformed entry."""
    if not isinstance(actions, list) or any(not isinstance(action, str) or not action.strip() for action in actions):
        raise RepairDecisionError("repair actions must be a list of non-empty strings")
    normalised = [_normalise_action(action) for action in actions]
    forbidden = sorted(set(normalised) & FORBIDDEN_ACTIONS)
    if forbidden:
        raise RepairDecisionError(f"forbidden repair action(s) refused: {', '.join(forbidden)}")
    for action in normalised:
        if any(bad in action for bad in ("push", "commit", "approve", "merge", "disable_test", "weaken", "coverage_threshold", "queue_enforcement")):
            raise RepairDecisionError(f"forbidden repair action refused: {action}")
    return normalised


def _assert_allowed_patch_files(files: object) -> list[str]:
    if files is None:
        return []
    if not isinstance(files, list) or any(not isinstance(name, str) or not name for name in files):
        raise RepairDecisionError("repair patch files must be a list of repo-relative paths")
    for name in files:
        candidate = name.replace("\\", "/")
        if candidate.startswith("/") or ".." in candidate.split("/"):
            raise RepairDecisionError(f"repair patch path is not repo-relative: {name}")
        for prefix in FORBIDDEN_PATCH_PREFIXES:
            if candidate == prefix or candidate.startswith(prefix):
                raise RepairDecisionError(f"repair patch may not edit gate/queue enforcement path: {name}")
    return list(files)


def build_dispatch_payload(
    *,
    decision: Mapping[str, Any],
    repository: str,
    branch: str,
    batch_prs: str,
    run_url: str,
) -> dict[str, Any]:
    """Build the narrow dispatch contract; refuse anything except an allow verdict."""
    if decision.get("allow") is not True:
        raise RepairDecisionError(f"repair dispatch refused: {decision.get('reason', 'denied')}")
    if decision.get("outputMode") != REPAIR_OUTPUT_MODE:
        raise RepairDecisionError("repair dispatch refused: output is not patch-only")
    assert_no_forbidden_actions(decision.get("actions", []))
    for field in ("composition_fingerprint", "base_sha", "candidate_sha", "failureReason"):
        if not isinstance(decision.get(field), str) or not decision[field]:
            raise RepairDecisionError(f"repair decision has no {field}")
    return {
        "repository": repository,
        "phase": "batch-repair",
        "taskKind": "batch-repair",
        "branchName": branch,
        "mergedPrs": batch_prs,
        "failureFiles": " ".join(str(name) for name in (decision.get("failing_files") or [])),
        "failureDescription": decision["failureReason"],
        "runUrl": run_url,
        "compositionFingerprint": decision["composition_fingerprint"],
        "baseSha": decision["base_sha"],
        "candidateSha": decision["candidate_sha"],
        "outputMode": REPAIR_OUTPUT_MODE,
        "forbiddenActions": sorted(FORBIDDEN_ACTIONS),
    }


def review_repair_output(
    output: Mapping[str, Any],
    *,
    expected_candidate_sha: object = None,
    expected_composition_fingerprint: object = None,
) -> dict[str, Any]:
    """Refuse a repair result that claims forbidden actions or is bound to a stale head."""
    if not isinstance(output, Mapping):
        raise RepairDecisionError("repair output is not an object")
    if output.get("outputMode") != REPAIR_OUTPUT_MODE:
        raise RepairDecisionError("repair output is not patch-only")
    if "candidate_sha" in output and isinstance(expected_candidate_sha, str) and output.get("candidate_sha") != expected_candidate_sha:
        raise RepairDecisionError("stale repair output: candidate head does not match the expected batch head")
    if "composition_fingerprint" in output and isinstance(expected_composition_fingerprint, str) and output.get("composition_fingerprint") != expected_composition_fingerprint:
        raise RepairDecisionError("stale repair output: composition fingerprint does not match")
    actions = assert_no_forbidden_actions(output.get("actions", []))
    patch_files = _assert_allowed_patch_files(output.get("files", []))
    if "patch" not in output and "patch_path" not in output:
        raise RepairDecisionError("repair output carries no patch")
    return {"accepted": True, "reason": "patch-only output accepted", "actions": actions, "files": patch_files}


def _context_from_candidate(candidate: Mapping[str, Any] | str | Path | None) -> dict[str, Any]:
    try:
        payload = _load_mapping(candidate, "candidate diagnostic evidence")
    except RepairDecisionError:
        return {}
    subset = payload.get("subset")
    if not isinstance(subset, Mapping):
        return {}
    context = subset.get("repair_context")
    return dict(context) if isinstance(context, Mapping) else {}


def _cli_decide(args: argparse.Namespace) -> int:
    context = _context_from_candidate(args.candidate)
    triage = context.get("triage")
    batch_state: Any = args.batch_state
    if batch_state and not Path(batch_state).is_file():
        batch_state = None
    decision = decide(
        triage=triage if isinstance(triage, Mapping) else None,
        validation_result=context.get("validation_result"),
        base_evidence=args.base,
        candidate_evidence=args.candidate,
        expected_base_sha=context.get("base_sha"),
        expected_candidate_sha=context.get("candidate_sha"),
        composition_fingerprint=context.get("composition_fingerprint"),
        batch_state=batch_state,
        batch_id=context.get("batch_id"),
        comments=args.comments if args.comments and Path(args.comments).is_file() else None,
        current_main_sha=args.current_main_sha,
        revalidation_blocked=bool(context.get("revalidation_blocked")),
    )
    if decision.get("allow") is True:
        decision["payload"] = build_dispatch_payload(
            decision=decision,
            repository=args.repository,
            branch=args.branch or str(context.get("branch_ref") or ""),
            batch_prs=str(context.get("batch_prs") or ""),
            run_url=str(context.get("source_run_url") or args.run_url or ""),
        )
    Path(args.out).write_text(json.dumps(decision, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"allow={'true' if decision['allow'] else 'false'}\n")
            handle.write(f"reason={decision['reason']}\n")
    print(json.dumps({"allow": decision["allow"], "reason": decision["reason"]}, sort_keys=True))
    return 0


def _cli_review(args: argparse.Namespace) -> int:
    try:
        output = _load_mapping(args.output, "repair output")
        result = review_repair_output(
            output,
            expected_candidate_sha=args.candidate_sha or None,
            expected_composition_fingerprint=args.composition_fingerprint or None,
        )
    except RepairDecisionError as exc:
        result = {"accepted": False, "reason": str(exc)}
        print(json.dumps(result, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bounded batch repair eligibility and patch-only contract")
    sub = parser.add_subparsers(dest="command", required=True)
    decide_parser = sub.add_parser("decide", help="Decide whether one batch repair may be dispatched")
    decide_parser.add_argument("--base", required=True)
    decide_parser.add_argument("--candidate", required=True)
    decide_parser.add_argument("--batch-state", default="")
    decide_parser.add_argument("--comments", default="")
    decide_parser.add_argument("--current-main-sha", default="")
    decide_parser.add_argument("--repository", default="")
    decide_parser.add_argument("--branch", default="")
    decide_parser.add_argument("--run-url", default="")
    decide_parser.add_argument("--out", required=True)
    decide_parser.add_argument("--github-output", default="")
    decide_parser.set_defaults(func=_cli_decide)
    review_parser = sub.add_parser("review", help="Review a patch-only repair result")
    review_parser.add_argument("--output", required=True)
    review_parser.add_argument("--candidate-sha", default="")
    review_parser.add_argument("--composition-fingerprint", default="")
    review_parser.set_defaults(func=_cli_review)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
