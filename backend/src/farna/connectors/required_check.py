"""Shared vocabulary for the Farna Control required status check.

The stable commit-status context, the verdict states, the enforcement-record
shape, the reason literals, the path validators and the defensive JSON helpers
are shared by every forge connector that publishes and verifies the
``farna-control/verdict`` check: GitHub, Gitea, Forgejo and GitLab. This module
is the single implementation; the connectors import from it rather than keeping
their own copies.

A published status that branch protection does not require blocks nothing, so
the record carries the enforced-versus-advisory distinction and a precise
``reason`` naming why it is not enforced. A protection configuration that
cannot be interpreted is reported as ``state="unknown"`` (reason
``protection_unreadable``), never downgraded to advisory.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

#: The stable commit-status context Farna Control publishes its delivery verdict
#: under, and the exact name a customer adds to a branch-protection rule to make
#: that verdict a REQUIRED status check. Namespaced under ``farna-control/`` so
#: it cannot collide with a CI job's check name. Changing it is a breaking
#: change for every repository that has marked it required.
REQUIRED_CHECK_CONTEXT = "farna-control/verdict"

#: A verdict is binary: the delivery passed or it did not. ``pending`` is not a
#: decision and ``error`` is a transport/plumbing failure, so neither is a
#: verdict and both are rejected by the connectors' write validation.
VERDICT_STATES: frozenset[str] = frozenset({"success", "failure"})

ENFORCEMENT_STATE_ENFORCED = "enforced"
ENFORCEMENT_STATE_ADVISORY = "advisory"
ENFORCEMENT_STATE_UNKNOWN = "unknown"

REASON_REQUIRED = "required"
REASON_NOT_REQUIRED = "not_required"
REASON_STATUS_CHECKS_NOT_REQUIRED = "status_checks_not_required"
REASON_BRANCH_NOT_PROTECTED = "branch_not_protected"
REASON_REQUIRED_BY_APP_ONLY = "required_by_app_only"
REASON_PROTECTION_UNREADABLE = "protection_unreadable"

#: A full Git object id: 40 hex characters (SHA-1) or 64 (SHA-256). The commit
#: status endpoint interpolates the sha into the request path, so only a complete
#: object id is accepted — a short, relative or slash-bearing value could add a
#: path segment and reach a different endpoint.
COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_REPO_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")


def json_object(response: httpx.Response) -> dict[str, Any] | None:
    """Return *response*'s JSON body when it is an object, else ``None``.

    A malformed or non-object body is unreadable configuration (reported as
    ``protection_unreadable``), never a crash and never advisory.
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def json_list(response: httpx.Response) -> list[Any] | None:
    """Return *response*'s JSON body when it is a list, else ``None``."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, list) else None


def optional_string_field(data: Mapping[str, Any], key: str, *, forge: str, resource: str = "commit_status") -> str | None:
    """Return *data[key]* when present and a string, else ``None`` when absent.

    A present key holding a non-string value raises, so a malformed payload is
    rejected before any network call.
    """
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str):
        raise ValueError(f"{forge} {resource} '{key}' must be a string")
    return value


def validate_commit_sha(sha: str, *, forge: str, resource: str) -> str:
    """Validate a full Git object id before it enters a URL path."""
    if COMMIT_SHA_RE.fullmatch(sha) is None:
        raise ValueError(f"{forge} {resource}: 'sha' must be a full 40- or 64-character hex object id: {sha!r}")
    return sha


def validate_owner_repo(repo: str, *, forge: str, resource: str) -> str:
    """Validate an ``owner/name`` repository id before it enters a URL path.

    A repo value is interpolated into ``/repos/{owner_repo}/...``, so anything
    other than exactly two non-empty, non-traversal, safe segments could add
    path segments (``owner/repo/../../x``) and reach a different endpoint.
    """
    if any(char.isspace() for char in repo):
        raise ValueError(f"{forge} {resource}: 'repo' must not contain whitespace: {repo!r}")
    segments = repo.split("/")
    if len(segments) != 2 or any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"{forge} {resource}: 'repo' must be exactly 'owner/name' with no traversal segments: {repo!r}")
    if any(_REPO_SEGMENT_RE.fullmatch(segment) is None for segment in segments):
        raise ValueError(f"{forge} {resource}: 'repo' must be exactly 'owner/name' with safe characters: {repo!r}")
    return repo


def build_enforcement_record(
    *,
    context: str,
    branch: str,
    connector_type: str,
    protected: bool,
    status_checks_required: bool,
    required_contexts: Sequence[str],
    required_checks: Sequence[Mapping[str, Any]] | None = None,
    satisfiable_contexts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build the structured enforced-versus-advisory record for one check.

    The record carries the connector type id (``"github"``, ``"gitea"``,
    ``"forgejo"``, ``"gitlab"``) so a consumer can render forge-accurate copy:

    - ``enforced`` is True only when ``context`` is one a plain commit status
      can satisfy (``satisfiable_contexts``, defaulting to all
      ``required_contexts``);
    - a context that is required but not satisfiable by a plain status is
      reported as ``required_by_app_only``;
    - ``required_checks`` defaults to one ``{"context", "app_id": None}`` entry
      per required context (the Gitea/Forgejo shape — they have no app pin).
    """
    contexts = list(required_contexts)
    checks: list[dict[str, Any]] = [dict(entry) for entry in required_checks] if required_checks is not None else [{"context": name, "app_id": None} for name in contexts]
    satisfiable = contexts if satisfiable_contexts is None else list(satisfiable_contexts)
    enforced = context in satisfiable
    app_pinned = context in contexts and not enforced
    if not protected:
        reason = REASON_BRANCH_NOT_PROTECTED
    elif not status_checks_required:
        reason = REASON_STATUS_CHECKS_NOT_REQUIRED
    elif enforced:
        reason = REASON_REQUIRED
    elif app_pinned:
        reason = REASON_REQUIRED_BY_APP_ONLY
    else:
        reason = REASON_NOT_REQUIRED
    return {
        "context": context,
        "branch": branch,
        "connector_type": connector_type,
        "protected": protected,
        "status_checks_required": status_checks_required,
        "enforced": enforced,
        "state": ENFORCEMENT_STATE_ENFORCED if enforced else ENFORCEMENT_STATE_ADVISORY,
        "required_contexts": contexts,
        "required_checks": checks,
        "reason": reason,
    }


def unreadable_protection_record(context: str, branch: str, *, connector_type: str) -> dict[str, Any]:
    """Build the explicit "config could not be read" record for one check.

    A response whose shape or fields we cannot interpret must never be presented
    as advisory: "advisory" claims the check is genuinely not enforced, whereas
    an unreadable config is unknown. Records ``state="unknown"`` (reason
    ``protection_unreadable``) with ``status_checks_required=None`` so a caller
    can fail closed instead of treating silence as a clean answer.
    """
    return {
        "context": context,
        "branch": branch,
        "connector_type": connector_type,
        "protected": True,
        "status_checks_required": None,
        "enforced": False,
        "state": ENFORCEMENT_STATE_UNKNOWN,
        "required_contexts": [],
        "required_checks": [],
        "reason": REASON_PROTECTION_UNREADABLE,
    }
