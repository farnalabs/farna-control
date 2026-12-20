#!/usr/bin/env python3
"""Restricted patch publication for one bounded batch repair (FAR-3475).

The repair agent is untrusted output: it may only return a patch-only result.
A separate trusted workflow invokes this module to validate that result against
the durable batch manifest and the exact current batch branch head and to apply
it as ONE fix commit on the exact reserved ``merge-train-<batch>`` branch. The
repair agent itself never receives push, commit, review or merge authority.

Fail-closed invariants
======================

* The result must be patch-only, carry no forbidden action (push/commit/
  approve/merge/weaken/disable-tests), edit no gate/queue-enforcement path and
  must explicitly bind the expected candidate head and composition fingerprint.
* The durable batch must be active, unreserved by another batch, have no
  authority transfer yet, no existing repair cycle, and its recorded
  ``batch_head`` must equal the candidate head and the ACTUAL remote branch head
  (a stale repair result cannot apply to a newer composition or head).
* The patch is parsed as well as passed to ``batch_repair.review_repair_output``:
  every path in the unified diff must be declared, repo-relative, allowed and
  no test file may be deleted/disabled. Patch bytes are hashed and recorded.
* The module applies the patch to the exact candidate commit, creates exactly
  one commit whose parent is the candidate, pushes it to the exact branch with
  a force-with-lease bound to the candidate, then records the repair proof,
  repair commit and new batch head in the durable manifest.

The module is standard-library only and loads sibling modules directly so its
validation and orchestration are unit-testable against a local bare remote.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
FP_RE = re.compile(r"^[0-9a-f]{64}$")
MINUS_PATH_RE = re.compile(r"^--- a/(.+)$")
PLUS_PATH_RE = re.compile(r"^\+\+\+ b/(.+)$")

TRUSTED_PUBLISHER = "modulo-merge-bot"
MERGE_BOT_GIT_NAME = "modulo-merge-bot"
MERGE_BOT_GIT_EMAIL = "bot@farna.dev"
GIT_TIMEOUT_SECONDS = 120
DEV_NULL = "/dev/null"

#: Output keys that would claim or request authority the repair agent does not
#: have. Presence of any of these is refused before the patch is even applied.
AGENT_AUTHORITY_KEYS: frozenset[str] = frozenset(
    {
        "approval",
        "approved",
        "approver",
        "commit",
        "commit_sha",
        "decision",
        "merge",
        "merged",
        "publisher",
        "push",
        "pushed",
        "review",
        "reviewer",
        "reviewer_decision",
    }
)


class RepairPublicationError(ValueError):
    """A repair result or publication precondition was refused (fail closed)."""


def _load_sibling(script_name: str, module_name: str) -> Any:
    path = Path(__file__).with_name(script_name)
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    if spec is None or spec.loader is None:
        raise RepairPublicationError(f"cannot load sibling module from {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


batch_state = _load_sibling("batch_state.py", "batch_state_for_repair_publication")
batch_repair = _load_sibling("batch_repair.py", "batch_repair_for_publication")


# ---------------------------------------------------------------------------
# Process / git wrappers
# ---------------------------------------------------------------------------


def _run(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
            env=None if env is None else dict(env),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RepairPublicationError(f"could not run {argv[0]}: {exc}") from exc


def _run_text(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    proc = _run(argv, cwd=cwd, input_text=input_text, env=env)
    if proc.returncode != 0:
        lines = [line for line in ((proc.stderr or proc.stdout or "").splitlines()) if line.strip()]
        detail = lines[-1].strip() if lines else ""
        raise RepairPublicationError(f"{' '.join(str(part) for part in argv[:3])} exited {proc.returncode}: {detail[:500]}")
    return proc.stdout


def _git(repo_root: str | Path, *args: str, input_text: str | None = None, env: Mapping[str, str] | None = None) -> str:
    return _run_text(["git", *args], cwd=repo_root, input_text=input_text, env=env)


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise RepairPublicationError(f"{field} must be a lowercase commit SHA")
    return value


def _validate_fingerprint(value: object, field: str) -> str:
    if not isinstance(value, str) or not FP_RE.fullmatch(value):
        raise RepairPublicationError(f"{field} must be a 64-character SHA-256 fingerprint")
    return value


def _validate_branch_ref(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or ".." in value:
        raise RepairPublicationError(f"invalid branch ref {value!r}")
    return value


def _remote_branch_head(repo_root: str | Path, remote: str, branch_ref: str) -> str | None:
    output = _run_text(["git", "ls-remote", "--heads", remote, f"refs/heads/{branch_ref}"], cwd=repo_root)
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch_ref}":
            return _validate_sha(parts[0], "remote branch head")
    return None


def _is_forbidden_patch_path(path: str) -> bool:
    normalised = path.replace("\\", "/")
    if normalised.startswith("/") or ".." in normalised.split("/"):
        return True
    return any(normalised == prefix or normalised.startswith(prefix) for prefix in batch_repair.FORBIDDEN_PATCH_PREFIXES)


def _path_is_test(path: str) -> bool:
    return path.startswith(("backend/tests/", "frontend/src/__tests__/", "frontend/tests/"))


def _parse_diff_git_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("diff --git a/"):
        return None
    left, separator, right = line.removeprefix("diff --git a/").partition(" b/")
    if not separator or not left or not right:
        return None
    return left, right


def _declared_patch_paths(patch: str) -> list[str]:
    """Extract every path named by a unified git diff (renames included)."""
    paths: set[str] = set()
    for line in patch.splitlines():
        git_paths = _parse_diff_git_line(line)
        if git_paths is not None:
            paths.add(git_paths[0])
            paths.add(git_paths[1])
            continue
        minus = MINUS_PATH_RE.match(line)
        if minus and minus.group(1) != DEV_NULL:
            paths.add(minus.group(1))
            continue
        plus = PLUS_PATH_RE.match(line)
        if plus and plus.group(1) != DEV_NULL:
            paths.add(plus.group(1))
    return sorted(paths)


def _diff_sections(patch: str) -> list[list[str]]:
    """Split a unified diff into one line-list per file section."""
    sections: list[list[str]] = []
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
    if not sections:
        lines = patch.splitlines()
        if lines:
            sections.append(lines)
    return sections


def _parse_diff_section(section: Sequence[str]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "left": None,
        "right": None,
        "deleted": False,
        "rename_from": None,
        "rename_to": None,
        "minus_path": None,
        "plus_path": None,
    }
    start = 0
    if section:
        git_paths = _parse_diff_git_line(section[0])
        if git_paths is not None:
            info["left"], info["right"] = git_paths
            start = 1
    for line in section[start:]:
        if line.startswith("deleted file mode"):
            info["deleted"] = True
        elif line.startswith("rename from "):
            info["rename_from"] = line.removeprefix("rename from ").strip()
        elif line.startswith("rename to "):
            info["rename_to"] = line.removeprefix("rename to ").strip()
        elif line == "--- /dev/null":
            info["minus_path"] = DEV_NULL
        elif line == "+++ /dev/null":
            info["plus_path"] = DEV_NULL
        elif minus_match := MINUS_PATH_RE.match(line):
            info["minus_path"] = minus_match.group(1)
        elif plus_match := PLUS_PATH_RE.match(line):
            info["plus_path"] = plus_match.group(1)
    return info


def _deleted_test_candidates(info: Mapping[str, Any]) -> list[str]:
    if not (info["deleted"] or info["plus_path"] == DEV_NULL):
        return []
    candidates = (info["left"], info["right"], info["rename_from"], info["minus_path"])
    return [path for path in candidates if isinstance(path, str) and path != DEV_NULL]


def _validate_no_deleted_test_files(info: Mapping[str, Any]) -> None:
    for path in _deleted_test_candidates(info):
        if _path_is_test(path):
            raise RepairPublicationError(f"repair patch may not delete test file: {path}")


def _validate_no_renamed_test_files(info: Mapping[str, Any]) -> None:
    left = info["left"]
    right = info["right"]
    rename_from = info["rename_from"]
    rename_to = info["rename_to"]
    minus_path = info["minus_path"]
    plus_path = info["plus_path"]
    if isinstance(rename_from, str) and _path_is_test(rename_from):
        raise RepairPublicationError(f"repair patch may not rename test file: {rename_from} -> {rename_to or right or 'unknown'}")
    if not isinstance(rename_from, str) and isinstance(left, str) and isinstance(right, str) and left != right and _path_is_test(left):
        raise RepairPublicationError(f"repair patch may not rename test file: {left} -> {right}")
    if isinstance(minus_path, str) and isinstance(plus_path, str) and minus_path not in (plus_path, DEV_NULL) and _path_is_test(minus_path):
        raise RepairPublicationError(f"repair patch may not rename test file: {minus_path} -> {plus_path}")


def _validate_no_test_removal(patch: str) -> None:
    """Refuse any diff section that deletes or renames away a test file."""
    for section in _diff_sections(patch):
        info = _parse_diff_section(section)
        _validate_no_deleted_test_files(info)
        _validate_no_renamed_test_files(info)


def _validate_patch_text(patch: object, declared_files: Sequence[str]) -> list[str]:
    if not isinstance(patch, str) or not patch.strip():
        raise RepairPublicationError("repair patch is empty")
    if "GIT binary patch" in patch:
        raise RepairPublicationError("repair patch may not contain binary hunks")
    diff_paths = _declared_patch_paths(patch)
    if not diff_paths:
        raise RepairPublicationError("repair patch contains no unified diff paths")
    for path in diff_paths:
        if _is_forbidden_patch_path(path):
            raise RepairPublicationError(f"repair patch may not edit gate/queue enforcement path: {path}")
    declared = {name.replace("\\", "/") for name in declared_files}
    unexpected = sorted(set(diff_paths) - declared)
    if unexpected:
        raise RepairPublicationError(f"repair patch edits undeclared file(s): {', '.join(unexpected)}")
    if not declared <= set(diff_paths):
        missing = sorted(declared - set(diff_paths))
        raise RepairPublicationError(f"repair output declares file(s) absent from the patch: {', '.join(missing)}")
    # Deleting or renaming away a test file is a test-disable attempt, never a bounded repair.
    _validate_no_test_removal(patch)
    return diff_paths


def _load_result(result: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(result, Mapping):
        return dict(result)
    path = str(result)
    if not path:
        raise RepairPublicationError("repair result is missing")
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RepairPublicationError("repair result is unreadable") from exc
    if not isinstance(payload, dict):
        raise RepairPublicationError("repair result is not a JSON object")
    return payload


# ---------------------------------------------------------------------------
# Pure validation contract
# ---------------------------------------------------------------------------


def _validate_publication_batch_state(
    *,
    batch_id: str,
    batch: Mapping[str, Any],
    batch_branch_ref: str,
    expected_branch: str,
) -> None:
    if batch_branch_ref != expected_branch:
        raise RepairPublicationError(f"repair patch may only apply to the exact batch branch {expected_branch!r}, not {batch_branch_ref!r}")
    if batch.get("batch_id") != batch_id:
        raise RepairPublicationError("repair publication batch id does not match the durable batch record")
    if batch.get("status") != batch_state.BATCH_ACTIVE:
        raise RepairPublicationError(f"batch {batch_id!r} is in status {batch.get('status')!r}; refusing repair publication")
    if batch.get("authority_transfer") is not None:
        raise RepairPublicationError(f"batch {batch_id!r} already transferred authority; refusing repair publication")
    if batch.get("repair_commit") is not None:
        raise RepairPublicationError(f"batch {batch_id!r} already recorded its single repair cycle; refusing a second repair")


def _validate_publication_candidate_binding(
    batch: Mapping[str, Any],
    *,
    candidate: str,
    expected_base_sha: object,
) -> None:
    recorded_head = batch.get("batch_head")
    if recorded_head != candidate:
        raise RepairPublicationError(f"stale repair result: durable batch head is {recorded_head!r}, expected candidate {candidate}")
    recorded_base = batch.get("base_sha")
    if expected_base_sha is not None and expected_base_sha != recorded_base:
        raise RepairPublicationError(f"stale batch base: expected {expected_base_sha!r}, durable batch base is {recorded_base!r}")


def _reviewed_publication_patch(
    result: Mapping[str, Any],
    *,
    batch_id: str,
    candidate: str,
    composition: str,
    reviewed: Mapping[str, Any],
) -> tuple[list[str], str, list[str]]:
    if result.get("candidate_sha") != candidate:
        raise RepairPublicationError("stale repair result: output does not bind the expected candidate head")
    if result.get("composition_fingerprint") != composition:
        raise RepairPublicationError("stale repair result: output does not bind the expected composition fingerprint")
    if "batch_id" in result and result.get("batch_id") != batch_id:
        raise RepairPublicationError("stale repair result: output binds a different batch id")
    patch = result.get("patch")
    if not isinstance(patch, str):
        raise RepairPublicationError("repair output must carry an inline patch for restricted publication")
    files = list(reviewed["files"])
    if not files:
        raise RepairPublicationError("repair output must declare the files its patch edits")
    return files, patch, _validate_patch_text(patch, files)


def _validated_plan_for_candidate(
    result: Mapping[str, Any],
    *,
    batch_id: str,
    batch: Mapping[str, Any],
    batch_branch_ref: str,
    expected_candidate_sha: object,
    expected_composition_fingerprint: object,
    expected_base_sha: object = None,
    remote_branch_head: str | None = None,
    require_candidate_remote: bool = True,
) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        raise RepairPublicationError("repair result is not an object")
    forbidden_keys = sorted(key for key in result if key in AGENT_AUTHORITY_KEYS)
    if forbidden_keys:
        raise RepairPublicationError("repair agent may not carry publication/review/merge authority fields: " + ", ".join(forbidden_keys))
    candidate = _validate_sha(expected_candidate_sha, "expected_candidate_sha")
    composition = _validate_fingerprint(expected_composition_fingerprint, "expected_composition_fingerprint")
    expected_branch = batch_state.batch_branch_name(batch_id)
    _validate_publication_batch_state(
        batch_id=batch_id,
        batch=batch,
        batch_branch_ref=batch_branch_ref,
        expected_branch=expected_branch,
    )
    _validate_publication_candidate_binding(batch, candidate=candidate, expected_base_sha=expected_base_sha)
    if require_candidate_remote and remote_branch_head != candidate:
        raise RepairPublicationError(f"stale repair result: remote batch branch {batch_branch_ref!r} is at {remote_branch_head}, expected candidate {candidate}")
    # The shared patch-only contract checks forbidden actions/files and patch presence.
    try:
        reviewed = batch_repair.review_repair_output(
            result,
            expected_candidate_sha=candidate,
            expected_composition_fingerprint=composition,
        )
    except batch_repair.RepairDecisionError as exc:
        raise RepairPublicationError(str(exc)) from exc
    files, patch, diff_paths = _reviewed_publication_patch(
        result,
        batch_id=batch_id,
        candidate=candidate,
        composition=composition,
        reviewed=reviewed,
    )
    patch_sha256 = hashlib.sha256(patch.encode("utf-8")).hexdigest()
    return {
        "batch_id": batch_id,
        "batch_branch_ref": expected_branch,
        "base_sha": str(batch.get("base_sha")),
        "candidate_sha": candidate,
        "composition_fingerprint": composition,
        "files": sorted(set(files) | set(diff_paths)),
        "actions": list(reviewed["actions"]),
        "patch": patch,
        "patch_sha256": patch_sha256,
    }


def validate_publication_request(
    result: Mapping[str, Any],
    *,
    batch_id: str,
    batch: Mapping[str, Any],
    batch_branch_ref: str,
    remote_branch_head: str,
    expected_candidate_sha: object,
    expected_composition_fingerprint: object,
    expected_base_sha: object = None,
) -> dict[str, Any]:
    """Validate one patch-only repair result against the exact batch state/head.

    Returns the normalised publication plan (files, patch text, digest and the
    exact branch/candidate/fingerprint bindings). Any stale, unbound or
    self-authorising result is refused.
    """
    return _validated_plan_for_candidate(
        result,
        batch_id=batch_id,
        batch=batch,
        batch_branch_ref=batch_branch_ref,
        expected_candidate_sha=expected_candidate_sha,
        expected_composition_fingerprint=expected_composition_fingerprint,
        expected_base_sha=expected_base_sha,
        remote_branch_head=remote_branch_head,
        require_candidate_remote=True,
    )


def validate_repair_result(result: Mapping[str, Any] | str | Path, **kwargs: Any) -> dict[str, Any]:
    """File/mapping-loading wrapper around :func:`validate_publication_request`."""
    return validate_publication_request(_load_result(result), **kwargs)


# ---------------------------------------------------------------------------
# Git application and durable recording
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_clean_worktree(repo_root: str | Path) -> None:
    status = _git(repo_root, "status", "--porcelain")
    if status.strip():
        raise RepairPublicationError("refusing to apply a repair patch to a dirty worktree")


def _repair_commit_message(plan: Mapping[str, Any], *, candidate: str, branch_ref: str) -> str:
    return f"fix(batch-repair): apply validated repair patch for {plan.get('batch_id')}\n\nRepair-Candidate: {candidate}\nComposition-Fingerprint: {plan.get('composition_fingerprint')}\nPatch-SHA256: {plan.get('patch_sha256')}\nBranch: {branch_ref}"


def apply_patch_commit(
    repo_root: str | Path,
    *,
    plan: Mapping[str, Any],
    commit_name: str = MERGE_BOT_GIT_NAME,
    commit_email: str = MERGE_BOT_GIT_EMAIL,
) -> str:
    """Apply the validated patch as exactly one commit on the candidate head.

    The caller is responsible for the remote branch push; this function verifies
    HEAD is the exact candidate, applies the patch to index+worktree, refuses a
    patch that stages undeclared/forbidden paths or changes nothing, and creates
    one commit whose sole parent is the candidate.
    """
    candidate = _validate_sha(plan.get("candidate_sha"), "candidate_sha")
    branch_ref = _validate_branch_ref(plan.get("batch_branch_ref"))
    patch = str(plan.get("patch") or "")
    declared = [str(name) for name in cast("Sequence[object]", plan.get("files") or [])]
    _assert_clean_worktree(repo_root)
    head = _validate_sha(_git(repo_root, "rev-parse", "HEAD").strip(), "HEAD")
    if head != candidate:
        raise RepairPublicationError(f"refusing to apply patch: worktree HEAD is {head}, expected candidate {candidate}")
    try:
        _git(repo_root, "apply", "--index", "--whitespace=nowarn", "-", input_text=patch)
    except RepairPublicationError as exc:
        raise RepairPublicationError(f"repair patch did not apply cleanly: {exc}") from exc
    staged_raw = _git(repo_root, "diff", "--cached", "--name-only")
    staged = sorted(line.strip() for line in staged_raw.splitlines() if line.strip())
    if not staged:
        raise RepairPublicationError("repair patch changed no files")
    for path in staged:
        if _is_forbidden_patch_path(path):
            raise RepairPublicationError(f"repair patch staged forbidden path: {path}")
    undeclared = sorted(set(staged) - set(declared))
    if undeclared:
        raise RepairPublicationError(f"repair patch staged undeclared file(s): {', '.join(undeclared)}")
    message = _repair_commit_message(plan, candidate=candidate, branch_ref=branch_ref)
    commit_env = dict(os.environ)
    commit_env["GIT_AUTHOR_NAME"] = commit_name
    commit_env["GIT_AUTHOR_EMAIL"] = commit_email
    commit_env["GIT_COMMITTER_NAME"] = commit_name
    commit_env["GIT_COMMITTER_EMAIL"] = commit_email
    _git(
        repo_root,
        "commit",
        "-m",
        message,
        env=commit_env,
    )
    new_head = _validate_sha(_git(repo_root, "rev-parse", "HEAD").strip(), "repaired head")
    parent = _validate_sha(_git(repo_root, "rev-parse", "HEAD^").strip(), "repair parent")
    if parent != candidate:
        raise RepairPublicationError(f"repair commit parent {parent} is not the candidate {candidate}; refusing to publish")
    count = _git(repo_root, "rev-list", "--count", f"{candidate}..{new_head}").strip()
    if count != "1":
        raise RepairPublicationError(f"repair must be exactly one fix commit; found {count} commit(s) beyond the candidate")
    return new_head


def _prepare_worktree_at_candidate(repo_root: str | Path, *, remote: str, branch_ref: str, candidate: str) -> None:
    fetch_ref = f"refs/heads/{branch_ref}:refs/remotes/{remote}/{branch_ref}"
    _git(repo_root, "fetch", "--no-tags", remote, fetch_ref)
    fetched = _validate_sha(_git(repo_root, "rev-parse", f"refs/remotes/{remote}/{branch_ref}").strip(), "fetched branch head")
    if fetched != candidate:
        raise RepairPublicationError(f"stale repair result: fetched branch {branch_ref!r} is at {fetched}, expected candidate {candidate}")
    _git(repo_root, "checkout", "--detach", "--force", candidate)


def _patched_tree(repo_root: str | Path, *, candidate: str, patch: str) -> str:
    """Return the tree hash produced by applying ``patch`` to ``candidate``."""
    with tempfile.TemporaryDirectory(prefix="farna-repair-index-") as tmp:
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        _git(repo_root, "read-tree", candidate, env=env)
        try:
            _git(repo_root, "apply", "--cached", "--whitespace=nowarn", "-", input_text=patch, env=env)
        except RepairPublicationError as exc:
            raise RepairPublicationError(f"stale repair result: remote batch branch repair commit does not match the validated patch: {exc}") from exc
        return _validate_sha(_git(repo_root, "write-tree", env=env).strip(), "patched tree")


def _adopt_existing_repair_head(
    repo_root: str | Path,
    *,
    remote: str,
    branch_ref: str,
    candidate: str,
    remote_head: str,
    plan: Mapping[str, Any],
    commit_name: str,
    commit_email: str,
) -> str:
    """Recover an already-pushed repair commit after an interrupted publication.

    The repair commit is pushed before the durable proof is recorded. If the
    state-branch write/lease then fails (or the process dies), the remote batch
    branch already sits on the repair commit while the manifest still records
    the candidate. A retry adopts that commit only when it is exactly this
    plan's single fix commit on the candidate, so a partial failure recovers
    without creating a duplicate commit and a foreign/divergent head is refused.
    """
    fetch_ref = f"refs/heads/{branch_ref}:refs/remotes/{remote}/{branch_ref}"
    _git(repo_root, "fetch", "--no-tags", remote, fetch_ref)
    fetched = _validate_sha(_git(repo_root, "rev-parse", f"refs/remotes/{remote}/{branch_ref}").strip(), "fetched branch head")
    if fetched != remote_head:
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} is at {fetched}, expected {remote_head}")
    parents = _git(repo_root, "rev-list", "--parents", "-n", "1", remote_head).split()
    if len(parents) != 2 or parents[1] != candidate:
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} is at {remote_head}, not a single repair commit on candidate {candidate}")
    count = _git(repo_root, "rev-list", "--count", f"{candidate}..{remote_head}").strip()
    if count != "1":
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} carries {count} commit(s) beyond candidate {candidate}")
    message = _git(repo_root, "log", "-1", "--format=%B", remote_head).strip()
    if message != _repair_commit_message(plan, candidate=candidate, branch_ref=branch_ref).strip():
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} head does not match this repair plan")
    identities = _git(repo_root, "log", "-1", "--format=%an%x00%ae%x00%cn%x00%ce", remote_head).strip().split("\x00")
    if identities != [commit_name, commit_email, commit_name, commit_email]:
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} repair commit is not authored by the trusted publisher")
    tree = _validate_sha(_git(repo_root, "rev-parse", f"{remote_head}^{{tree}}").strip(), "remote repair tree")
    if _patched_tree(repo_root, candidate=candidate, patch=str(plan["patch"])) != tree:
        raise RepairPublicationError(f"stale repair result: remote batch branch {branch_ref!r} carries a different repair diff than the validated plan")
    return remote_head


_PUBLISH_OPTION_DEFAULTS: dict[str, Any] = {
    "remote": "origin",
    "state_branch": batch_state.STATE_BRANCH_NAME,
    "path_in_branch": batch_state.STATE_BRANCH_FILE,
    "publisher": TRUSTED_PUBLISHER,
    "commit_name": MERGE_BOT_GIT_NAME,
    "commit_email": MERGE_BOT_GIT_EMAIL,
    "expected_base_sha": None,
    "applied_at": None,
}


def _resolve_publish_options(options: Mapping[str, Any]) -> dict[str, Any]:
    unexpected = sorted(set(options) - set(_PUBLISH_OPTION_DEFAULTS))
    if unexpected:
        raise RepairPublicationError("unexpected publish_repair option(s): " + ", ".join(unexpected))
    return {**_PUBLISH_OPTION_DEFAULTS, **options}


def publish_repair(
    *,
    batch_id: str,
    result: Mapping[str, Any] | str | Path,
    composition_fingerprint: str,
    candidate_sha: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    **options: Any,
) -> dict[str, Any]:
    """Validate, apply, push and durably record ONE repair patch publication."""
    settings = _resolve_publish_options(options)
    remote = settings["remote"]
    state_branch = settings["state_branch"]
    path_in_branch = settings["path_in_branch"]
    publisher = settings["publisher"]
    commit_name = settings["commit_name"]
    commit_email = settings["commit_email"]
    expected_base_sha = settings["expected_base_sha"]
    applied_at = settings["applied_at"]
    try:
        batch_id = batch_state._validate_batch_id(batch_id)
    except batch_state.BatchStateError as exc:
        raise RepairPublicationError(str(exc)) from exc
    candidate = _validate_sha(candidate_sha, "candidate_sha")
    composition = _validate_fingerprint(composition_fingerprint, "composition_fingerprint")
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
        raise RepairPublicationError(f"unknown batch {batch_id!r}: refusing repair publication")
    expected_branch = batch_state.batch_branch_name(batch_id)
    remote_head = _remote_branch_head(repo_root, remote, expected_branch)
    if remote_head is None:
        raise RepairPublicationError(f"batch branch {expected_branch!r} does not exist on remote {remote!r}")
    plan = _validated_plan_for_candidate(
        _load_result(result),
        batch_id=batch_id,
        batch=batch,
        batch_branch_ref=expected_branch,
        expected_candidate_sha=candidate,
        expected_composition_fingerprint=composition,
        expected_base_sha=expected_base_sha,
        remote_branch_head=remote_head,
        require_candidate_remote=remote_head == candidate,
    )
    if remote_head == candidate:
        _prepare_worktree_at_candidate(repo_root, remote=remote, branch_ref=expected_branch, candidate=candidate)
        repaired_head = apply_patch_commit(repo_root, plan=plan, commit_name=commit_name, commit_email=commit_email)
        # Push the single fix commit only to the exact reserved batch branch, with
        # a lease on the candidate so a concurrent move is refused rather than overwritten.
        _git(
            repo_root,
            "push",
            f"--force-with-lease=refs/heads/{expected_branch}:{candidate}",
            remote,
            f"HEAD:refs/heads/{expected_branch}",
        )
        pushed_head = _remote_branch_head(repo_root, remote, expected_branch)
        if pushed_head != repaired_head:
            raise RepairPublicationError(f"repair push verification failed: remote branch {expected_branch!r} is {pushed_head!r}, expected {repaired_head!r}")
    else:
        repaired_head = _adopt_existing_repair_head(
            repo_root,
            remote=remote,
            branch_ref=expected_branch,
            candidate=candidate,
            remote_head=remote_head,
            plan=plan,
            commit_name=commit_name,
            commit_email=commit_email,
        )
    published_at = applied_at or _now_iso()

    def operation(state: dict[str, Any]) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            batch_state.record_repair_publication(
                state,
                batch_id,
                composition_fingerprint=composition,
                base_sha=plan["base_sha"],
                candidate_sha=candidate,
                repair_commit=repaired_head,
                repaired_head=repaired_head,
                patch_sha256=plan["patch_sha256"],
                files=plan["files"],
                published_by=publisher,
                applied_at=published_at,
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
        message=f"batch_state: record repair publication {repaired_head} for {batch_id}",
    )
    proof = manifest["batches"][batch_id]["repair_proof"]
    return {
        "batch_id": batch_id,
        "batch_branch_ref": expected_branch,
        "base_sha": plan["base_sha"],
        "candidate_sha": candidate,
        "composition_fingerprint": composition,
        "repair_commit": repaired_head,
        "repaired_head": repaired_head,
        "patch_sha256": plan["patch_sha256"],
        "files": plan["files"],
        "published_by": publisher,
        "applied_at": published_at,
        "changed": bool(transition.get("changed")),
        "repair_proof": proof,
        "state_ref": new_ref,
    }


def publish_repair_patch(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`publish_repair`."""
    return publish_repair(**kwargs)


def publish_validated_patch(**kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`publish_repair`."""
    return publish_repair(**kwargs)


def apply_validated_patch(repo_root: str | Path, *, plan: Mapping[str, Any], commit_name: str = MERGE_BOT_GIT_NAME, commit_email: str = MERGE_BOT_GIT_EMAIL) -> str:
    """Alias for :func:`apply_patch_commit`."""
    return apply_patch_commit(repo_root, plan=plan, commit_name=commit_name, commit_email=commit_email)


def validate_repair_result_mapping(result: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`validate_publication_request`."""
    return validate_publication_request(result, **kwargs)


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


def _cmd_publish(args: argparse.Namespace) -> int:
    result = publish_repair(
        batch_id=args.batch_id,
        result=args.result,
        composition_fingerprint=args.composition_fingerprint,
        candidate_sha=args.candidate_sha,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
        publisher=args.publisher,
        commit_name=args.commit_name,
        commit_email=args.commit_email,
        expected_base_sha=args.base_sha or None,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_id", str(result["batch_id"])),
            ("repaired_head", str(result["repaired_head"])),
            ("repair_commit", str(result["repair_commit"])),
            ("candidate_sha", str(result["candidate_sha"])),
            ("composition_fingerprint", str(result["composition_fingerprint"])),
            ("batch_branch_ref", str(result["batch_branch_ref"])),
            ("patch_sha256", str(result["patch_sha256"])),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(
        json.dumps(
            {
                "batch_id": result["batch_id"],
                "batch_branch_ref": result["batch_branch_ref"],
                "candidate_sha": result["candidate_sha"],
                "composition_fingerprint": result["composition_fingerprint"],
                "repaired_head": result["repaired_head"],
                "repair_commit": result["repair_commit"],
                "patch_sha256": result["patch_sha256"],
                "files": result["files"],
            },
            sort_keys=True,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Restricted batch repair patch publication (FAR-3475)")
    sub = parser.add_subparsers(dest="command", required=True)
    publish_parser = sub.add_parser("publish", help="Validate and apply one repair patch as the single fix commit")
    _add_state_args(publish_parser)
    publish_parser.add_argument("--result", required=True, help="repair result JSON file")
    publish_parser.add_argument("--composition-fingerprint", required=True)
    publish_parser.add_argument("--candidate-sha", required=True)
    publish_parser.add_argument("--base-sha", default="")
    publish_parser.add_argument("--publisher", default=TRUSTED_PUBLISHER)
    publish_parser.add_argument("--commit-name", default=MERGE_BOT_GIT_NAME)
    publish_parser.add_argument("--commit-email", default=MERGE_BOT_GIT_EMAIL)
    publish_parser.set_defaults(func=_cmd_publish)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_repair_publication: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
