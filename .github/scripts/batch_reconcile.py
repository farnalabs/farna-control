#!/usr/bin/env python3
"""Landed batch reconciliation and durable delivery record (FAR-3473).

The temporary batch PR is an integration artefact; the reviewed source PR
revisions and the durable batch manifest are the delivery authority. After a
batch lands this module performs the idempotent, crash-recoverable bookkeeping:

* verifies the landed commit's tree equals the validated batch head's tree
  before recording any delivery for a full landing; a partially landed batch
  reconciles only its landed sources and never claims released sources (a
  build-excluded released source is likewise left open and untouched);
* stores one immutable delivery manifest on the batch in durable state (source
  PRs, reviewed commits, squash commits, validation run and landing commit,
  plus changelog labels and referenced issue/ticket ids; a partial landing
  records only its landed sources);
* closes each source PR whose current head still equals its reviewed revision
  with the ``landed-via-batch`` label and one comment linking the batch PR,
  landing commit and validation run, while leaving a PR with newer source
  commits open and recording only the delivered revision;
* reconciles GitHub closing keywords from the reviewed source PRs (the batch PR
  carries none by construction) and partial-aware Linear ticket closure from
  their FAR ids, closing each target at most once;
* recovers from a crash between the protected merge and this bookkeeping by
  observing the merged batch PR, verifying its landing tree and recording the
  landing before reconciling - so no second merge is ever needed or attempted;
* defers a pre-manifest landed base record that records no batch-PR artefact
  with an explicit ``legacy_unreconcilable`` state marker (never a fabricated
  PR number or delivery evidence) so rollout compatibility does not block every
  merge-train admission, while a current-format landed batch missing its
  required metadata still fails closed.

It is standard-library only (plus ``gh``/``git`` subprocesses) and never merges.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PR_REF_RE = re.compile(r"#(\d+)")
PARTIAL_RE = re.compile(r"\[partial\]", re.IGNORECASE)
FAR_RE = re.compile(r"\bFAR-\d+\b", re.IGNORECASE)
CLOSING_KEYWORD_RE = re.compile(
    r"(?i)\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s+"
    r"(#\d+(?:\s*(?:,|\band\b)\s*#\d+)*)"
)

LANDED_VIA_BATCH_LABEL = "landed-via-batch"
LANDED_VIA_BATCH_LABEL_COLOR = "0e8a16"
TERMINAL_LINEAR_STATES = frozenset({"Done", "Canceled", "Duplicate"})
GIT_TIMEOUT_SECONDS = 120

# GraphQL operations kept as constants so tests can assert the exact contract.
LINEAR_ISSUE_QUERY = """
query($identifier: String!) {
  issue(id: $identifier) {
    id
    identifier
    state { name }
    team { states { nodes { id name } } }
    comments(first: 100) { nodes { body } }
  }
}
"""
LINEAR_UPDATE_STATE_MUTATION = """
mutation($id: String!, $stateId: String!) {
  issueUpdate(id: $id, input: { stateId: $stateId }) { success }
}
"""
LINEAR_COMMENT_MUTATION = """
mutation($issueId: String!, $body: String!) {
  commentCreate(input: { issueId: $issueId, body: $body }) { success }
}
"""


class ReconciliationError(Exception):
    """A delivery reconciliation operation could not be completed safely."""


class ReconciliationBlockedError(ReconciliationError):
    """The landed tree or durable delivery identity failed verification."""


def _load_batch_state() -> Any:
    path = Path(__file__).with_name("batch_state.py")
    loader = SourceFileLoader("batch_state_for_reconcile", str(path))
    spec = spec_from_loader("batch_state_for_reconcile", loader)
    if spec is None:
        raise ReconciliationError("could not build an import spec for batch_state.py")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


batch_state = _load_batch_state()


# ---------------------------------------------------------------------------
# Process and validation helpers
# ---------------------------------------------------------------------------


def _run(argv: Sequence[str], *, cwd: str | Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            cwd=None if cwd is None else str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReconciliationError(f"could not run {argv[0]}: {exc}") from exc


def _run_text(argv: Sequence[str], *, cwd: str | Path | None = None) -> str:
    proc = _run(argv, cwd=cwd)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        message = detail[-1][:500] if detail else ""
        raise ReconciliationError(f"{' '.join(argv[:3])} failed ({proc.returncode}): {message}")
    return proc.stdout.strip()


def _gh(*args: str) -> str:
    return _run_text(["gh", *args])


def _git(repo_root: str | Path, *args: str) -> str:
    return _run_text(["git", *args], cwd=repo_root)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_repo(value: object) -> str:
    if not isinstance(value, str) or REPO_SLUG_RE.fullmatch(value) is None:
        raise ReconciliationError(f"invalid repository slug {value!r}")
    return value


def _validate_remote(value: object) -> str:
    if not isinstance(value, str) or REMOTE_RE.fullmatch(value) is None:
        raise ReconciliationError(f"invalid git remote {value!r}")
    return value


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise ReconciliationError(f"{field} is not a commit SHA: {value!r}")
    return value


def _validate_pr_number(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ReconciliationError(f"{field} must be a positive PR number")
    return value


def _parse_json(text: str, label: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReconciliationError(f"{label} returned invalid JSON: {exc}") from exc


def _parse_json_stream(text: str, label: str) -> list[Any]:
    """Parse one or more concatenated JSON arrays/objects (gh --paginate)."""
    decoder = json.JSONDecoder()
    items: list[Any] = []
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            raise ReconciliationError(f"{label} returned invalid JSON: {exc}") from exc
        if isinstance(value, list):
            items.extend(value)
        else:
            items.append(value)
        index = end
    return items


# ---------------------------------------------------------------------------
# Pure text extraction helpers
# ---------------------------------------------------------------------------


def strip_fenced_code(text: str) -> str:
    """Return *text* with fenced code blocks removed line by line."""
    kept: list[str] = []
    fence_char = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence_char:
            if stripped.startswith(fence_char * 3):
                fence_char = ""
            continue
        if stripped.startswith(("```", "~~~")):
            fence_char = stripped[0]
            continue
        kept.append(line)
    return "\n".join(kept)


def extract_closing_references(text: str) -> list[int]:
    """Return GitHub issue numbers named by closing keywords, deduplicated."""
    cleaned = strip_fenced_code(text)
    seen: set[int] = set()
    numbers: list[int] = []
    for match in CLOSING_KEYWORD_RE.finditer(cleaned):
        for raw in PR_REF_RE.findall(match.group(1)):
            number = int(raw)
            if number not in seen:
                seen.add(number)
                numbers.append(number)
    return numbers


def extract_linear_ids(text: str) -> list[str]:
    """Return FAR ticket ids mentioned in *text*, deduplicated by number order."""
    ids = {match.group(0).upper() for match in FAR_RE.finditer(text)}
    return sorted(ids, key=lambda item: int(item.rsplit("-", 1)[1]))


def is_partial_title(title: str) -> bool:
    return PARTIAL_RE.search(title) is not None


# ---------------------------------------------------------------------------
# Git tree verification
# ---------------------------------------------------------------------------


def _resolve_tree(
    repo_root: str | Path,
    *,
    commit: str,
    remote: str,
    batch_pr: int | None = None,
) -> str:
    proc = _run(["git", "rev-parse", "--verify", f"{commit}^{{tree}}"], cwd=repo_root)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    if batch_pr is not None:
        _git(repo_root, "fetch", "--no-tags", remote, f"refs/pull/{batch_pr}/head")
        fetched = _run(["git", "rev-parse", "--verify", "FETCH_HEAD^{tree}"], cwd=repo_root)
        if fetched.returncode == 0 and fetched.stdout.strip():
            return fetched.stdout.strip()
    raise ReconciliationError(f"could not resolve the tree of commit {commit} locally or from PR #{batch_pr}")


def verify_landed_tree(
    repo_root: str | Path,
    *,
    batch_head: str,
    landing_commit: str,
    batch_pr: int | None,
    remote: str = "origin",
) -> str:
    """Require the landed commit's tree to equal the validated batch tree."""
    batch_head = _validate_sha(batch_head, "batch_head")
    landing_commit = _validate_sha(landing_commit, "landing_commit")
    _git(repo_root, "fetch", "--no-tags", remote, "main")
    batch_tree = _resolve_tree(repo_root, commit=batch_head, remote=remote, batch_pr=batch_pr)
    landing_tree = _resolve_tree(repo_root, commit=landing_commit, remote=remote)
    if batch_tree != landing_tree:
        raise ReconciliationBlockedError(f"landed main tree {landing_tree} does not equal the validated batch tree {batch_tree}")
    return landing_tree


# ---------------------------------------------------------------------------
# GitHub operations (idempotent)
# ---------------------------------------------------------------------------


def _pull_observation(repo: str, number: int, *, require_head: bool = True) -> dict[str, Any]:
    raw = _gh("api", f"repos/{repo}/pulls/{number}")
    data = _parse_json(raw, f"pull request #{number}")
    if not isinstance(data, dict):
        raise ReconciliationError(f"pull request #{number} response is not an object")
    returned = data.get("number")
    if returned != number:
        raise ReconciliationError(f"pull request response number {returned!r} does not match #{number}")
    head = data.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if require_head and (not isinstance(head_sha, str) or not head_sha):
        raise ReconciliationError(f"pull request #{number} is missing head.sha")
    merge_commit = data.get("merge_commit_sha")
    merge_commit_sha = merge_commit if isinstance(merge_commit, str) and merge_commit else None
    state = str(data.get("state") or "").lower()
    merged = bool(data.get("merged")) or bool(data.get("merged_at"))
    if merge_commit_sha and state == "closed":
        merged = True
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "merge_commit_sha": merge_commit_sha,
        "head_sha": str(head_sha) if isinstance(head_sha, str) else "",
        "title": str(data.get("title") or ""),
        "body": str(data.get("body") or ""),
    }


def _issue_labels(repo: str, number: int) -> set[str]:
    raw = _gh("api", "--paginate", f"repos/{repo}/issues/{number}/labels?per_page=100")
    items = _parse_json_stream(raw, f"labels for #{number}")
    names: set[str] = set()
    for item in items:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str):
            names.add(item["name"])
    return names


def _label_defined(repo: str, label: str) -> bool:
    try:
        _gh("api", f"repos/{repo}/labels/{label}")
    except ReconciliationError as exc:
        detail = str(exc).lower()
        if "404" in detail or "not found" in detail:
            return False
        raise ReconciliationError(f"could not check repository label {label!r}: {detail[:300]}") from exc
    return True


def _ensure_repo_label(repo: str, label: str) -> None:
    if _label_defined(repo, label):
        return
    try:
        _gh(
            "api",
            "--method",
            "POST",
            f"repos/{repo}/labels",
            "-f",
            f"name={label}",
            "-f",
            f"color={LANDED_VIA_BATCH_LABEL_COLOR}",
            "-f",
            "description=Delivered by a merge-train batch",
        )
    except ReconciliationError as exc:
        if "already exists" not in str(exc).lower():
            raise ReconciliationError(f"could not create repository label {label!r}: {str(exc)[:300]}") from exc


def _add_label(repo: str, number: int, label: str) -> bool:
    if label in _issue_labels(repo, number):
        return False
    _ensure_repo_label(repo, label)
    _gh("api", "--method", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={label}")
    return True


def _comments(repo: str, number: int) -> list[str]:
    raw = _gh("api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100")
    items = _parse_json_stream(raw, f"comments for #{number}")
    return [str(item.get("body") or "") for item in items if isinstance(item, Mapping)]


def _post_comment(repo: str, number: int, body: str) -> None:
    _gh("api", "--method", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={body}")


def _issue_state(repo: str, number: int) -> str:
    raw = _gh("api", f"repos/{repo}/issues/{number}")
    data = _parse_json(raw, f"issue #{number}")
    if not isinstance(data, dict):
        raise ReconciliationError(f"issue #{number} response is not an object")
    return str(data.get("state") or "").lower()


def _close_issue(repo: str, number: int) -> None:
    _gh("issue", "close", str(number), "--repo", repo)


def _close_pull(repo: str, number: int) -> None:
    _gh("pr", "close", str(number), "--repo", repo)


# ---------------------------------------------------------------------------
# Linear operations (fail-open on API/key failure, idempotent on tickets)
# ---------------------------------------------------------------------------


def _linear_graphql(query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
    api_key = os.environ.get("LINEAR_API_KEY", "")
    if not api_key:
        raise ReconciliationError("LINEAR_API_KEY is not configured")
    payload = json.dumps({"query": query, "variables": dict(variables)}).encode("utf-8")
    request = urllib.request.Request(
        "https://api.linear.app/graphql",
        data=payload,
        headers={"Authorization": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed Linear endpoint
            text = response.read().decode("utf-8")
    except OSError as exc:
        raise ReconciliationError(f"Linear API request failed: {exc}") from exc
    data = _parse_json(text, "Linear API")
    if not isinstance(data, dict):
        raise ReconciliationError("Linear API response is not an object")
    if data.get("errors"):
        raise ReconciliationError(f"Linear API returned errors: {data['errors']!r}")
    result = data.get("data")
    if not isinstance(result, dict):
        raise ReconciliationError("Linear API response has no data object")
    return result


def _linear_comment_marker(batch_id: str, identifier: str) -> str:
    return f"<!-- landed-via-batch:batch={batch_id}:linear={identifier} -->"


def _linear_issue_comments(issue: Mapping[str, Any]) -> list[str]:
    comments = issue.get("comments")
    comment_nodes = comments.get("nodes", []) if isinstance(comments, Mapping) else []
    return [str(node.get("body") or "") for node in comment_nodes if isinstance(node, Mapping)]


def _linear_done_state(issue: Mapping[str, Any], identifier: str) -> str | None:
    team = issue.get("team")
    nodes = team.get("states", {}).get("nodes", []) if isinstance(team, Mapping) else []
    done_state = next(
        (node.get("id") for node in nodes if isinstance(node, Mapping) and node.get("name") == "Done"),
        None,
    )
    if not isinstance(done_state, str) or not done_state:
        print(f"::warning::batch_reconcile: Linear team for {identifier} has no Done state - skipping")
        return None
    return done_state


def _comment_partial_linear_ticket(
    *,
    issue_id: str,
    identifier: str,
    marker: str,
    existing_comments: Sequence[str],
    batch_pr: int | None,
    landing_commit: str,
    validation_run: str,
) -> None:
    if any(marker in body for body in existing_comments):
        return
    body = f"{marker}\nLanded via merge-train batch PR #{batch_pr} (partial slice).\n\nReviewed revision delivered; ticket left open for the remaining scope.\nLanding commit: `{landing_commit}`\nValidation: `{validation_run}`"
    result = _linear_graphql(LINEAR_COMMENT_MUTATION, {"issueId": issue_id, "body": body})
    if not result.get("commentCreate", {}).get("success"):
        raise ReconciliationError(f"Linear comment failed for partial ticket {identifier}")


def _reconcile_linear_ticket(
    *,
    batch_id: str,
    identifier: str,
    partial: bool,
    batch_pr: int | None,
    landing_commit: str,
    validation_run: str,
) -> str:
    """Close (or comment-and-leave-open for partial) one Linear ticket."""
    data = _linear_graphql(LINEAR_ISSUE_QUERY, {"identifier": identifier})
    issue = data.get("issue")
    if not isinstance(issue, Mapping):
        print(f"::warning::batch_reconcile: Linear ticket {identifier} not found - skipping")
        return "missing"
    issue_id = issue.get("id")
    if not isinstance(issue_id, str) or not issue_id:
        raise ReconciliationError(f"Linear ticket {identifier} response has no id")
    state = issue.get("state")
    state_name = str(state.get("name") or "") if isinstance(state, Mapping) else ""
    if state_name in TERMINAL_LINEAR_STATES:
        return "already-closed"
    marker = _linear_comment_marker(batch_id, identifier)
    if partial:
        _comment_partial_linear_ticket(
            issue_id=issue_id,
            identifier=identifier,
            marker=marker,
            existing_comments=_linear_issue_comments(issue),
            batch_pr=batch_pr,
            landing_commit=landing_commit,
            validation_run=validation_run,
        )
        return "partial-left-open"
    done_state = _linear_done_state(issue, identifier)
    if done_state is None:
        return "no-done-state"
    result = _linear_graphql(LINEAR_UPDATE_STATE_MUTATION, {"id": issue_id, "stateId": done_state})
    if not result.get("issueUpdate", {}).get("success"):
        raise ReconciliationError(f"Linear state update failed for {identifier}")
    return "closed"


# ---------------------------------------------------------------------------
# Delivery reconciliation
# ---------------------------------------------------------------------------


def _batch_artefacts(manifest: Mapping[str, Any], batch_id: str) -> list[Mapping[str, Any]]:
    return [artefact for artefact in manifest["artefacts"].values() if isinstance(artefact, Mapping) and artefact.get("batch_id") == batch_id]


def _batch_pr_number(manifest: Mapping[str, Any], batch_id: str) -> int | None:
    artefacts = _batch_artefacts(manifest, batch_id)
    if not artefacts:
        return None
    if len(artefacts) > 1:
        raise ReconciliationError(f"batch {batch_id!r} has multiple recorded artefacts; refusing ambiguous batch PR identity")
    return int(artefacts[0]["number"])


def _is_legacy_unreconcilable_base(batch: Mapping[str, Any]) -> bool:
    """True for a pre-manifest landed base record with no batch-PR metadata.

    A FAR-3472 promotion always records an authority transfer bound to the batch
    head before landing, and a current-format batch has a recorded batch-PR
    artefact. With no recorded batch-PR artefact, absence of the authority
    transfer marks a record written before the batch-artefact/delivery schema
    existed (an approval alone is not a format marker: pre-FAR-3472 landings
    could already record an approver). A current-format batch that lost its
    required artefact still carries the authority transfer, so it keeps failing
    closed rather than being misclassified as legacy.
    """
    if batch["status"] not in batch_state.DELIVERY_BATCH_STATUSES:
        return False
    if batch.get("delivery") is not None:
        return False
    return batch.get("authority_transfer") is None


def _legacy_unreconcilable_reason(batch_id: str, batch: Mapping[str, Any]) -> str:
    return (
        f"legacy_unreconcilable: batch {batch_id!r} ({batch['status']}) predates the batch-artefact/delivery manifest and records no batch PR metadata (landing_commit={batch.get('landing_commit')}, batch_head={batch.get('batch_head')}); delivery reconciliation deferred without fabricating evidence"
    )[: batch_state.MAX_REASON_LENGTH]


def _deferred_report(
    *,
    batch_id: str,
    batch: Mapping[str, Any],
    deferral: Mapping[str, Any],
    deferred_recorded: bool,
) -> dict[str, Any]:
    return {
        "batch_id": batch_id,
        "batch_pr_number": None,
        "landing_commit": batch.get("landing_commit"),
        "validation_run": "",
        "closed_source_prs": [],
        "preserved_source_prs": [],
        "closed_github_issues": [],
        "partial_github_issues": [],
        "closed_linear_tickets": [],
        "partial_linear_tickets": [],
        "changelog_labels": [],
        "delivery_recorded": False,
        "delivery": None,
        "skipped": True,
        "skip_reason": deferral["status"],
        "reason": deferral["reason"],
        "deferred_at": deferral["recorded_at"],
        "deferred_recorded": deferred_recorded,
    }


def _deferred_batches_summary(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for batch_id in sorted(manifest["batches"]):
        batch = manifest["batches"][batch_id]
        deferral = batch.get("delivery_deferral")
        if not isinstance(deferral, Mapping):
            continue
        summary.append(
            {
                "batch_id": batch_id,
                "landing_commit": batch.get("landing_commit"),
                "skip_reason": deferral["status"],
                "reason": deferral["reason"],
                "deferred_at": deferral["recorded_at"],
            }
        )
    return summary


def _validation_run(batch: Mapping[str, Any], override: str) -> str:
    attempts = batch.get("validation_attempts") or []
    if isinstance(attempts, Sequence) and attempts:
        last = attempts[-1]
        if isinstance(last, Mapping) and isinstance(last.get("attempt_key"), str) and last["attempt_key"]:
            return str(last["attempt_key"])
    if override:
        return override
    raise ReconciliationError("cannot record delivery without a validation run")


def _source_pr_comment(
    *,
    repo: str,
    batch_id: str,
    source_number: int,
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
    reviewed_commit: str,
    squash_commit: str | None,
) -> str:
    marker = f"<!-- landed-via-batch:batch={batch_id}:source={source_number} -->"
    squash_line = f"- Squash commit: `{squash_commit}`\n" if squash_commit else ""
    validation_match = re.fullmatch(r"run-(\d+)-attempt-(\d+)", validation_run)
    validation_label = f"[validation run {validation_run}](https://github.com/{repo}/actions/runs/{validation_match.group(1)})" if validation_match else f"validation `{validation_run}`"
    return (
        f"{marker}\n"
        f"Delivered via merge-train batch PR #{batch_pr} (https://github.com/{repo}/pull/{batch_pr}).\n\n"
        f"- Reviewed commit: `{reviewed_commit}`\n"
        f"{squash_line}"
        f"- Landing commit: `{landing_commit}` (https://github.com/{repo}/commit/{landing_commit})\n"
        f"- {validation_label}\n\n"
        "This source PR is being closed as delivered by the batch. Any newer source "
        "commits pushed after review are not part of this delivery."
    )


def _record_partial_issue(
    issue_number: int,
    partial: bool,
    issue_numbers: list[int],
    issue_partial: dict[int, bool],
) -> None:
    if issue_number not in issue_partial:
        issue_numbers.append(issue_number)
        issue_partial[issue_number] = True
    issue_partial[issue_number] = issue_partial[issue_number] and partial


def _record_partial_linear(
    identifier: str,
    partial: bool,
    linear_ids: list[str],
    linear_partial: dict[str, bool],
) -> None:
    if identifier not in linear_partial:
        linear_ids.append(identifier)
        linear_partial[identifier] = True
    linear_partial[identifier] = linear_partial[identifier] and partial


def _deliver_source_pr(
    *,
    repo: str,
    batch_id: str,
    number: int,
    pull: Mapping[str, Any],
    reviewed: str,
    squash: object,
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
) -> str:
    if pull["head_sha"] != reviewed:
        return str(batch_state.DELIVERY_NEWER_WORK_PRESERVED)
    _add_label(repo, number, LANDED_VIA_BATCH_LABEL)
    marker_prefix = f"<!-- landed-via-batch:batch={batch_id}:source="
    comments = _comments(repo, number)
    if not any(marker_prefix in comment for comment in comments):
        _post_comment(
            repo,
            number,
            _source_pr_comment(
                repo=repo,
                batch_id=batch_id,
                source_number=number,
                batch_pr=batch_pr,
                landing_commit=landing_commit,
                validation_run=validation_run,
                reviewed_commit=reviewed,
                squash_commit=squash if isinstance(squash, str) else None,
            ),
        )
    if pull["state"] == "open":
        _close_pull(repo, number)
    return str(batch_state.DELIVERY_DELIVERED)


def _reconcile_single_source(
    *,
    repo: str,
    batch_id: str,
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
    source: Mapping[str, Any],
    changelog_labels: set[str],
    issue_numbers: list[int],
    issue_partial: dict[int, bool],
    linear_ids: list[str],
    linear_partial: dict[str, bool],
) -> dict[str, Any]:
    number = int(source["number"])
    reviewed = str(source["head_sha"])
    squash = source["squash_commit"]
    pull = _pull_observation(repo, number)
    labels = _issue_labels(repo, number)
    title = pull["title"]
    body = pull["body"]
    partial = is_partial_title(title)
    for label in labels:
        if label.startswith("changelog:"):
            changelog_labels.add(label)
    for issue_number in extract_closing_references(f"{title}\n{body}"):
        _record_partial_issue(issue_number, partial, issue_numbers, issue_partial)
    for identifier in extract_linear_ids(title):
        _record_partial_linear(identifier, partial, linear_ids, linear_partial)
    status = _deliver_source_pr(
        repo=repo,
        batch_id=batch_id,
        number=number,
        pull=pull,
        reviewed=reviewed,
        squash=squash,
        batch_pr=batch_pr,
        landing_commit=landing_commit,
        validation_run=validation_run,
    )
    return {
        "number": number,
        "reviewed_commit": reviewed,
        "squash_commit": squash,
        "delivered_revision": reviewed,
        "status": status,
    }


def _landed_sources(batch: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [source for source in batch["sources"] if source["state"] == batch_state.SOURCE_LANDED]


def _reconcile_sources(
    *,
    repo: str,
    batch_id: str,
    batch: Mapping[str, Any],
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
) -> tuple[list[dict[str, Any]], dict[int, bool], dict[str, bool], set[str], list[int], list[str]]:
    issue_partial: dict[int, bool] = {}
    linear_partial: dict[str, bool] = {}
    changelog_labels: set[str] = set()
    issue_numbers: list[int] = []
    linear_ids: list[str] = []
    source_results = [
        _reconcile_single_source(
            repo=repo,
            batch_id=batch_id,
            batch_pr=batch_pr,
            landing_commit=landing_commit,
            validation_run=validation_run,
            source=source,
            changelog_labels=changelog_labels,
            issue_numbers=issue_numbers,
            issue_partial=issue_partial,
            linear_ids=linear_ids,
            linear_partial=linear_partial,
        )
        for source in _landed_sources(batch)
    ]
    return source_results, issue_partial, linear_partial, changelog_labels, issue_numbers, linear_ids


def _reconcile_github_issues(
    *,
    repo: str,
    batch_id: str,
    batch_pr: int,
    issue_partial: Mapping[int, bool],
    landing_commit: str,
    validation_run: str,
) -> tuple[list[int], list[int]]:
    closed: list[int] = []
    left_open: list[int] = []
    for issue_number in sorted(issue_partial):
        state = _issue_state(repo, issue_number)
        if state == "closed":
            continue
        partial = issue_partial[issue_number]
        if partial:
            marker = f"<!-- landed-via-batch:batch={batch_id}:issue={issue_number}:partial -->"
            comments = _comments(repo, issue_number)
            if not any(marker in comment for comment in comments):
                _post_comment(
                    repo,
                    issue_number,
                    (f"{marker}\nLanded via merge-train batch PR #{batch_pr} (https://github.com/{repo}/pull/{batch_pr}) (partial slice).\n\nReferenced by a source PR marked [partial]; issue left open.\nLanding commit: `{landing_commit}`\nValidation: `{validation_run}`"),
                )
            left_open.append(issue_number)
            continue
        marker = f"<!-- landed-via-batch:batch={batch_id}:issue={issue_number} -->"
        comments = _comments(repo, issue_number)
        if not any(marker in comment for comment in comments):
            _post_comment(
                repo,
                issue_number,
                (f"{marker}\nClosed by merge-train batch PR #{batch_pr} (https://github.com/{repo}/pull/{batch_pr}) via reviewed source PR closing keywords.\n\nLanding commit: `{landing_commit}`\nValidation: `{validation_run}`"),
            )
        _close_issue(repo, issue_number)
        closed.append(issue_number)
    return closed, left_open


def _reconcile_linear_ticket_with_warning(
    *,
    batch_id: str,
    identifier: str,
    partial: bool,
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
) -> str | None:
    try:
        return _reconcile_linear_ticket(
            batch_id=batch_id,
            identifier=identifier,
            partial=partial,
            batch_pr=batch_pr,
            landing_commit=landing_commit,
            validation_run=validation_run,
        )
    except ReconciliationError as exc:
        print(f"::warning::batch_reconcile: Linear reconciliation failed for {identifier}: {exc} (fail-open)")
        return None


def _reconcile_linear_ids(
    *,
    batch_id: str,
    linear_partial: Mapping[str, bool],
    batch_pr: int,
    landing_commit: str,
    validation_run: str,
) -> tuple[list[str], list[str]]:
    closed: list[str] = []
    left_open: list[str] = []
    if not os.environ.get("LINEAR_API_KEY"):
        if linear_partial:
            print("::warning::batch_reconcile: LINEAR_API_KEY not configured - skipping Linear closure (fail-open)")
        left_open = [identifier for identifier, partial in sorted(linear_partial.items()) if partial]
        return closed, left_open
    for identifier in sorted(linear_partial, key=lambda item: int(item.rsplit("-", 1)[1])):
        partial = linear_partial[identifier]
        outcome = _reconcile_linear_ticket_with_warning(
            batch_id=batch_id,
            identifier=identifier,
            partial=partial,
            batch_pr=batch_pr,
            landing_commit=landing_commit,
            validation_run=validation_run,
        )
        if outcome is None:
            if partial:
                left_open.append(identifier)
        elif outcome in {"closed", "already-closed"}:
            closed.append(identifier)
        elif outcome == "partial-left-open":
            left_open.append(identifier)
    return closed, left_open


def _build_delivery(
    *,
    batch: Mapping[str, Any],
    batch_pr: int,
    source_results: Sequence[Mapping[str, Any]],
    validation_run: str,
    changelog_labels: Sequence[str],
    issue_numbers: Sequence[int],
    linear_ids: Sequence[str],
) -> dict[str, Any]:
    landed_sources = _landed_sources(batch)
    return {
        "batch_pr_number": batch_pr,
        "source_prs": [dict(result) for result in source_results],
        "reviewed_commits": [source["head_sha"] for source in landed_sources],
        "squash_commits": [source["squash_commit"] for source in landed_sources],
        "validation_run": validation_run,
        "landing_commit": batch["landing_commit"],
        "reconciled_at": _now_iso(),
        "changelog_labels": sorted(set(changelog_labels)),
        "github_issue_references": sorted({int(number) for number in issue_numbers}),
        "linear_ticket_ids": sorted({str(identifier).upper() for identifier in linear_ids}, key=lambda item: int(item.rsplit("-", 1)[1])),
    }


def _apply_transition(
    *,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path,
    remote: str,
    state_branch: str,
    path_in_branch: str,
    operation: Any,
    message: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    manifest, result, new_ref = batch_state.apply_state_transition(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=message,
    )
    return cast(dict[str, Any], manifest), cast(dict[str, Any], result), str(new_ref)


def _detect_crash_landed(
    *,
    repo: str,
    repo_root: str | Path,
    remote: str,
    state_path: str | Path,
    ref_path: str | Path,
    state_branch: str,
    path_in_branch: str,
    manifest: dict[str, Any],
    batch_ids: Sequence[str],
    batch_pr_override: int | None,
) -> tuple[dict[str, Any], str, bool]:
    """Record landing for an unresolved batch whose batch PR already merged."""
    changed = False
    new_ref = ""
    for batch_id in batch_ids:
        batch = manifest["batches"].get(batch_id)
        if batch is None or batch["status"] not in batch_state.UNRESOLVED_BATCH_STATUSES:
            continue
        batch_pr = batch_pr_override if len(batch_ids) == 1 and batch_pr_override is not None else _batch_pr_number(manifest, batch_id)
        if batch_pr is None:
            continue
        pull = _pull_observation(repo, batch_pr, require_head=False)
        if not pull["merged"] or not pull["merge_commit_sha"]:
            continue
        batch_head = batch.get("batch_head")
        if not isinstance(batch_head, str):
            raise ReconciliationBlockedError(f"batch {batch_id!r} merged without a recorded combined batch head")
        landing_commit = _validate_sha(pull["merge_commit_sha"], f"batch PR #{batch_pr} merge_commit_sha")
        verify_landed_tree(
            repo_root,
            batch_head=batch_head,
            landing_commit=landing_commit,
            batch_pr=batch_pr,
            remote=remote,
        )

        def land(working: dict[str, Any], target: str = batch_id, landing: str = landing_commit) -> dict[str, Any]:
            result: Any = batch_state.record_landing(working, target, landing_commit=landing)
            return cast(dict[str, Any], result)

        manifest, result, new_ref = _apply_transition(
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo_root,
            remote=remote,
            state_branch=state_branch,
            path_in_branch=path_in_branch,
            operation=land,
            message=f"batch_state: reconcile crashed merge landing for {batch_id}",
        )
        changed = changed or bool(result.get("changed"))
    return manifest, new_ref, changed


def _reconcile_landed_batch(
    *,
    repo: str,
    repo_root: str | Path,
    remote: str,
    state_path: str | Path,
    ref_path: str | Path,
    state_branch: str,
    path_in_branch: str,
    manifest: dict[str, Any],
    batch_id: str,
    batch_pr_override: int | None,
    validation_run_override: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    batch = manifest["batches"].get(batch_id)
    if batch is None:
        raise ReconciliationError(f"unknown batch {batch_id!r}")
    status = batch["status"]
    if status not in batch_state.DELIVERY_BATCH_STATUSES:
        raise ReconciliationError(f"batch {batch_id!r} is not landed (status {status!r}); refusing delivery reconciliation")
    batch_pr = batch_pr_override if batch_pr_override is not None else _batch_pr_number(manifest, batch_id)
    deferral = batch.get("delivery_deferral")
    if deferral is not None:
        if batch_pr is not None:
            raise ReconciliationError(f"batch {batch_id!r} carries a recorded {deferral['status']} delivery deferral but now records batch PR metadata; refusing contradictory state")
        current_ref = batch_state.read_state_ref(ref_path) or ""
        return manifest, _deferred_report(batch_id=batch_id, batch=batch, deferral=deferral, deferred_recorded=False), current_ref
    if batch_pr is None and _is_legacy_unreconcilable_base(batch):
        reason = _legacy_unreconcilable_reason(batch_id, batch)
        recorded_at = _now_iso()

        def defer(working: dict[str, Any]) -> dict[str, Any]:
            result: Any = batch_state.record_delivery_deferral(
                working,
                batch_id,
                status=batch_state.LEGACY_UNRECONCILABLE,
                reason=reason,
                recorded_at=recorded_at,
            )
            return cast(dict[str, Any], result)

        manifest, defer_result, new_ref = _apply_transition(
            state_path=state_path,
            ref_path=ref_path,
            repo_root=repo_root,
            remote=remote,
            state_branch=state_branch,
            path_in_branch=path_in_branch,
            operation=defer,
            message=f"batch_state: defer legacy delivery reconciliation for {batch_id}",
        )
        stored = manifest["batches"][batch_id]["delivery_deferral"]
        report = _deferred_report(
            batch_id=batch_id,
            batch=manifest["batches"][batch_id],
            deferral=stored,
            deferred_recorded=bool(defer_result.get("changed")),
        )
        return manifest, report, new_ref
    if batch_pr is None:
        raise ReconciliationError(f"batch {batch_id!r} has no recorded batch PR number")
    batch_head = batch.get("batch_head")
    landing_commit = batch.get("landing_commit")
    if not isinstance(batch_head, str) or not isinstance(landing_commit, str):
        raise ReconciliationError(f"batch {batch_id!r} is missing batch_head or landing_commit")
    if status == batch_state.BATCH_LANDED:
        verify_landed_tree(
            repo_root,
            batch_head=batch_head,
            landing_commit=landing_commit,
            batch_pr=batch_pr,
            remote=remote,
        )
    # A partially landed batch has no single combined batch commit on main: its
    # durable state already records which source revisions landed, and only
    # those landed sources are reconciled and recorded below.
    validation_run = _validation_run(batch, validation_run_override)
    source_results, issue_partial, linear_partial, changelog_labels, issue_numbers, linear_ids = _reconcile_sources(
        repo=repo,
        batch_id=batch_id,
        batch=batch,
        batch_pr=batch_pr,
        landing_commit=landing_commit,
        validation_run=validation_run,
    )
    closed_issues, partial_issues = _reconcile_github_issues(
        repo=repo,
        batch_id=batch_id,
        batch_pr=batch_pr,
        issue_partial=issue_partial,
        landing_commit=landing_commit,
        validation_run=validation_run,
    )
    closed_linear, partial_linear = _reconcile_linear_ids(
        batch_id=batch_id,
        linear_partial=linear_partial,
        batch_pr=batch_pr,
        landing_commit=landing_commit,
        validation_run=validation_run,
    )
    delivery = _build_delivery(
        batch=batch,
        batch_pr=batch_pr,
        source_results=source_results,
        validation_run=validation_run,
        changelog_labels=sorted(changelog_labels),
        issue_numbers=issue_numbers,
        linear_ids=linear_ids,
    )

    def record(working: dict[str, Any]) -> dict[str, Any]:
        result: Any = batch_state.record_delivery(working, batch_id, delivery)
        return cast(dict[str, Any], result)

    manifest, record_result, new_ref = _apply_transition(
        state_path=state_path,
        ref_path=ref_path,
        repo_root=repo_root,
        remote=remote,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        operation=record,
        message=f"batch_state: record durable delivery manifest for {batch_id}",
    )
    closed_prs = [item["number"] for item in source_results if item["status"] == batch_state.DELIVERY_DELIVERED]
    preserved_prs = [item["number"] for item in source_results if item["status"] == batch_state.DELIVERY_NEWER_WORK_PRESERVED]
    report = {
        "batch_id": batch_id,
        "batch_pr_number": batch_pr,
        "landing_commit": landing_commit,
        "validation_run": validation_run,
        "closed_source_prs": closed_prs,
        "preserved_source_prs": preserved_prs,
        "closed_github_issues": closed_issues,
        "partial_github_issues": partial_issues,
        "closed_linear_tickets": closed_linear,
        "partial_linear_tickets": partial_linear,
        "changelog_labels": delivery["changelog_labels"],
        "delivery_recorded": bool(record_result.get("changed")),
        "delivery": record_result.get("delivery", delivery),
    }
    return manifest, report, new_ref


def _candidate_batch_ids(manifest: Mapping[str, Any], batch_id: str | None) -> list[str]:
    if batch_id is None:
        return sorted(manifest["batches"])
    if batch_id not in manifest["batches"]:
        raise ReconciliationError(f"unknown batch {batch_id!r}")
    return [batch_id]


def _target_batch_ids(
    manifest: Mapping[str, Any],
    batch_id: str | None,
    candidate_ids: Sequence[str],
) -> list[str]:
    if batch_id is not None:
        # Explicit reconciliation validates the status in
        # _reconcile_landed_batch, so an unlanded batch raises instead of
        # silently succeeding with no work done.
        return [batch_id]
    deliverable = batch_state.DELIVERY_BATCH_STATUSES
    return [candidate for candidate in candidate_ids if manifest["batches"][candidate]["status"] in deliverable and manifest["batches"][candidate].get("delivery") is None and manifest["batches"][candidate].get("delivery_deferral") is None]


def reconcile(
    *,
    repo: str,
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path = ".",
    remote: str = "origin",
    state_branch: str = batch_state.STATE_BRANCH_NAME,
    path_in_branch: str = batch_state.STATE_BRANCH_FILE,
    batch_id: str | None = None,
    batch_pr_number: int | None = None,
    validation_run: str = "",
) -> dict[str, Any]:
    """Reconcile landed batches (all missing deliveries, or one explicit batch)."""
    repo = _validate_repo(repo)
    remote = _validate_remote(remote)
    if batch_id is not None:
        batch_id = batch_state._validate_batch_id(batch_id, "batch_id")
    if batch_pr_number is not None:
        batch_pr_number = _validate_pr_number(batch_pr_number, "batch_pr_number")
    root = Path(repo_root).resolve()
    manifest, loaded_ref = batch_state.load_or_fetch_state(
        state_path,
        ref_path,
        repo_root=root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
    )
    manifest = cast(dict[str, Any], manifest)
    new_ref = str(loaded_ref)
    candidate_ids = _candidate_batch_ids(manifest, batch_id)
    manifest, detected_ref, detection_changed = _detect_crash_landed(
        repo=repo,
        repo_root=root,
        remote=remote,
        state_path=state_path,
        ref_path=ref_path,
        state_branch=state_branch,
        path_in_branch=path_in_branch,
        manifest=manifest,
        batch_ids=candidate_ids,
        batch_pr_override=batch_pr_number,
    )
    if detected_ref:
        new_ref = detected_ref
    target_ids = _target_batch_ids(manifest, batch_id, candidate_ids)
    reports: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    changed = detection_changed
    for target in target_ids:
        manifest, report, reconciled_ref = _reconcile_landed_batch(
            repo=repo,
            repo_root=root,
            remote=remote,
            state_path=state_path,
            ref_path=ref_path,
            state_branch=state_branch,
            path_in_branch=path_in_branch,
            manifest=manifest,
            batch_id=target,
            batch_pr_override=batch_pr_number if batch_id is not None else None,
            validation_run_override=validation_run,
        )
        new_ref = reconciled_ref
        if report.get("skipped"):
            changed = changed or bool(report.get("deferred_recorded"))
            skipped.append(report)
        else:
            changed = changed or bool(report["delivery_recorded"])
            reports.append(report)
    return {
        "reconciled_batches": reports,
        "skipped_batches": skipped,
        "deferred_batches": _deferred_batches_summary(manifest),
        "changed": changed,
        "state_ref": new_ref,
    }


# ---------------------------------------------------------------------------
# Reporting / CLI
# ---------------------------------------------------------------------------


def _format_report_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "### Merge-train delivery reconciliation",
        "",
        f"- Batch: `{report['batch_id']}` (PR #{report['batch_pr_number']})",
        f"- Landing commit: `{report['landing_commit']}`",
        f"- Validation: `{report['validation_run']}`",
        f"- Source PRs delivered: {', '.join(f'#{number}' for number in report['closed_source_prs']) or 'none'}",
        f"- Source PRs preserved with newer work: {', '.join(f'#{number}' for number in report['preserved_source_prs']) or 'none'}",
        f"- GitHub issues closed: {', '.join(f'#{number}' for number in report['closed_github_issues']) or 'none'}",
        f"- GitHub issues left open (partial): {', '.join(f'#{number}' for number in report['partial_github_issues']) or 'none'}",
        f"- Linear tickets closed: {', '.join(report['closed_linear_tickets']) or 'none'}",
        f"- Linear tickets left open (partial): {', '.join(report['partial_linear_tickets']) or 'none'}",
        f"- Changelog labels: {', '.join(report['changelog_labels']) or 'none'}",
        "",
    ]
    return "\n".join(lines)


def _format_deferred_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "### Merge-train delivery reconciliation deferred",
        "",
        f"- Batch: `{report['batch_id']}`",
        f"- Status: `{report['skip_reason']}`",
        f"- Landing commit: `{report['landing_commit']}`",
        f"- Reason: {report['reason']}",
        "",
    ]
    return "\n".join(lines)


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _write_report_file(path: str, report: Mapping[str, Any]) -> None:
    if not path:
        return
    Path(path).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _append_step_summary(report: Mapping[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write(_format_report_markdown(report) + "\n")


def _append_deferred_step_summary(report: Mapping[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write(_format_deferred_markdown(report) + "\n")


def _cmd_reconcile(args: argparse.Namespace) -> int:
    result = reconcile(
        repo=args.repo,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.branch,
        path_in_branch=args.path_in_branch,
        batch_id=args.batch_id,
        batch_pr_number=args.batch_pr,
        validation_run=args.validation_run,
    )
    reports = result["reconciled_batches"]
    skipped = result["skipped_batches"]
    deferred = result["deferred_batches"]
    for report in reports:
        print(
            "batch_reconcile: batch={batch_id} batch_pr={batch_pr_number} closed_sources={closed} preserved_sources={preserved} closed_issues={issues} closed_linear={linear} recorded={recorded}".format(
                batch_id=report["batch_id"],
                batch_pr_number=report["batch_pr_number"],
                closed=",".join(str(number) for number in report["closed_source_prs"]) or "none",
                preserved=",".join(str(number) for number in report["preserved_source_prs"]) or "none",
                issues=",".join(str(number) for number in report["closed_github_issues"]) or "none",
                linear=",".join(report["closed_linear_tickets"]) or "none",
                recorded=report["delivery_recorded"],
            )
        )
        _append_step_summary(report)
    for report in skipped:
        print(
            "batch_reconcile: batch={batch_id} skipped={skip_reason} recorded={recorded} reason={reason}".format(
                batch_id=report["batch_id"],
                skip_reason=report["skip_reason"],
                recorded=report["deferred_recorded"],
                reason=report["reason"],
            )
        )
        _append_deferred_step_summary(report)
    _write_report_file(args.report_file, result)
    _write_github_output(
        args.github_output,
        [
            ("reconciled_batches", ",".join(str(report["batch_id"]) for report in reports)),
            ("reconciled_count", str(len(reports))),
            ("skipped_batches", ",".join(str(report["batch_id"]) for report in skipped)),
            ("skipped_count", str(len(skipped))),
            ("deferred_batches", ",".join(str(item["batch_id"]) for item in deferred)),
            ("deferred_count", str(len(deferred))),
            ("changed", "true" if result["changed"] else "false"),
            ("state_ref", str(result["state_ref"])),
            (
                "closed_source_prs",
                ",".join(str(number) for report in reports for number in report["closed_source_prs"]),
            ),
        ],
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Reconcile landed merge-train batch deliveries (FAR-3473)")
    sub = parser.add_subparsers(dest="command", required=True)
    reconcile_parser = sub.add_parser("reconcile", help="Verify landed trees and reconcile durable delivery records")
    reconcile_parser.add_argument("--state", required=True, help="local durable state file path")
    reconcile_parser.add_argument("--ref-file", required=True, help="sidecar file holding the observed state-branch ref SHA")
    reconcile_parser.add_argument("--repo-root", default=".")
    reconcile_parser.add_argument("--remote", default="origin")
    reconcile_parser.add_argument("--branch", default=batch_state.STATE_BRANCH_NAME)
    reconcile_parser.add_argument("--path-in-branch", default=batch_state.STATE_BRANCH_FILE)
    reconcile_parser.add_argument("--repo", required=True, help="GitHub repository slug owner/name")
    reconcile_parser.add_argument("--batch-id", default=None, help="reconcile one batch (default: all landed batches missing delivery)")
    reconcile_parser.add_argument("--batch-pr", type=int, default=None, help="override the recorded batch PR number")
    reconcile_parser.add_argument("--validation-run", default="", help="fallback validation run id when durable state records none")
    reconcile_parser.add_argument("--report-file", default="", help="write the JSON delivery reconciliation report here")
    reconcile_parser.add_argument("--github-output", default="")
    reconcile_parser.set_defaults(func=_cmd_reconcile)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ReconciliationError, batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_reconcile: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
