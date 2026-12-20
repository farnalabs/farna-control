#!/usr/bin/env python3
"""Independent repair review and landing evidence gate (FAR-3475).

A published repair is never landed on the strength of the repair agent's own
claim or an unreviewed patch. This module owns:

* **Reviewer independence.** The reviewer identity must differ from every
  original source-PR author, the repair commit authors, the batch PR author and
  the trusted publication identity - no self-approval is accepted.
* **Requirements + combined-diff judgement.** A reviewer decision binds the exact
  repaired head, repair commit, pre-repair candidate head and composition
  fingerprint, names every original source PR it judged, and carries the SHA-256
  digest of the combined diff it reviewed (``git diff base..repaired_head``).
* **Full validation bound to the repaired head.** The recorded validation run
  must target the exact repaired head and repair commit and be fully green (no
  failed jobs). A validation bound to the pre-repair candidate or another batch
  never satisfies the gate.
* **Landing evidence gate.** When a batch carries a repair commit, promotion and
  the merge queue refuse to land unless the durable manifest holds a complete
  repair proof, an approved independent reviewer decision and a green full
  validation run bound to the repaired head. A batch with no repair is unchanged.

The module is standard-library only and loads the sibling ``batch_state`` (and,
for pure contracts, no GitHub client) so its decision helpers are unit-testable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
FP_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GIT_TIMEOUT_SECONDS = 120


class RepairReviewError(ValueError):
    """A repair review, validation record or landing evidence check was refused."""


def _load_sibling(script_name: str, module_name: str) -> Any:
    path = Path(__file__).with_name(script_name)
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    if spec is None or spec.loader is None:
        raise RepairReviewError(f"cannot load sibling module from {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


batch_state = _load_sibling("batch_state.py", "batch_state_for_repair_review")


# ---------------------------------------------------------------------------
# Small validation / process helpers
# ---------------------------------------------------------------------------


def _sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise RepairReviewError(f"{field} must be a lowercase commit SHA")
    return value


def _fingerprint(value: object, field: str) -> str:
    if not isinstance(value, str) or not FP_RE.fullmatch(value):
        raise RepairReviewError(f"{field} must be a 64-character SHA-256 fingerprint")
    return value


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(argv: Sequence[str], *, cwd: str | Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(list(argv), cwd=None if cwd is None else str(cwd), capture_output=True, text=True, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RepairReviewError(f"could not run {argv[0]}: {exc}") from exc


def _gh(*args: str) -> str:
    proc = _run(["gh", *args])
    if proc.returncode != 0:
        lines = [line for line in ((proc.stderr or proc.stdout or "").splitlines()) if line.strip()]
        detail = lines[-1].strip() if lines else ""
        raise RepairReviewError(f"gh {' '.join(args[:3])} exited {proc.returncode}: {detail[:500]}")
    return proc.stdout


def _parse_json_object(text: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RepairReviewError(f"{label} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise RepairReviewError(f"{label} is not a JSON object")
    return data


# ---------------------------------------------------------------------------
# Pure review contracts
# ---------------------------------------------------------------------------


def _parse_source_pr_item(item: object) -> int | None:
    if isinstance(item, bool):
        return None
    if isinstance(item, int):
        return item if item > 0 else None
    if isinstance(item, str):
        cleaned = item.strip().lstrip("#")
        if not cleaned.isdigit():
            return None
        value = int(cleaned)
        return value if value >= 1 else None
    return None


def _normalise_source_prs(raw: object) -> list[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        return []
    numbers: list[int] = []
    for item in raw:
        number = _parse_source_pr_item(item)
        if number is None:
            return []
        numbers.append(number)
    if len(set(numbers)) != len(numbers):
        return []
    return numbers


def _decision_field(decision: Mapping[str, Any], *names: str) -> object:
    for name in names:
        if name in decision:
            return decision[name]
    return None


def _head_binding_problems(
    *,
    head: object,
    batch: Mapping[str, Any],
    repair_commit: object,
    expected_batch_head: object,
    expected_repair_commit: object,
) -> list[str]:
    problems: list[str] = []
    batch_head = batch.get("batch_head")
    batch_repair_commit = batch.get("repair_commit")
    if not isinstance(head, str) or head != batch_head:
        problems.append(f"reviewer decision head {head!r} does not bind the exact repaired batch head {batch_head!r}")
    if expected_batch_head is not None and head != expected_batch_head:
        problems.append(f"reviewer decision head {head!r} does not match expected repaired head {expected_batch_head!r}")
    if not isinstance(repair_commit, str) or repair_commit != batch_repair_commit:
        problems.append(f"reviewer decision repair_commit {repair_commit!r} does not bind the recorded repair commit {batch_repair_commit!r}")
    if expected_repair_commit is not None and repair_commit != expected_repair_commit:
        problems.append(f"reviewer decision repair_commit {repair_commit!r} does not match expected {expected_repair_commit!r}")
    return problems


def _hash_binding_problems(
    *,
    composition: object,
    candidate: object,
    expected_composition_fingerprint: object,
    expected_candidate_sha: object,
) -> list[str]:
    problems: list[str] = []
    if not isinstance(composition, str) or not FP_RE.fullmatch(composition):
        problems.append("reviewer decision does not carry a valid composition_fingerprint")
    if expected_composition_fingerprint is not None and composition != expected_composition_fingerprint:
        problems.append("reviewer decision composition_fingerprint does not match the expected composition")
    if not isinstance(candidate, str) or not SHA_RE.fullmatch(candidate):
        problems.append("reviewer decision does not carry a valid pre-repair candidate_sha")
    if expected_candidate_sha is not None and candidate != expected_candidate_sha:
        problems.append("reviewer decision candidate_sha does not match the expected candidate head")
    return problems


def _proof_field_problems(
    *,
    candidate: object,
    composition: object,
    head: object,
    repair_commit: object,
    repair_proof: Mapping[str, Any] | None,
) -> list[str]:
    if not isinstance(repair_proof, Mapping):
        return []
    problems: list[str] = []
    if candidate != repair_proof.get("candidate_sha"):
        problems.append("reviewer decision candidate_sha does not match the repair proof")
    if composition != repair_proof.get("composition_fingerprint"):
        problems.append("reviewer decision composition_fingerprint does not match the repair proof")
    if head != repair_proof.get("repaired_head"):
        problems.append("reviewer decision head does not match the repair proof")
    if repair_commit != repair_proof.get("repair_commit"):
        problems.append("reviewer decision repair_commit does not match the repair proof")
    return problems


def _source_and_diff_problems(
    *,
    source_prs: list[int] | None,
    diff_raw: object,
    batch: Mapping[str, Any],
    combined_diff_sha256: object,
) -> list[str]:
    problems: list[str] = []
    batch_numbers = sorted(int(source["number"]) for source in batch.get("sources", []))
    if source_prs is None or sorted(source_prs) != batch_numbers:
        problems.append(f"reviewer decision must judge the original PR requirements {batch_numbers}, got {source_prs!r}")
    if not isinstance(diff_raw, str) or not FP_RE.fullmatch(diff_raw):
        problems.append("reviewer decision does not carry a valid combined_diff_sha256 for the combined diff")
    elif combined_diff_sha256 is not None and diff_raw != combined_diff_sha256:
        problems.append("reviewer decision is stale: combined_diff_sha256 does not match the reviewed combined diff")
    return problems


def _reviewer_identity_state(
    reviewer_raw: object,
    decision_raw: object,
) -> tuple[str, str, bool, list[str]]:
    problems: list[str] = []
    reviewer = reviewer_raw.strip() if isinstance(reviewer_raw, str) else ""
    if not reviewer:
        problems.append("reviewer decision carries no reviewer identity")
    try:
        normalised_decision = batch_state.normalise_review_decision(decision_raw)
    except batch_state.ManifestInvalidError as exc:
        normalised_decision = ""
        problems.append(str(exc))
    approved = bool(reviewer and normalised_decision == "approved")
    if normalised_decision and normalised_decision != "approved":
        problems.append(f"reviewer decision is {normalised_decision!r}, not approved")
    return reviewer, normalised_decision, approved, problems


def _has_author_evidence(values: Sequence[object]) -> bool:
    return any(isinstance(value, str) and value.strip() for value in values)


def _author_evidence_problems(
    *,
    source_authors: Sequence[object],
    repair_authors: Sequence[object],
    require_author_evidence: bool,
) -> list[str]:
    if not require_author_evidence:
        return []
    problems: list[str] = []
    if not _has_author_evidence(source_authors):
        problems.append("source PR authors are unknown; cannot establish reviewer independence")
    if not _has_author_evidence(repair_authors):
        problems.append("repair commit authors are unknown; cannot establish reviewer independence")
    return problems


def _forbidden_reviewer_identities(
    *,
    source_authors: Sequence[object],
    repair_authors: Sequence[object],
    batch_author: object,
    publisher: object,
    repair_proof: Mapping[str, Any] | None,
) -> set[str]:
    forbidden: set[str] = set()
    for value in (*source_authors, *repair_authors, batch_author, publisher):
        if isinstance(value, str) and value.strip():
            forbidden.add(value.strip().lower())
    if isinstance(repair_proof, Mapping) and isinstance(repair_proof.get("published_by"), str):
        forbidden.add(str(repair_proof["published_by"]).strip().lower())
    return forbidden


def evaluate_reviewer_decision(
    *,
    reviewer_decision: Mapping[str, Any] | None,
    batch: Mapping[str, Any],
    repair_proof: Mapping[str, Any] | None = None,
    source_authors: Sequence[object] = (),
    repair_authors: Sequence[object] = (),
    batch_author: object = "",
    publisher: object = "",
    expected_batch_head: object = None,
    expected_repair_commit: object = None,
    expected_composition_fingerprint: object = None,
    expected_candidate_sha: object = None,
    combined_diff_sha256: object = None,
    require_author_evidence: bool = True,
) -> dict[str, Any]:
    """Evaluate a reviewer decision bound to the repaired head with no self-approval."""
    if not isinstance(reviewer_decision, Mapping):
        return {"ok": False, "approved": False, "reviewer": None, "problems": ["missing independent reviewer decision"]}
    candidate = _decision_field(reviewer_decision, "candidate_sha", "pre_repair_sha")
    head = _decision_field(reviewer_decision, "batch_head", "repaired_head")
    repair_commit = _decision_field(reviewer_decision, "repair_commit")
    composition = _decision_field(reviewer_decision, "composition_fingerprint")
    reviewer_raw = _decision_field(reviewer_decision, "reviewer", "reviewer_login")
    decision_raw = _decision_field(reviewer_decision, "decision", "verdict")
    source_prs = _normalise_source_prs(_decision_field(reviewer_decision, "source_prs", "requirements", "original_prs"))
    diff_raw = _decision_field(reviewer_decision, "combined_diff_sha256", "combined_diff_digest")

    problems: list[str] = []
    problems.extend(
        _head_binding_problems(
            head=head,
            batch=batch,
            repair_commit=repair_commit,
            expected_batch_head=expected_batch_head,
            expected_repair_commit=expected_repair_commit,
        )
    )
    problems.extend(
        _hash_binding_problems(
            composition=composition,
            candidate=candidate,
            expected_composition_fingerprint=expected_composition_fingerprint,
            expected_candidate_sha=expected_candidate_sha,
        )
    )
    problems.extend(
        _proof_field_problems(
            candidate=candidate,
            composition=composition,
            head=head,
            repair_commit=repair_commit,
            repair_proof=repair_proof,
        )
    )
    problems.extend(
        _source_and_diff_problems(
            source_prs=source_prs,
            diff_raw=diff_raw,
            batch=batch,
            combined_diff_sha256=combined_diff_sha256,
        )
    )
    reviewer, normalised_decision, approved, identity_problems = _reviewer_identity_state(reviewer_raw, decision_raw)
    problems.extend(identity_problems)
    forbidden = _forbidden_reviewer_identities(
        source_authors=source_authors,
        repair_authors=repair_authors,
        batch_author=batch_author,
        publisher=publisher,
        repair_proof=repair_proof,
    )
    problems.extend(
        _author_evidence_problems(
            source_authors=source_authors,
            repair_authors=repair_authors,
            require_author_evidence=require_author_evidence,
        )
    )
    if reviewer and reviewer.lower() in forbidden:
        problems.append(f"reviewer {reviewer!r} is not independent of the source, repair, batch or publication authors (self-approval refused)")
    if not problems and require_author_evidence and not _has_author_evidence(source_authors):
        approved = False
    if problems:
        approved = False
    return {
        "ok": not problems,
        "approved": approved,
        "reviewer": reviewer or None,
        "decision": normalised_decision,
        "problems": _dedupe(problems),
    }


def evaluate_independent_review(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`evaluate_reviewer_decision`."""
    return evaluate_reviewer_decision(**kwargs)


def _proof_revision_problems(
    proof: Mapping[str, Any],
    *,
    batch: Mapping[str, Any],
    batch_head: object,
    repair_commit: object,
) -> list[str]:
    problems: list[str] = []
    if not isinstance(batch_head, str) or not SHA_RE.fullmatch(batch_head):
        problems.append("repaired batch head is missing or malformed")
    if not isinstance(repair_commit, str) or not SHA_RE.fullmatch(repair_commit):
        problems.append("repair commit is missing or malformed")
    if proof.get("batch_id") != batch.get("batch_id"):
        problems.append("repair proof binds a different batch id")
    if proof.get("base_sha") != batch.get("base_sha"):
        problems.append("repair proof does not bind the recorded batch base_sha")
    if proof.get("repaired_head") != batch_head:
        problems.append(f"repair proof repaired_head {proof.get('repaired_head')!r} does not match the repaired batch head {batch_head!r}")
    if proof.get("repair_commit") != repair_commit:
        problems.append(f"repair proof repair_commit {proof.get('repair_commit')!r} does not match the recorded repair commit {repair_commit!r}")
    return problems


def _proof_binding_problems(
    proof: Mapping[str, Any],
    *,
    batch_head: object,
    repair_commit: object,
    expected_batch_head: object,
    expected_repair_commit: object,
    expected_composition_fingerprint: object,
    expected_candidate_sha: object,
) -> list[str]:
    problems: list[str] = []
    candidate = proof.get("candidate_sha")
    if not isinstance(candidate, str) or not SHA_RE.fullmatch(candidate):
        problems.append("repair proof does not bind a valid pre-repair candidate_sha")
    elif candidate == batch_head:
        problems.append("repair proof candidate_sha equals the repaired head; no repair diff exists")
    composition = proof.get("composition_fingerprint")
    if not isinstance(composition, str) or not FP_RE.fullmatch(composition):
        problems.append("repair proof does not bind a valid composition_fingerprint")
    if expected_composition_fingerprint is not None and composition != expected_composition_fingerprint:
        problems.append("repair proof composition_fingerprint does not match the expected composition")
    if expected_candidate_sha is not None and candidate != expected_candidate_sha:
        problems.append("repair proof candidate_sha does not match the expected pre-repair candidate")
    if expected_batch_head is not None and batch_head != expected_batch_head:
        problems.append("repaired batch head does not match the expected repaired head")
    if expected_repair_commit is not None and repair_commit != expected_repair_commit:
        problems.append("repair commit does not match the expected repair commit")
    return problems


def _proof_metadata_problems(proof: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    patch_sha = proof.get("patch_sha256")
    if not isinstance(patch_sha, str) or not FP_RE.fullmatch(patch_sha):
        problems.append("repair proof does not carry a valid patch_sha256")
    files = proof.get("files")
    if not isinstance(files, list) or not files or any(not isinstance(name, str) or not name for name in files):
        problems.append("repair proof carries no published file list")
    published_by = proof.get("published_by")
    if not isinstance(published_by, str) or not published_by.strip():
        problems.append("repair proof carries no trusted publisher identity")
    applied_at = proof.get("applied_at")
    if not isinstance(applied_at, str) or not applied_at.strip():
        problems.append("repair proof carries no applied_at timestamp")
    return problems


def repair_proof_problems(
    batch: Mapping[str, Any],
    *,
    expected_batch_head: object = None,
    expected_repair_commit: object = None,
    expected_composition_fingerprint: object = None,
    expected_candidate_sha: object = None,
) -> list[str]:
    """Return why the durable repair proof is missing or does not bind this repair."""
    proof_raw = batch.get("repair_proof")
    if not isinstance(proof_raw, Mapping):
        return ["missing repair proof: no trusted patch publication is recorded for this repair"]
    proof = proof_raw
    batch_head = batch.get("batch_head")
    repair_commit = batch.get("repair_commit")
    problems: list[str] = []
    problems.extend(_proof_revision_problems(proof, batch=batch, batch_head=batch_head, repair_commit=repair_commit))
    problems.extend(
        _proof_binding_problems(
            proof,
            batch_head=batch_head,
            repair_commit=repair_commit,
            expected_batch_head=expected_batch_head,
            expected_repair_commit=expected_repair_commit,
            expected_composition_fingerprint=expected_composition_fingerprint,
            expected_candidate_sha=expected_candidate_sha,
        )
    )
    problems.extend(_proof_metadata_problems(proof))
    return _dedupe(problems)


def _validation_head_problems(
    validation: Mapping[str, Any],
    *,
    batch_head: object,
    repair_commit: object,
    expected_batch_head: object,
    expected_repair_commit: object,
) -> list[str]:
    problems: list[str] = []
    head_sha = validation.get("head_sha")
    if not isinstance(head_sha, str) or head_sha != batch_head:
        problems.append(f"validation run binds head {head_sha!r}, not the exact repaired head {batch_head!r}")
    if validation.get("batch_head") != batch_head:
        problems.append("validation run batch_head does not bind the exact repaired head")
    if expected_batch_head is not None and batch_head != expected_batch_head:
        problems.append("repaired batch head does not match the expected head")
    if validation.get("repair_commit") != repair_commit:
        problems.append(f"validation run binds repair commit {validation.get('repair_commit')!r}, not {repair_commit!r}")
    if expected_repair_commit is not None and repair_commit != expected_repair_commit:
        problems.append("repair commit does not match the expected repair commit")
    return problems


def _validation_composition_problems(
    validation: Mapping[str, Any],
    proof: Mapping[str, Any],
    *,
    head_sha: object,
    expected_composition_fingerprint: object,
) -> list[str]:
    problems: list[str] = []
    composition = validation.get("composition_fingerprint")
    if not isinstance(composition, str) or not FP_RE.fullmatch(composition):
        problems.append("validation run does not carry a valid composition_fingerprint")
    if proof.get("composition_fingerprint") is not None and composition != proof.get("composition_fingerprint"):
        problems.append("validation run composition_fingerprint does not match the repair proof")
    if expected_composition_fingerprint is not None and composition != expected_composition_fingerprint:
        problems.append("validation run composition_fingerprint does not match the expected composition")
    proof_candidate = proof.get("candidate_sha")
    if isinstance(proof_candidate, str) and head_sha == proof_candidate:
        problems.append("validation run is bound to the pre-repair candidate head, not the repaired head")
    return problems


def _validation_run_problems(validation: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    try:
        outcome = batch_state.normalise_validation_outcome(validation.get("outcome"))
    except batch_state.ManifestInvalidError as exc:
        outcome = ""
        problems.append(str(exc))
    if outcome and outcome != "success":
        problems.append(f"validation run outcome is {outcome!r}, not successful")
    failed_jobs = validation.get("failed_jobs")
    if not isinstance(failed_jobs, list) or any(not isinstance(job, str) or not job for job in failed_jobs):
        problems.append("validation run failed_jobs is malformed")
    elif failed_jobs:
        problems.append(f"validation run is not fully green: failed job(s) {', '.join(failed_jobs)}")
    if not str(validation.get("run_id") or "").strip():
        problems.append("validation run carries no run id")
    if not isinstance(validation.get("run_url"), str) or not str(validation.get("run_url")).strip():
        problems.append("validation run carries no run url")
    if not isinstance(validation.get("completed_at"), str) or not str(validation.get("completed_at")).strip():
        problems.append("validation run carries no completed_at timestamp")
    return problems


def repair_validation_problems(
    batch: Mapping[str, Any],
    *,
    expected_batch_head: object = None,
    expected_repair_commit: object = None,
    expected_composition_fingerprint: object = None,
) -> list[str]:
    """Return why the full validation run is missing, stale or not fully green."""
    validation_raw = batch.get("repair_validation")
    if not isinstance(validation_raw, Mapping):
        return ["missing full validation run bound to the repaired head"]
    validation = validation_raw
    batch_head = batch.get("batch_head")
    repair_commit = batch.get("repair_commit")
    proof_raw = batch.get("repair_proof")
    proof: Mapping[str, Any] = proof_raw if isinstance(proof_raw, Mapping) else {}
    problems: list[str] = []
    problems.extend(
        _validation_head_problems(
            validation,
            batch_head=batch_head,
            repair_commit=repair_commit,
            expected_batch_head=expected_batch_head,
            expected_repair_commit=expected_repair_commit,
        )
    )
    problems.extend(
        _validation_composition_problems(
            validation,
            proof,
            head_sha=validation.get("head_sha"),
            expected_composition_fingerprint=expected_composition_fingerprint,
        )
    )
    problems.extend(_validation_run_problems(validation))
    return _dedupe(problems)


def repair_evidence_problems(
    batch: Mapping[str, Any],
    *,
    expected_batch_head: object = None,
    expected_repair_commit: object = None,
    expected_composition_fingerprint: object = None,
    expected_candidate_sha: object = None,
    source_authors: Sequence[object] | None = None,
    repair_authors: Sequence[object] | None = None,
    batch_author: object = "",
    combined_diff_sha256: object = None,
) -> list[str]:
    """Complete landing gate: every repaired batch needs proof, review and green validation."""
    repair_commit = batch.get("repair_commit")
    evidence_present = any(batch.get(key) is not None for key in ("repair_proof", "reviewer_decision", "repair_validation"))
    if repair_commit is None:
        if evidence_present:
            return ["repair evidence is present on a batch with no recorded repair commit"]
        return []
    problems: list[str] = []
    problems.extend(
        repair_proof_problems(
            batch,
            expected_batch_head=expected_batch_head,
            expected_repair_commit=expected_repair_commit,
            expected_composition_fingerprint=expected_composition_fingerprint,
            expected_candidate_sha=expected_candidate_sha,
        )
    )
    proof = batch.get("repair_proof") if isinstance(batch.get("repair_proof"), Mapping) else None
    require_author_evidence = source_authors is not None or repair_authors is not None
    review = evaluate_reviewer_decision(
        reviewer_decision=batch.get("reviewer_decision") if isinstance(batch.get("reviewer_decision"), Mapping) else None,
        batch=batch,
        repair_proof=proof,
        source_authors=source_authors or (),
        repair_authors=repair_authors or (),
        batch_author=batch_author,
        expected_batch_head=expected_batch_head,
        expected_repair_commit=expected_repair_commit,
        expected_composition_fingerprint=expected_composition_fingerprint,
        expected_candidate_sha=expected_candidate_sha,
        combined_diff_sha256=combined_diff_sha256,
        require_author_evidence=require_author_evidence,
    )
    problems.extend(review["problems"])
    problems.extend(
        repair_validation_problems(
            batch,
            expected_batch_head=expected_batch_head,
            expected_repair_commit=expected_repair_commit,
            expected_composition_fingerprint=expected_composition_fingerprint,
        )
    )
    return _dedupe(problems)


def verify_repair_evidence(batch: Mapping[str, Any], **kwargs: Any) -> list[str]:
    """Alias for :func:`repair_evidence_problems`."""
    return repair_evidence_problems(batch, **kwargs)


def repair_landing_problems(batch: Mapping[str, Any], **kwargs: Any) -> list[str]:
    """Alias for :func:`repair_evidence_problems`."""
    return repair_evidence_problems(batch, **kwargs)


def check_repair_evidence(batch: Mapping[str, Any], **kwargs: Any) -> list[str]:
    """Alias for :func:`repair_evidence_problems`."""
    return repair_evidence_problems(batch, **kwargs)


verify_repair_proof = repair_proof_problems
validate_reviewer_decision = evaluate_reviewer_decision


def combined_diff_digest(repo_root: str | Path, *, base_sha: str, head_sha: str) -> str:
    """SHA-256 of the combined diff between the validated base and a head."""
    base = _sha(base_sha, "base_sha")
    head = _sha(head_sha, "head_sha")
    try:
        proc = subprocess.run(
            ["git", "diff", "--binary", base, head],
            cwd=str(repo_root),
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RepairReviewError(f"could not compute the combined diff: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:400]
        raise RepairReviewError(f"git diff {base} {head} failed: {detail}")
    return hashlib.sha256(proc.stdout).hexdigest()


# ---------------------------------------------------------------------------
# GitHub identity helpers
# ---------------------------------------------------------------------------


def validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or not REPO_SLUG_RE.match(repo):
        raise RepairReviewError(f"invalid repo {repo!r}: expected 'owner/name'")
    return repo


def pull_author(repo: str, number: int) -> str:
    repo = validate_repo(repo)
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise RepairReviewError("PR number must be a positive integer")
    data = _parse_json_object(_gh("api", f"repos/{repo}/pulls/{number}"), f"pull #{number}")
    user = data.get("user")
    login = user.get("login") if isinstance(user, Mapping) else None
    if not isinstance(login, str) or not login:
        raise RepairReviewError(f"could not determine author of PR #{number}")
    return login


def source_pr_authors(repo: str, source_numbers: Sequence[int]) -> list[str]:
    authors = [pull_author(repo, int(number)) for number in source_numbers]
    return _dedupe(authors)


def _commit_actor_logins(data: Mapping[str, Any]) -> list[str]:
    identities: list[str] = []
    for key in ("author", "committer"):
        actor = data.get(key)
        if isinstance(actor, Mapping):
            login = actor.get("login")
            if isinstance(login, str) and login:
                identities.append(login)
    return identities


def _commit_person_identities(commit: object) -> list[str]:
    if not isinstance(commit, Mapping):
        return []
    identities: list[str] = []
    for role in ("author", "committer"):
        person = commit.get(role)
        if isinstance(person, Mapping):
            for field in ("name", "email"):
                value = person.get(field)
                if isinstance(value, str) and value:
                    identities.append(value)
    return identities


def repair_commit_authors(repo: str, commit_sha: object) -> list[str]:
    """Collect author/committer identities for a repair commit."""
    sha = _sha(commit_sha, "repair_commit")
    repo = validate_repo(repo)
    data = _parse_json_object(_gh("api", f"repos/{repo}/commits/{sha}"), f"commit {sha}")
    identities = _commit_actor_logins(data)
    identities.extend(_commit_person_identities(data.get("commit")))
    if not identities:
        raise RepairReviewError(f"could not determine any author identity for repair commit {sha}; independence cannot be verified")
    return _dedupe(identities)


def batch_artifact_pr_number(manifest: Mapping[str, Any], batch_id: str) -> int | None:
    artefacts = manifest.get("artefacts", {})
    if not isinstance(artefacts, Mapping):
        return None
    active = [artefact for artefact in artefacts.values() if isinstance(artefact, Mapping) and artefact.get("batch_id") == batch_id and artefact.get("status") == batch_state.ARTEFACT_ACTIVE]
    if len(active) != 1:
        return None
    number = active[0].get("number")
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        return number
    return None


# ---------------------------------------------------------------------------
# Durable recording orchestration
# ---------------------------------------------------------------------------


_REPAIR_REVIEW_OPTION_DEFAULTS: dict[str, Any] = {
    "remote": "origin",
    "state_branch": batch_state.STATE_BRANCH_NAME,
    "path_in_branch": batch_state.STATE_BRANCH_FILE,
    "reviewed_combined_diff_sha256": "",
    "decided_at": "",
    "source_authors": None,
    "repair_authors": None,
    "batch_author": None,
}


def _record_repair_review_options(options: Mapping[str, Any]) -> dict[str, Any]:
    unexpected = sorted(set(options) - set(_REPAIR_REVIEW_OPTION_DEFAULTS))
    if unexpected:
        raise RepairReviewError("unexpected record_repair_review option(s): " + ", ".join(unexpected))
    return {**_REPAIR_REVIEW_OPTION_DEFAULTS, **options}


def record_repair_review(
    *,
    repo: str,
    batch_id: str,
    reviewer: str,
    decision: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    **options: Any,
) -> dict[str, Any]:
    """Verify and record one independent reviewer decision on the repaired batch."""
    settings = _record_repair_review_options(options)
    remote = cast(str, settings["remote"])
    state_branch = cast(str, settings["state_branch"])
    path_in_branch = cast(str, settings["path_in_branch"])
    reviewed_combined_diff_sha256 = cast(str, settings["reviewed_combined_diff_sha256"])
    decided_at = cast(str, settings["decided_at"])
    source_authors = cast("Sequence[str] | None", settings["source_authors"])
    repair_authors = cast("Sequence[str] | None", settings["repair_authors"])
    batch_author = cast("str | None", settings["batch_author"])
    repo = validate_repo(repo)
    try:
        batch_id = batch_state._validate_batch_id(batch_id)
    except batch_state.BatchStateError as exc:
        raise RepairReviewError(str(exc)) from exc
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise RepairReviewError("reviewer identity is required")
    manifest, _state_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise RepairReviewError(f"unknown batch {batch_id!r}: refusing repair review")
    proof = batch.get("repair_proof")
    if not isinstance(proof, Mapping):
        raise RepairReviewError(f"missing repair proof for batch {batch_id!r}; refusing unreviewed repair decision")
    batch_head = _sha(batch.get("batch_head"), "batch_head")
    repair_commit = _sha(batch.get("repair_commit"), "repair_commit")
    composition = _fingerprint(proof.get("composition_fingerprint"), "composition_fingerprint")
    candidate = _sha(proof.get("candidate_sha"), "candidate_sha")
    base_sha = _sha(batch.get("base_sha"), "base_sha")
    source_numbers = [int(source["number"]) for source in batch["sources"]]
    actual_diff = combined_diff_digest(repo_root, base_sha=base_sha, head_sha=batch_head)
    reviewed_diff = reviewed_combined_diff_sha256 or actual_diff
    if reviewed_combined_diff_sha256 and reviewed_combined_diff_sha256 != actual_diff:
        raise RepairReviewError(f"stale review evidence: reviewed combined diff {reviewed_combined_diff_sha256} does not match the repaired head diff {actual_diff}")
    if source_authors is None:
        source_authors = source_pr_authors(repo, source_numbers)
    if repair_authors is None:
        repair_authors = repair_commit_authors(repo, repair_commit)
    if batch_author is None:
        batch_pr = batch_artifact_pr_number(manifest, batch_id)
        batch_author = pull_author(repo, batch_pr) if batch_pr is not None else ""
    reviewer_decision = {
        "batch_head": batch_head,
        "repair_commit": repair_commit,
        "composition_fingerprint": composition,
        "candidate_sha": candidate,
        "reviewer": reviewer,
        "decision": decision,
        "source_prs": sorted(source_numbers),
        "combined_diff_sha256": reviewed_diff,
        "decided_at": decided_at or _now_iso(),
    }
    evaluation = evaluate_reviewer_decision(
        reviewer_decision=reviewer_decision,
        batch=batch,
        repair_proof=proof,
        source_authors=source_authors,
        repair_authors=repair_authors,
        batch_author=batch_author,
        expected_batch_head=batch_head,
        expected_repair_commit=repair_commit,
        expected_composition_fingerprint=composition,
        expected_candidate_sha=candidate,
        combined_diff_sha256=actual_diff,
        require_author_evidence=True,
    )
    if not evaluation["ok"]:
        raise RepairReviewError("independent repair review refused: " + "; ".join(evaluation["problems"]))

    def operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            batch_state.record_reviewer_decision(
                state,
                batch_id,
                batch_head=batch_head,
                repair_commit=repair_commit,
                composition_fingerprint=composition,
                candidate_sha=candidate,
                reviewer=reviewer,
                decision=decision,
                source_prs=sorted(source_numbers),
                combined_diff_sha256=reviewed_diff,
                decided_at=reviewer_decision["decided_at"],
            ),
        )

    manifest, transition, new_ref = batch_state.apply_state_transition(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=f"batch_state: record independent repair review decision for {batch_id}",
    )
    stored = manifest["batches"][batch_id]["reviewer_decision"]
    return {
        "batch_id": batch_id,
        "reviewer": stored["reviewer"],
        "decision": stored["decision"],
        "batch_head": batch_head,
        "repair_commit": repair_commit,
        "composition_fingerprint": composition,
        "combined_diff_sha256": stored["combined_diff_sha256"],
        "changed": bool(transition.get("changed")),
        "reviewer_decision": stored,
        "state_ref": new_ref,
    }


_VALIDATION_RUN_OPTION_DEFAULTS: dict[str, Any] = {
    "failed_jobs": (),
    "completed_at": "",
    "remote": "origin",
    "state_branch": batch_state.STATE_BRANCH_NAME,
    "path_in_branch": batch_state.STATE_BRANCH_FILE,
}


def _record_validation_run_options(options: Mapping[str, Any]) -> dict[str, Any]:
    unexpected = sorted(set(options) - set(_VALIDATION_RUN_OPTION_DEFAULTS))
    if unexpected:
        raise RepairReviewError("unexpected record_validation_run option(s): " + ", ".join(unexpected))
    return {**_VALIDATION_RUN_OPTION_DEFAULTS, **options}


def record_validation_run(
    *,
    batch_id: str,
    head_sha: str,
    repair_commit: str,
    composition_fingerprint: str,
    run_id: str,
    run_url: str,
    outcome: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    **options: Any,
) -> dict[str, Any]:
    """Record the full validation run bound to the exact repaired head."""
    settings = _record_validation_run_options(options)
    failed_jobs = cast("Sequence[str]", settings["failed_jobs"])
    completed_at = cast(str, settings["completed_at"])
    remote = cast(str, settings["remote"])
    state_branch = cast(str, settings["state_branch"])
    path_in_branch = cast(str, settings["path_in_branch"])
    try:
        batch_id = batch_state._validate_batch_id(batch_id)
    except batch_state.BatchStateError as exc:
        raise RepairReviewError(str(exc)) from exc
    head = _sha(head_sha, "head_sha")
    repair = _sha(repair_commit, "repair_commit")
    composition = _fingerprint(composition_fingerprint, "composition_fingerprint")

    def operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            batch_state.record_repair_validation(
                state,
                batch_id,
                head_sha=head,
                repair_commit=repair,
                composition_fingerprint=composition,
                run_id=run_id,
                run_url=run_url,
                outcome=outcome,
                failed_jobs=list(failed_jobs),
                completed_at=completed_at or _now_iso(),
            ),
        )

    manifest, transition, new_ref = batch_state.apply_state_transition(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=f"batch_state: record repair validation run {run_id} for {batch_id} at {head}",
    )
    stored = manifest["batches"][batch_id]["repair_validation"]
    return {
        "batch_id": batch_id,
        "head_sha": stored["head_sha"],
        "repair_commit": stored["repair_commit"],
        "composition_fingerprint": stored["composition_fingerprint"],
        "run_id": stored["run_id"],
        "outcome": stored["outcome"],
        "failed_jobs": stored["failed_jobs"],
        "changed": bool(transition.get("changed")),
        "repair_validation": stored,
        "state_ref": new_ref,
    }


def record_repair_validation(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_validation_run` (module-level name)."""
    return record_validation_run(**kwargs)


def record_reviewer_decision(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_repair_review`."""
    return record_repair_review(**kwargs)


def record_review_decision(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`record_repair_review`."""
    return record_repair_review(**kwargs)


def landing_gate(
    *,
    batch_id: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = batch_state.STATE_BRANCH_NAME,
    path_in_branch: str = batch_state.STATE_BRANCH_FILE,
    repo: str = "",
) -> dict[str, Any]:
    """Return the landing repair-evidence verdict for one batch (fail closed)."""
    try:
        batch_id = batch_state._validate_batch_id(batch_id)
    except batch_state.BatchStateError as exc:
        raise RepairReviewError(str(exc)) from exc
    manifest, state_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise RepairReviewError(f"unknown batch {batch_id!r}: cannot prove repair evidence")
    repair_required = batch.get("repair_commit") is not None
    if not repair_required:
        return {
            "batch_id": batch_id,
            "repair_required": False,
            "repair_evidence": "not_required",
            "problems": [],
            "batch_head": batch.get("batch_head"),
            "state_ref": state_ref,
        }
    source_authors: list[str] | None = None
    repair_authors: list[str] | None = None
    batch_author = ""
    combined_diff: str | None = None
    if repo:
        source_authors = source_pr_authors(repo, [int(source["number"]) for source in batch["sources"]])
        repair_authors = repair_commit_authors(repo, batch.get("repair_commit"))
        batch_pr = batch_artifact_pr_number(manifest, batch_id)
        if batch_pr is not None:
            batch_author = pull_author(repo, batch_pr)
        proof = batch.get("repair_proof")
        if isinstance(proof, Mapping) and isinstance(batch.get("batch_head"), str):
            try:
                combined_diff = combined_diff_digest(repo_root, base_sha=str(batch["base_sha"]), head_sha=str(batch["batch_head"]))
            except RepairReviewError:
                combined_diff = None
    problems = repair_evidence_problems(
        batch,
        source_authors=source_authors,
        repair_authors=repair_authors,
        batch_author=batch_author,
        combined_diff_sha256=combined_diff if repo else None,
    )
    return {
        "batch_id": batch_id,
        "repair_required": True,
        "repair_evidence": "complete" if not problems else "missing",
        "problems": problems,
        "batch_head": batch.get("batch_head"),
        "state_ref": state_ref,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", required=True, help="local durable state file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default=batch_state.STATE_BRANCH_NAME)
    parser.add_argument("--path-in-branch", default=batch_state.STATE_BRANCH_FILE)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--github-output", default="")


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _cmd_record_review(args: argparse.Namespace) -> int:
    result = record_repair_review(
        repo=args.repo,
        batch_id=args.batch_id,
        reviewer=args.reviewer,
        decision=args.decision,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
        reviewed_combined_diff_sha256=args.reviewed_combined_diff_sha256,
        decided_at=args.decided_at,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_id", str(result["batch_id"])),
            ("batch_head", str(result["batch_head"])),
            ("repair_commit", str(result["repair_commit"])),
            ("composition_fingerprint", str(result["composition_fingerprint"])),
            ("reviewer", str(result["reviewer"])),
            ("reviewer_decision", str(result["decision"])),
            ("combined_diff_sha256", str(result["combined_diff_sha256"])),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(
        json.dumps(
            {
                "batch_id": result["batch_id"],
                "reviewer": result["reviewer"],
                "decision": result["decision"],
                "batch_head": result["batch_head"],
                "combined_diff_sha256": result["combined_diff_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_record_validation(args: argparse.Namespace) -> int:
    failed_jobs = [part.strip() for part in args.failed_jobs.split(",") if part.strip()]
    result = record_validation_run(
        batch_id=args.batch_id,
        head_sha=args.head_sha,
        repair_commit=args.repair_commit,
        composition_fingerprint=args.composition_fingerprint,
        run_id=args.run_id,
        run_url=args.run_url,
        outcome=args.outcome,
        failed_jobs=failed_jobs,
        completed_at=args.completed_at,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_id", str(result["batch_id"])),
            ("head_sha", str(result["head_sha"])),
            ("repair_commit", str(result["repair_commit"])),
            ("outcome", str(result["outcome"])),
            ("validation_run_id", str(result["run_id"])),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(
        json.dumps(
            {
                "batch_id": result["batch_id"],
                "head_sha": result["head_sha"],
                "outcome": result["outcome"],
                "run_id": result["run_id"],
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    verdict = landing_gate(
        batch_id=args.batch_id,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
        repo=args.repo,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_id", str(verdict["batch_id"])),
            ("repair_required", "true" if verdict["repair_required"] else "false"),
            ("repair_evidence", str(verdict["repair_evidence"])),
            ("batch_head", str(verdict["batch_head"] or "")),
            ("state_ref", str(verdict["state_ref"])),
        ],
    )
    print(json.dumps(verdict, sort_keys=True))
    if verdict["problems"]:
        for problem in verdict["problems"]:
            print(f"::error::batch_repair_review: repair evidence blocks landing: {problem}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Independent batch repair review and landing gate (FAR-3475)")
    sub = parser.add_subparsers(dest="command", required=True)

    review_parser = sub.add_parser("record-review", help="Verify and record an independent reviewer decision")
    _add_state_args(review_parser)
    review_parser.add_argument("--repo", required=True)
    review_parser.add_argument("--reviewer", required=True)
    review_parser.add_argument("--decision", required=True)
    review_parser.add_argument("--reviewed-combined-diff-sha256", default="")
    review_parser.add_argument("--decided-at", default="")
    review_parser.set_defaults(func=_cmd_record_review)

    validation_parser = sub.add_parser("record-validation", help="Record the full validation run bound to the repaired head")
    _add_state_args(validation_parser)
    validation_parser.add_argument("--head-sha", required=True)
    validation_parser.add_argument("--repair-commit", required=True)
    validation_parser.add_argument("--composition-fingerprint", required=True)
    validation_parser.add_argument("--run-id", required=True)
    validation_parser.add_argument("--run-url", required=True)
    validation_parser.add_argument("--outcome", required=True)
    validation_parser.add_argument("--failed-jobs", default="")
    validation_parser.add_argument("--completed-at", default="")
    validation_parser.set_defaults(func=_cmd_record_validation)

    gate_parser = sub.add_parser("gate", help="Verify the repair evidence required before landing")
    _add_state_args(gate_parser)
    gate_parser.add_argument("--repo", default="")
    gate_parser.set_defaults(func=_cmd_gate)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_repair_review: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
