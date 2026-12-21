#!/usr/bin/env python3
"""Temporary batch PR lifecycle for the merge train (FAR-3471, ADR 074).

A reserved batch gets one temporary branch cut from main and one reserved pull
request. This module owns that PR's creation, verification and cleanup and is
deliberately standard-library only so the workflow can call it directly and its
state machine is unit-testable without GitHub, git or a network.

Identity and isolation
----------------------

A batch PR is recognised by a machine-controlled identity, never by an editable
label: the GitHub Actions bot login (``github-actions[bot]``) on a reserved
``merge-train-`` branch targeting ``main``, backed by a durable artefact record
whose ``batch_id``, derived branch name and head SHA match the PR. Workflows
call the verification helpers here; the merge train and cleanup use the same
predicate so a human-authored PR cannot claim the reserved namespace.

Creation is tied to the durable batch reservation
-------------------------------------------------

``ensure`` reads the durable manifest, requires an active reserved batch with a
valid branch name, and verifies the batch branch holds exactly one source squash
commit per included source PR in composition order (a source the build excluded
and recorded RELEASED has no branch commit and is not required). Existing PRs and recorded
artefacts are reused idempotently; a PR created before a crash is adopted and
registered on the next run. Generated title/body contain only machine metadata
and the ``Proves:`` test references derived from the reserved source PRs (so the
real Prove the fix marker check can validate the combined batch diff), never
closing-keyword syntax or copied source-PR prose.

Cleanup
-------

``cleanup`` closes the batch PR and deletes its branch only for a landed batch or
a confirmed (recorded) abort, and only after the whole state and remote identity
validate. Each remote action is idempotent, so repeating cleanup is safe. Any
unknown, active, uncertain, partially landed, malformed or inconsistent state
fails closed without touching a PR or branch. No path in this module merges a
batch PR.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, cast

_BATCH_STATE_MODULE: Any | None = None


class BatchPrError(Exception):
    """A batch-PR operation could not be completed safely (fail closed)."""


def _load_batch_state() -> Any:
    """Load the sibling batch_state module once (its name is not importable)."""
    global _BATCH_STATE_MODULE
    if _BATCH_STATE_MODULE is None:
        path = Path(__file__).with_name("batch_state.py")
        spec = spec_from_file_location("batch_state_for_pr", path)
        if spec is None or spec.loader is None:
            raise BatchPrError(f"cannot load the durable batch state module from {path}")
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        _BATCH_STATE_MODULE = module
    return _BATCH_STATE_MODULE


batch_state = _load_batch_state()

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
BRANCH_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SOURCE_COMMIT_RE = re.compile(r"^squash! Merge PR #([1-9]\d*)$")
#: GitHub closing-keyword syntax: close/fix/resolve followed by an issue or URL.
CLOSING_KEYWORD_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*"
    r"(?:#\d+|https?://[^\s]+|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+)"
)
CLEANUP_COMMENT = "Batch lifecycle cleanup: this temporary merge-train batch PR is no longer active."
#: A batch that changes product source must carry a valid proving-test marker
#: just like an ordinary PR, so the temporary batch PR's body derives
#: ``Proves:`` lines from the reserved source PRs that already passed the gate.
PRODUCT_SOURCE_PREFIXES = ("backend/src/", "frontend/src/")
_FENCE_RE = re.compile(r"(?P<fence>```|~~~).*?(?P=fence)", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
PROVES_MARKER_RE = re.compile(r"^\s*(?:[-*+]\s+)?proves:(?P<rest>.*)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Process, git and GitHub wrappers
# ---------------------------------------------------------------------------


def _run(argv: Sequence[str], *, cwd: str | Path | None = None, input_text: str | None = None) -> str:
    """Run a command; raise ``BatchPrError`` on a non-zero exit or spawn error."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BatchPrError(f"could not run {argv[0]}: {exc}") from exc
    if proc.returncode != 0:
        lines = [line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        detail = lines[-1].strip() if lines else ""
        raise BatchPrError(f"{' '.join(str(part) for part in argv[:3])} exited {proc.returncode}: {detail[:500]}")
    return proc.stdout


def _git(repo_root: str | Path, *args: str) -> str:
    return _run(["git", *args], cwd=repo_root)


def _gh(*args: str) -> str:
    return _run(["gh", *args])


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_SLUG_RE.match(repo):
        raise BatchPrError(f"invalid repo {repo!r}: expected 'owner/name'")
    return repo


def _validate_remote(remote: str) -> str:
    if not isinstance(remote, str) or not REMOTE_RE.match(remote) or remote.startswith("-"):
        raise BatchPrError(f"invalid git remote name {remote!r}")
    return remote


def _validate_pr_number(value: object, field: str = "number") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 2_147_483_647:
        raise BatchPrError(f"{field} must be a positive 32-bit integer PR number")
    return value


def _require_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise BatchPrError(f"{field} must be a lowercase hex commit SHA")
    return value


def _require_branch_ref(value: object, field: str = "branch_ref") -> str:
    if not isinstance(value, str) or not BRANCH_REF_RE.match(value) or ".." in value or value.startswith("-"):
        raise BatchPrError(f"{field} is not a valid branch name: {value!r}")
    return value


def _validate_source_numbers(source_numbers: Sequence[object]) -> list[int]:
    if not source_numbers:
        raise BatchPrError("a batch PR requires at least one included source PR")
    numbers: list[int] = []
    for index, raw in enumerate(source_numbers):
        numbers.append(_validate_pr_number(raw, f"source_numbers[{index}]"))
    if len(set(numbers)) != len(numbers):
        raise BatchPrError("source PR numbers must be unique")
    return numbers


# ---------------------------------------------------------------------------
# Safe generated metadata
# ---------------------------------------------------------------------------


def _strip_documentation(text: str) -> str:
    """Blank out fenced code blocks and HTML comments before reading markers."""
    return _HTML_COMMENT_RE.sub("\n", _FENCE_RE.sub("\n", text))


def extract_proves_refs(body: str, *, changed_files: Sequence[str] | None = None) -> list[str]:
    """Extract valid-shaped ``Proves:`` test references from PR body text.

    Mirrors the prove-the-fix marker grammar: fenced blocks and HTML comments
    are ignored, one reference per marker line, refs containing a comma are
    dropped (the checker treats a comma as a malformed multi-ref line), and a
    reference whose test module the combined batch does not change is dropped.
    The emitted lines are still validated by the real prove-the-fix checker;
    this only sources the candidate references from the reserved source PRs.
    """
    if not isinstance(body, str):
        return []
    touched = {path.replace("\\", "/") for path in (changed_files or ())}
    refs: list[str] = []
    for line in _strip_documentation(body).splitlines():
        match = PROVES_MARKER_RE.match(line)
        if match is None:
            continue
        ref = match.group("rest").strip().strip("`").strip()
        if not ref or "," in ref or "::" not in ref:
            continue
        module = ref.split("::", 1)[0].strip()
        if module not in touched:
            continue
        refs.append(ref)
    return list(dict.fromkeys(refs))


def closing_keyword_problem(text: str) -> str | None:
    """Return GitHub closing-keyword syntax found in ``text``, or None."""
    if not isinstance(text, str):
        raise BatchPrError("closing-keyword check requires text")
    match = CLOSING_KEYWORD_RE.search(text)
    if match is None:
        return None
    return f"contains closing-keyword syntax {match.group(0)!r}"


def build_batch_pr_metadata(
    *,
    batch_id: str,
    source_numbers: Sequence[int],
    head_sha: str,
    base_sha: str,
    proves_refs: Sequence[str] = (),
) -> dict[str, str]:
    """Build the machine-generated title and body of a reserved batch PR.

    The metadata contains only batch identity, SHAs/PR numbers and the
    ``Proves:`` test references carried from the reserved source PRs - never any
    source PR prose - and is checked for closing-keyword syntax before it can be
    returned.
    """
    try:
        batch_state.batch_branch_name(batch_id)
    except batch_state.BatchStateError as exc:
        raise BatchPrError(str(exc)) from exc
    numbers = _validate_source_numbers(source_numbers)
    base = _require_sha(base_sha, "base_sha")
    head = _require_sha(head_sha, "head_sha")
    refs: list[str] = []
    for index, raw_ref in enumerate(proves_refs):
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            raise BatchPrError(f"proves_refs[{index}] must be a non-empty string")
        if "," in raw_ref:
            raise BatchPrError(f"proves_refs[{index}] must name exactly one test (no comma)")
        refs.append(raw_ref.strip())
    title = f"Merge train batch {batch_id}"
    sources = ", ".join(f"#{number}" for number in numbers)
    lines = [
        "Temporary integration batch PR generated by the merge train.",
        "",
        f"Batch: {batch_id}",
        f"Base: {base}",
        f"Head: {head}",
        f"Sources: {sources}",
    ]
    if refs:
        lines.extend(["", "Proving tests carried from the reserved source PRs:", *(f"Proves: {ref}" for ref in refs)])
    lines.extend(
        [
            "",
            "Machine-owned batch artefact: ordinary PR automation skips this PR and its branch.",
            "Cleanup removes the branch and this PR after the batch lands or is abandoned.",
        ]
    )
    body = "\n".join(lines)
    for field, text in (("title", title), ("body", body)):
        problem = closing_keyword_problem(text)
        if problem is not None:
            raise BatchPrError(f"generated batch PR {field} {problem}")
    return {"title": title, "body": body}


# ---------------------------------------------------------------------------
# Branch composition verification
# ---------------------------------------------------------------------------


def parse_source_commit_subject(subject: str) -> int | None:
    if not isinstance(subject, str):
        return None
    match = SOURCE_COMMIT_RE.match(subject.strip())
    if match is None:
        return None
    return int(match.group(1))


def validate_branch_commits(
    *,
    base_sha: str,
    head_sha: str,
    commit_subjects: Sequence[str],
    source_numbers: Sequence[int],
) -> list[str]:
    """Return composition problems; empty means exactly one commit per included source."""
    problems: list[str] = []
    _require_sha(base_sha, "base_sha")
    _require_sha(head_sha, "head_sha")
    try:
        numbers = _validate_source_numbers(source_numbers)
    except BatchPrError as exc:
        return [str(exc)]
    if len(commit_subjects) != len(numbers):
        problems.append(f"batch branch has {len(commit_subjects)} commit(s) for {len(numbers)} included source(s); exactly one commit per included source is required")
    parsed: list[int] = []
    for index, subject in enumerate(commit_subjects):
        number = parse_source_commit_subject(subject)
        if number is None:
            problems.append(f"commit {index + 1} subject {subject!r} is not a source squash commit ('squash! Merge PR #<n>')")
        else:
            parsed.append(number)
    if problems:
        return problems
    if sorted(parsed) != sorted(numbers):
        problems.append(f"batch branch commits {parsed} do not match the included source numbers {numbers} one-for-one")
        return problems
    if parsed != numbers:
        problems.append(f"batch branch commit order {parsed} does not match the included source order {numbers}")
    return problems


def read_branch_composition(repo_root: str | Path, *, base_sha: str, branch_ref: str) -> tuple[str, list[str]]:
    """Resolve the batch branch head and its commit subjects above the base."""
    base = _require_sha(base_sha, "base_sha")
    branch = _require_branch_ref(branch_ref)
    root = Path(repo_root).resolve()
    head = _require_sha(_git(root, "rev-parse", "--verify", f"{branch}^{{commit}}").strip(), "branch head")
    try:
        _git(root, "merge-base", "--is-ancestor", base, head)
    except BatchPrError as exc:
        raise BatchPrError(f"batch branch {branch!r} is not cut from the reserved base {base}: {exc}") from exc
    output = _git(root, "log", "--reverse", "--format=%s", f"{base}..{head}")
    return head, output.splitlines()


# ---------------------------------------------------------------------------
# GitHub PR reads
# ---------------------------------------------------------------------------


def _string_field(obj: Mapping[str, Any], key: str, field: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise BatchPrError(f"{field} is missing or not a string")
    return value


def get_pull(repo: str, number: int) -> dict[str, Any]:
    """Read the PR identity fields used by every batch-PR verification."""
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    raw = _gh("api", f"repos/{repo}/pulls/{number}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BatchPrError(f"could not parse pull request #{number} JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchPrError(f"pull request #{number} response is not an object")
    returned_number = data.get("number")
    if not isinstance(returned_number, int) or isinstance(returned_number, bool) or returned_number != number:
        raise BatchPrError(f"pull request response number {returned_number!r} does not match #{number}")
    head = data.get("head")
    base = data.get("base")
    user = data.get("user")
    if not isinstance(head, dict) or not isinstance(base, dict) or not isinstance(user, dict):
        raise BatchPrError(f"pull request #{number} response is missing head/base/user")
    return {
        "number": number,
        "state": _string_field(data, "state", f"pull #{number}.state"),
        "author_login": _string_field(user, "login", f"pull #{number}.user.login"),
        "head_ref": _string_field(head, "ref", f"pull #{number}.head.ref"),
        "head_sha": _require_sha(head.get("sha"), f"pull #{number}.head.sha"),
        "base_ref": _string_field(base, "ref", f"pull #{number}.base.ref"),
    }


def get_pull_body(repo: str, number: int) -> str:
    """Read one pull request's body text (used to source ``Proves:`` markers)."""
    repo = validate_repo(repo)
    number = _validate_pr_number(number)
    raw = _gh("api", f"repos/{repo}/pulls/{number}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BatchPrError(f"could not parse pull request #{number} JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchPrError(f"pull request #{number} response is not an object")
    returned_number = data.get("number")
    if not isinstance(returned_number, int) or isinstance(returned_number, bool) or returned_number != number:
        raise BatchPrError(f"pull request response number {returned_number!r} does not match #{number}")
    body = data.get("body")
    return body if isinstance(body, str) else ""


def find_open_pull_by_branch(repo: str, branch_ref: str) -> int | None:
    """Return the unique open PR number for ``branch_ref``, or None."""
    repo = validate_repo(repo)
    branch = _require_branch_ref(branch_ref)
    owner = repo.split("/", 1)[0]
    raw = _gh("api", f"repos/{repo}/pulls?state=open&head={owner}:{branch}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BatchPrError(f"could not parse open PR list for {branch!r}: {exc}") from exc
    if not isinstance(data, list):
        raise BatchPrError(f"open PR list for {branch!r} is not a list")
    matches: list[int] = []
    for item in data:
        if not isinstance(item, dict):
            raise BatchPrError(f"open PR list for {branch!r} contains a malformed entry")
        head = item.get("head")
        if not isinstance(head, dict):
            raise BatchPrError(f"open PR list for {branch!r} contains an entry without head")
        if head.get("ref") != branch:
            continue
        matches.append(_validate_pr_number(item.get("number"), "open PR number"))
    if not matches:
        return None
    if len(matches) > 1:
        raise BatchPrError(f"multiple open PRs ({matches}) exist for batch branch {branch!r}; refusing ambiguous recovery")
    return matches[0]


def _validate_pull_matches_batch(
    pull: Mapping[str, Any],
    *,
    expected_number: int,
    expected_branch: str,
    expected_head_sha: str,
    expected_state: str | None,
) -> None:
    number = _validate_pr_number(pull.get("number"))
    if number != expected_number:
        raise BatchPrError(f"pull request identity mismatch: expected #{expected_number}, got #{number}")
    if pull.get("author_login") != batch_state.BATCH_PR_AUTHOR_LOGIN:
        raise BatchPrError(f"batch PR #{number} author {pull.get('author_login')!r} is not the machine identity {batch_state.BATCH_PR_AUTHOR_LOGIN!r}")
    if pull.get("base_ref") != "main":
        raise BatchPrError(f"batch PR #{number} base {pull.get('base_ref')!r} is not 'main'")
    if pull.get("head_ref") != expected_branch:
        raise BatchPrError(f"batch PR #{number} head ref {pull.get('head_ref')!r} does not match {expected_branch!r}")
    if pull.get("head_sha") != expected_head_sha:
        raise BatchPrError(f"batch PR #{number} head SHA {pull.get('head_sha')!r} does not match {expected_head_sha!r}")
    if expected_state is not None and pull.get("state") != expected_state:
        raise BatchPrError(f"batch PR #{number} state {pull.get('state')!r} is not {expected_state!r}")


def _create_batch_pr(repo: str, *, branch_ref: str, metadata: Mapping[str, str]) -> int:
    raw = _gh(
        "api",
        "-X",
        "POST",
        f"repos/{repo}/pulls",
        "-f",
        f"title={metadata['title']}",
        "-f",
        f"body={metadata['body']}",
        "-f",
        f"head={branch_ref}",
        "-f",
        "base=main",
    )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BatchPrError(f"could not parse created pull request JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BatchPrError("created pull request response is not an object")
    return _validate_pr_number(data.get("number"), "created PR number")


# ---------------------------------------------------------------------------
# Creation / recovery (idempotent, tied to the durable reservation)
# ---------------------------------------------------------------------------


def _require_active_batch(manifest: Mapping[str, Any], batch_id: str) -> dict[str, Any]:
    batch: dict[str, Any] | None = manifest["batches"].get(batch_id)
    if batch is None:
        raise BatchPrError(f"unknown batch {batch_id!r}: no batch PR may be created without a durable reservation")
    if batch["status"] != batch_state.BATCH_ACTIVE:
        raise BatchPrError(f"batch {batch_id!r} is {batch['status']!r}; only an active reserved batch gets a batch PR")
    return batch


def _expected_batch_branch(batch_id: str) -> str:
    try:
        return cast("str", batch_state.batch_branch_name(batch_id))
    except batch_state.BatchStateError as exc:
        raise BatchPrError(str(exc)) from exc


def _validate_composed_branch(
    repo_root: str | Path,
    batch: Mapping[str, Any],
    branch: str,
    expected_head_sha: str | None,
) -> tuple[str, list[int], str]:
    # Only the sources included in the composition must have one branch commit
    # each; a source the build excluded (released, no squash commit) is outside
    # the composed branch and is not required.
    source_numbers = batch_state.included_source_numbers(batch)
    base_sha = str(batch["base_sha"])
    head_sha, subjects = read_branch_composition(repo_root, base_sha=base_sha, branch_ref=branch)
    if expected_head_sha is not None:
        expected = _require_sha(expected_head_sha, "expected_head_sha")
        if head_sha != expected:
            raise BatchPrError(f"batch branch head {head_sha} does not match the expected head {expected}")
    problems = validate_branch_commits(
        base_sha=base_sha,
        head_sha=head_sha,
        commit_subjects=subjects,
        source_numbers=source_numbers,
    )
    if problems:
        raise BatchPrError("batch branch composition is invalid: " + "; ".join(problems))
    return head_sha, source_numbers, base_sha


def _registered_artefact_result(
    *,
    manifest: Mapping[str, Any],
    batch_id: str,
    repo: str,
    expected_branch: str,
    head_sha: str,
    branch: str,
    state_ref: str,
) -> dict[str, Any] | None:
    recorded = [artefact for artefact in manifest["artefacts"].values() if artefact["batch_id"] == batch_id and artefact["status"] == batch_state.ARTEFACT_ACTIVE]
    if len(recorded) > 1:
        raise BatchPrError(f"batch {batch_id!r} has multiple active artefacts; refusing ambiguous batch PR handling")
    if not recorded:
        return None
    artefact = recorded[0]
    number = _validate_pr_number(artefact["number"])
    recorded_head = artefact["head_sha"]
    if recorded_head is None or recorded_head != head_sha:
        raise BatchPrError(f"recorded batch PR #{number} head {recorded_head!r} does not match branch head {head_sha}")
    pull = get_pull(repo, number)
    problem = batch_state.batch_artefact_problem(
        manifest,
        number=number,
        head_sha=recorded_head,
        head_ref=pull["head_ref"],
        author_login=pull["author_login"],
        base_ref=pull["base_ref"],
    )
    if problem is not None:
        raise BatchPrError(f"recorded batch PR #{number} failed verification: {problem}")
    _validate_pull_matches_batch(
        pull,
        expected_number=number,
        expected_branch=expected_branch,
        expected_head_sha=head_sha,
        expected_state="open",
    )
    return {
        "pr_number": number,
        "head_sha": head_sha,
        "branch_ref": branch,
        "created": False,
        "adopted": False,
        "changed": False,
        "state_ref": state_ref,
    }


def _branch_diff_files(repo_root: str | Path, base_sha: str, head_sha: str) -> list[str]:
    output = _git(Path(repo_root).resolve(), "diff", "--name-only", f"{base_sha}...{head_sha}")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _source_proves_refs(
    repo: str,
    batch: Mapping[str, Any],
    *,
    repo_root: str | Path,
    base_sha: str,
    head_sha: str,
) -> list[str]:
    """Collect ``Proves:`` refs from the reserved source PRs for the batch body.

    Only a batch whose combined diff changes product source needs the marker; a
    no-product-source batch carries none. Each kept ref's test module is part of
    the combined batch diff, and the real prove-the-fix workflow/checker decides
    the validity of the batch body.
    """
    changed = _branch_diff_files(repo_root, base_sha, head_sha)
    if not any(path.startswith(PRODUCT_SOURCE_PREFIXES) for path in changed):
        return []
    refs: list[str] = []
    for source in batch_state.included_sources(batch):
        number = _validate_pr_number(source["number"], "source number")
        refs.extend(extract_proves_refs(get_pull_body(repo, number), changed_files=changed))
    return list(dict.fromkeys(refs))


def _create_or_adopt_batch_pr(
    *,
    repo: str,
    branch: str,
    expected_branch: str,
    batch_id: str,
    source_numbers: list[int],
    head_sha: str,
    base_sha: str,
    proves_refs: Sequence[str] = (),
) -> tuple[int, bool, bool]:
    existing_number = find_open_pull_by_branch(repo, branch)
    if existing_number is None:
        metadata = build_batch_pr_metadata(
            batch_id=batch_id,
            source_numbers=source_numbers,
            head_sha=head_sha,
            base_sha=base_sha,
            proves_refs=proves_refs,
        )
        number = _create_batch_pr(repo, branch_ref=branch, metadata=metadata)
        created = True
        adopted = False
    else:
        number = existing_number
        created = False
        adopted = True
    pull = get_pull(repo, number)
    _validate_pull_matches_batch(
        pull,
        expected_number=number,
        expected_branch=expected_branch,
        expected_head_sha=head_sha,
        expected_state="open",
    )
    return number, created, adopted


def _ensure_impl(
    *,
    repo: str,
    batch_id: str,
    branch_ref: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
    expected_head_sha: str | None,
) -> dict[str, Any]:
    repo = validate_repo(repo)
    remote = _validate_remote(remote)
    branch = _require_branch_ref(branch_ref)
    manifest, state_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    batch = _require_active_batch(manifest, batch_id)
    expected_branch = _expected_batch_branch(batch_id)
    if branch != expected_branch:
        raise BatchPrError(f"branch ref {branch!r} does not match the durable batch branch {expected_branch!r}")
    head_sha, source_numbers, base_sha = _validate_composed_branch(repo_root, batch, branch, expected_head_sha)
    existing = _registered_artefact_result(
        manifest=manifest,
        batch_id=batch_id,
        repo=repo,
        expected_branch=expected_branch,
        head_sha=head_sha,
        branch=branch,
        state_ref=state_ref,
    )
    if existing is not None:
        return existing
    proves_refs = _source_proves_refs(
        repo,
        batch,
        repo_root=repo_root,
        base_sha=base_sha,
        head_sha=head_sha,
    )
    number, created, adopted = _create_or_adopt_batch_pr(
        repo=repo,
        branch=branch,
        expected_branch=expected_branch,
        batch_id=batch_id,
        source_numbers=source_numbers,
        head_sha=head_sha,
        base_sha=base_sha,
        proves_refs=proves_refs,
    )

    def register(manifest_state: dict[str, Any]) -> dict[str, Any]:
        result: Any = batch_state.register_artefact(manifest_state, number, head_sha=head_sha, batch_id=batch_id)
        return cast("dict[str, Any]", result)

    try:
        _manifest, result, new_ref = batch_state.apply_state_transition(
            state_path,
            ref_path,
            repo_root=repo_root,
            remote=remote,
            branch=state_branch,
            path_in_branch=path_in_branch,
            operation=register,
            message=f"batch_state: register batch PR #{number} for {batch_id}",
        )
    except (batch_state.BatchStateError, OSError, ValueError) as exc:
        raise BatchPrError(f"batch PR #{number} exists but durable artefact registration failed (recoverable on retry): {exc}") from exc
    return {
        "pr_number": number,
        "head_sha": head_sha,
        "branch_ref": branch,
        "created": created,
        "adopted": adopted,
        "changed": bool(result.get("changed")),
        "state_ref": new_ref,
    }


def ensure_batch_pr(
    *,
    repo: str,
    batch_id: str,
    branch_ref: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = "merge-train-state",
    path_in_branch: str = "batch_state.json",
    expected_head_sha: str | None = None,
) -> dict[str, Any]:
    """Ensure the reserved batch has its temporary branch PR (idempotent)."""
    return _ensure_impl(
        repo=repo,
        batch_id=batch_id,
        branch_ref=branch_ref,
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        expected_head_sha=expected_head_sha,
    )


# ---------------------------------------------------------------------------
# Cleanup (idempotent, fail-closed)
# ---------------------------------------------------------------------------


def _branch_exists_remote(repo_root: str | Path, remote: str, branch_ref: str) -> bool:
    root = Path(repo_root).resolve()
    output = _git(root, "ls-remote", "--heads", remote, f"refs/heads/{branch_ref}")
    return bool(output.strip())


def _delete_remote_branch(repo_root: str | Path, remote: str, branch_ref: str) -> None:
    root = Path(repo_root).resolve()
    try:
        _git(root, "push", remote, "--delete", f"refs/heads/{branch_ref}")
    except BatchPrError as exc:
        if _branch_exists_remote(root, remote, branch_ref):
            raise BatchPrError(f"could not delete batch branch {branch_ref!r}: {exc}") from exc
        # The branch vanished concurrently: deletion is idempotently satisfied.


def _validate_cleanup_batch(batch_id: str, manifest: Mapping[str, Any]) -> str:
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise BatchPrError(f"unknown batch {batch_id!r}: refusing cleanup without durable state")
    status: str = batch["status"]
    isolation_terminal = status == batch_state.BATCH_PARKED and batch.get("isolation") is not None
    if status not in (batch_state.BATCH_LANDED, batch_state.BATCH_ABORTED, batch_state.BATCH_PARTITIONED) and not isolation_terminal:
        raise BatchPrError(f"refusing cleanup for batch {batch_id!r} in status {status!r}; cleanup requires a landed, partitioned/isolated-parked or confirmed-aborted batch")
    if status == batch_state.BATCH_ABORTED and not str(batch["reason"]).strip():
        raise BatchPrError(f"refusing cleanup for batch {batch_id!r}: aborted state records no confirmation reason (partial state)")
    return status


def _pull_needs_close(pr_number: int, pull_state: str, status: str) -> bool:
    if pull_state == "open":
        return True
    if pull_state == "closed":
        return False
    if pull_state == "merged" and status == batch_state.BATCH_LANDED:
        # FAR-3472: the protected batch promotion lands the batch PR itself
        # by squash-merging it, so a merged batch PR is the expected state
        # for a landed batch (it needs no close, only branch cleanup).
        return False
    raise BatchPrError(f"batch PR #{pr_number} is in unexpected state {pull_state!r}; refusing cleanup")


def _cleanup_pr_decision(
    *,
    manifest: Mapping[str, Any],
    repo: str,
    artefact: Mapping[str, Any],
    expected_branch: str,
    status: str,
) -> tuple[int, bool]:
    pr_number = _validate_pr_number(artefact["number"])
    artefact_head = artefact["head_sha"]
    if artefact_head is None:
        raise BatchPrError(f"batch PR #{pr_number} has no recorded head SHA (partial state; refusing cleanup)")
    pull = get_pull(repo, pr_number)
    problem = batch_state.batch_artefact_problem(
        manifest,
        number=pr_number,
        head_sha=artefact_head,
        head_ref=pull["head_ref"],
        author_login=pull["author_login"],
        base_ref=pull["base_ref"],
    )
    if problem is not None:
        raise BatchPrError(f"batch PR #{pr_number} failed verification: {problem}")
    if pull["head_ref"] != expected_branch:
        raise BatchPrError(f"batch PR #{pr_number} head ref {pull['head_ref']!r} does not match {expected_branch!r}")
    if pull["head_sha"] != artefact_head:
        raise BatchPrError(f"batch PR #{pr_number} head SHA {pull['head_sha']!r} does not match recorded {artefact_head!r}")
    return pr_number, _pull_needs_close(pr_number, pull["state"], status)


def _abandon_active_artefacts(
    *,
    batch_id: str,
    status: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
) -> tuple[bool, str]:
    def abandon_active(manifest_state: dict[str, Any]) -> dict[str, Any]:
        changed_any = False
        for candidate in manifest_state["artefacts"].values():
            if candidate["batch_id"] != batch_id or candidate["status"] != batch_state.ARTEFACT_ACTIVE:
                continue
            result: Any = batch_state.abandon_artefact(
                manifest_state,
                int(candidate["number"]),
                reason=f"cleaned up after batch {status}",
            )
            changed_any = changed_any or bool(result.get("changed"))
        return {"changed": changed_any}

    try:
        _manifest, result, new_ref = batch_state.apply_state_transition(
            state_path,
            ref_path,
            repo_root=repo_root,
            remote=remote,
            branch=state_branch,
            path_in_branch=path_in_branch,
            operation=abandon_active,
            message=f"batch_state: clean up batch PR for {batch_id}",
        )
    except (batch_state.BatchStateError, OSError, ValueError) as exc:
        raise BatchPrError(f"batch PR/branch cleanup completed but durable state update failed (retry is idempotent): {exc}") from exc
    return bool(result.get("changed")), new_ref


def cleanup_batch_pr(
    *,
    repo: str,
    batch_id: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str = "origin",
    state_branch: str = "merge-train-state",
    path_in_branch: str = "batch_state.json",
) -> dict[str, Any]:
    """Close the batch PR and delete its branch for a landed/aborted/partitioned batch."""
    repo = validate_repo(repo)
    remote = _validate_remote(remote)
    manifest, state_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    status = _validate_cleanup_batch(batch_id, manifest)
    expected_branch = _expected_batch_branch(batch_id)
    artefacts = [artefact for artefact in manifest["artefacts"].values() if artefact["batch_id"] == batch_id]
    if len(artefacts) > 1:
        raise BatchPrError(f"batch {batch_id!r} has multiple artefacts; refusing ambiguous cleanup")

    pr_number: int | None = None
    close_needed = False
    if artefacts:
        pr_number, close_needed = _cleanup_pr_decision(
            manifest=manifest,
            repo=repo,
            artefact=artefacts[0],
            expected_branch=expected_branch,
            status=status,
        )

    branch_exists = _branch_exists_remote(repo_root, remote, expected_branch)

    closed = False
    branch_deleted = False
    if close_needed and pr_number is not None:
        try:
            _gh("pr", "close", str(pr_number), "--repo", repo, "--comment", CLEANUP_COMMENT)
        except BatchPrError as exc:
            raise BatchPrError(f"could not close batch PR #{pr_number}: {exc}") from exc
        closed = True
    if branch_exists:
        _delete_remote_branch(repo_root, remote, expected_branch)
        branch_deleted = True

    changed = False
    new_ref = state_ref
    active = any(artefact["status"] == batch_state.ARTEFACT_ACTIVE for artefact in artefacts)
    if active:
        changed, new_ref = _abandon_active_artefacts(
            batch_id=batch_id,
            status=status,
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo_root,
            remote=remote,
            state_branch=state_branch,
            path_in_branch=path_in_branch,
        )

    return {
        "pr_number": pr_number,
        "closed": closed,
        "branch_ref": expected_branch,
        "branch_deleted": branch_deleted,
        "changed": changed,
        "state_ref": new_ref,
        "status": status,
    }


# ---------------------------------------------------------------------------
# Workflow guards
# ---------------------------------------------------------------------------


def classify_pull_for_gate(pull: Mapping[str, Any], *, run_head_sha: str) -> dict[str, Any]:
    """Classify a PR for CI's current-head gate (reserved batch skips automation)."""
    run_sha = _require_sha(run_head_sha, "run_head_sha")
    identity_problem = batch_state.reserved_batch_identity_problem(
        author_login=pull.get("author_login"),
        head_ref=pull.get("head_ref"),
        base_ref=pull.get("base_ref"),
    )
    reserved = identity_problem is None
    head_sha = _require_sha(pull.get("head_sha"), "pull head_sha")
    return {
        "reserved": reserved,
        "current": (not reserved) and head_sha == run_sha,
        "head_sha": head_sha,
    }


def is_reserved_pr(repo: str, number: int) -> bool:
    """True when the PR carries the machine-controlled reserved-batch identity."""
    pull = get_pull(repo, number)
    return (
        batch_state.reserved_batch_identity_problem(
            author_login=pull["author_login"],
            head_ref=pull["head_ref"],
            base_ref=pull["base_ref"],
        )
        is None
    )


# ---------------------------------------------------------------------------
# CLI handlers
# ---------------------------------------------------------------------------


def _cmd_ensure(args: argparse.Namespace) -> int:
    result = ensure_batch_pr(
        repo=args.repo,
        batch_id=args.batch_id,
        branch_ref=args.branch_ref,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
        expected_head_sha=args.head_sha or None,
    )
    _write_github_output(
        args.github_output,
        [
            ("pr_number", str(result["pr_number"])),
            ("head_sha", str(result["head_sha"])),
            ("branch_ref", str(result["branch_ref"])),
            ("created", "true" if result["created"] else "false"),
            ("adopted", "true" if result["adopted"] else "false"),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(f"batch_pr: ensured PR #{result['pr_number']} for branch {result['branch_ref']} (created={result['created']} adopted={result['adopted']} changed={result['changed']})")
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    result = cleanup_batch_pr(
        repo=args.repo,
        batch_id=args.batch_id,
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
            ("pr_number", "" if result["pr_number"] is None else str(result["pr_number"])),
            ("closed", "true" if result["closed"] else "false"),
            ("branch_ref", str(result["branch_ref"])),
            ("branch_deleted", "true" if result["branch_deleted"] else "false"),
            ("changed", "true" if result["changed"] else "false"),
            ("state_ref", str(result["state_ref"])),
        ],
    )
    print(f"batch_pr: cleanup batch={args.batch_id} status={result['status']} pr={result['pr_number']} closed={result['closed']} branch_deleted={result['branch_deleted']}")
    return 0


def _cmd_is_reserved_pr(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    number = _validate_pr_number(args.pr)
    try:
        reserved = is_reserved_pr(repo, number)
    except BatchPrError as exc:
        print(f"::warning::could not read PR #{number} for the reserved-batch guard ({exc}); treating it as an ordinary PR.")
        _write_github_output(args.github_output, [("reserved", "false")])
        print("batch_pr: reserved=false (read failed; fail open for ordinary PR automation)")
    else:
        _write_github_output(args.github_output, [("reserved", "true" if reserved else "false")])
        if reserved:
            print(f"::notice::PR #{number} is a reserved merge-train batch PR - ordinary PR automation skips it.")
        print(f"batch_pr: PR #{number} reserved={reserved}")
    return 0


def _cmd_pr_gate(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    number = _validate_pr_number(args.pr)
    pull = get_pull(repo, number)
    classification = classify_pull_for_gate(pull, run_head_sha=args.run_head_sha)
    _write_github_output(
        args.github_output,
        [
            ("current", "true" if classification["current"] else "false"),
            ("reserved", "true" if classification["reserved"] else "false"),
            ("head_sha", str(classification["head_sha"])),
        ],
    )
    if classification["reserved"]:
        print(f"::notice::PR #{number} is a reserved merge-train batch PR ({pull['head_ref']}) - ordinary PR automation skips it.")
    elif not classification["current"]:
        print(f"::notice::PR #{number} moved from {args.run_head_sha} to {classification['head_sha']}; this run is superseded and expensive validation will be skipped.")
    else:
        print(f"PR #{number} still points at {args.run_head_sha}; current=true.")
    return 0


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", required=True, help="local durable state file path")
    parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default=batch_state.STATE_BRANCH_NAME)
    parser.add_argument("--path-in-branch", default=batch_state.STATE_BRANCH_FILE)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--repo", required=True, help="GitHub repository slug owner/name")
    parser.add_argument("--github-output", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Temporary merge-train batch PR lifecycle (FAR-3471)")
    sub = parser.add_subparsers(dest="command", required=True)

    ensure_parser = sub.add_parser("ensure", help="Ensure the reserved batch has its temporary branch PR")
    _add_state_args(ensure_parser)
    ensure_parser.add_argument("--branch-ref", required=True)
    ensure_parser.add_argument("--head-sha", default="")
    ensure_parser.set_defaults(func=_cmd_ensure)

    cleanup_parser = sub.add_parser("cleanup", help="Close the batch PR and delete its branch after landing/abort")
    _add_state_args(cleanup_parser)
    cleanup_parser.set_defaults(func=_cmd_cleanup)

    reserved_parser = sub.add_parser("is-reserved-pr", help="Report whether a PR carries the reserved batch identity")
    reserved_parser.add_argument("--repo", required=True)
    reserved_parser.add_argument("--pr", required=True, type=int)
    reserved_parser.add_argument("--github-output", default="")
    reserved_parser.set_defaults(func=_cmd_is_reserved_pr)

    gate_parser = sub.add_parser("pr-gate", help="Classify a PR for CI's current-head gate")
    gate_parser.add_argument("--repo", required=True)
    gate_parser.add_argument("--pr", required=True, type=int)
    gate_parser.add_argument("--run-head-sha", required=True)
    gate_parser.add_argument("--github-output", default="")
    gate_parser.set_defaults(func=_cmd_pr_gate)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (BatchPrError, batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_pr: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
