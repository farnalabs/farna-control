"""GitHubConnector — async GitHub API connector."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, NoReturn, cast
from urllib.parse import parse_qs, quote, urlparse

import httpx

from farna.connectors._egress import egress_ssl_context
from farna.connectors._retry_headers import (
    MAX_DELAY,
    MAX_RETRIES,
    RETRYABLE_STATUSES,
    backoff_delay,
    extract_rate_limit_metadata,
    format_rate_limit_detail,
    parse_rate_limit_reset,
    parse_retry_after,
    should_retry_status,
)
from farna.connectors._safe_int import safe_int as _safe_int
from farna.connectors._safe_page import bounded_page
from farna.connectors.base import (
    CompensationContext,
    CompensationOperation,
    CompensationOutcome,
    CompensationResult,
    ConnectorBase,
    ConnectorPayload,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
    health_check_failure,
    validate_code_source_number,
    validate_code_source_ref,
)
from farna.connectors.credential_issuance import (
    AGENT_IDENTITY_HEADER,
    AGENT_IDENTITY_TRAILER,
    CREDENTIAL_CLASS_SHORT_LIVED,
    CREDENTIAL_CLASS_STATIC,
    AgentIdentity,
    ConnectorCredentialRequest,
    ConnectorCredentialScopeError,
    IssuedConnectorCredential,
)
from farna.connectors.github.app_auth import (
    GitHubAppCredentials,
    derive_github_installation_scope,
    parse_installation_token_response,
)
from farna.connectors.required_check import (
    COMMIT_SHA_RE,
    REQUIRED_CHECK_CONTEXT,
    VERDICT_STATES,
    build_enforcement_record,
    unreadable_protection_record,
    validate_commit_sha,
    validate_owner_repo,
)
from farna.connectors.rest.injected_transport import injected_transport_client
from farna.connectors.security import CredentialRedactor, redacting
from farna.core.ssrf import pinned_async_client_sync

#: Default GitHub API base (github.com). Public so callers that need "the
#: default" outside a connector instance — the connector-hub pass-through and
#: the API's credential-verification warning (FAR-1762) — spell it once.
DEFAULT_BASE_URL = "https://api.github.com"
_API_VERSION = "2022-11-28"
_API_VERSION_HEADER = "X-GitHub-Api-Version"
_GITHUB_ACCEPT = "application/vnd.github+json"


def _cursor_page(cursor: str | None) -> int | None:
    if not cursor:
        return None
    if cursor.isdigit():
        return int(cursor)
    page_values = parse_qs(urlparse(cursor).query).get("page")
    if page_values and page_values[0].isdigit():
        return int(page_values[0])
    return None


def _search_total(body: dict[str, Any]) -> int | None:
    """Extract GitHub Search's ``total_count`` as a safe int.

    Guards against non-finite floats (``inf``/``nan``) which otherwise poison
    aggregation — Python's json parser produces ``inf`` for overflowing
    literals such as ``1e999``, so a corrupt or hostile response must not be
    able to poison the reported total. A missing ``total_count`` keeps the
    historical ``None`` behaviour.
    """
    raw = body.get("total_count")
    if raw is None:
        return None
    return _safe_int(raw)


REQUIRED_SCOPES = frozenset({"repo", "read:org"})

# PRD §7.11 minimum permissions for fine-grained PATs. Fine-grained PATs use a
# different permission system from classic PAT scopes — GitHub prefixes them with
# ``github_pat_`` and never returns the classic ``X-OAuth-Scopes`` header for them.
REQUIRED_FINE_GRAINED_PERMISSIONS = frozenset({"contents:read", "contents:write", "pull_requests:write"})

_FINE_GRAINED_PAT_PREFIX = "github_pat_"


def is_fine_grained_pat(token: str) -> bool:
    """True when *token* is a fine-grained personal access token.

    GitHub prefixes fine-grained PATs with ``github_pat_`` (classic PATs use
    ``ghp_``). Fine-grained PATs grant per-repository *permissions* instead of
    classic OAuth *scopes*, so they must never be verified against the classic
    ``X-OAuth-Scopes`` header — GitHub does not return it for them.
    """
    return token.startswith(_FINE_GRAINED_PAT_PREFIX)


_COMMIT_FILES_RESPONSE_CAP = 3000
_PINNED_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Actions accepted by the batch commit resource (write("commit") / write("files"))
_COMMIT_ACTIONS = frozenset({"create", "update", "delete", "move"})

# Review events accepted by the PR review resource (write("pr_review"))
_REVIEW_EVENTS = frozenset({"APPROVE", "REQUEST_CHANGES", "COMMENT"})

# ``REQUIRED_CHECK_CONTEXT`` is imported from the shared required-check module;
# it stays re-exported here for callers that import it from
# ``farna.connectors.github``. Documented in
# ``docs/github-required-status-check.md``: changing it is a breaking change for
# every repository that has marked it required (the branch block silently stops
# matching), so treat it as a contract, not an implementation detail.
_VERDICT_STATES = VERDICT_STATES

# Marker GitHub returns in a 404 body when a branch exists but carries no
# protection rule (``{"message": "Branch not protected"}``). Distinct from a
# genuinely missing repo/branch, which must surface as an error.
_BRANCH_NOT_PROTECTED_MARKER = "branch not protected"

# Alias for the shared pattern used by ``_validate_git_ref``.
_COMMIT_SHA_RE = COMMIT_SHA_RE

# Retry/backoff configuration (canonical values live in _retry_headers)
_RETRYABLE_STATUSES = RETRYABLE_STATUSES
_MAX_RETRIES = MAX_RETRIES
_MAX_DELAY = MAX_DELAY

# Circuit breaker configuration — a sustained run of service-level failures
# (server errors, exhausted rate limits, transport failures) opens the circuit
# so the connector fails fast instead of hammering an unhealthy API.
_CIRCUIT_FAILURE_THRESHOLD = 5
_CIRCUIT_COOLDOWN_SECONDS = 30.0

# Link header regex for pagination
_LINK_HEADER_RE = re.compile(r'<([^>]+)>\s*;\s*rel="(\w+)"')

# GitHub X-RateLimit-* headers reported on API responses
_RATE_LIMIT_HEADERS = (
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
    "X-RateLimit-Used",
    "X-RateLimit-Resource",
)

# Preferred header (epoch seconds) for the quota-reset retry delay.
_RATE_LIMIT_RESET_HEADERS = ("X-RateLimit-Reset",)


class GitHubError(ValueError):
    """Base class for all GitHub connector errors.

    Carries a machine-parseable ``error_code`` so callers can branch on
    failure modes (expired token, missing scope, rate limit, network) without
    parsing human-readable messages. ``status_code`` holds the GitHub HTTP
    status when the error originated from an HTTP response (``None`` for
    transport-level failures and local validation).
    """

    error_code = "github_error"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code
        self.status_code = status_code


class GitHubAPIError(GitHubError):
    """Raised when GitHub returns a non-retryable business-level HTTP error."""

    error_code = "api_error"


class GitHubRateLimitError(GitHubAPIError):
    """Raised when GitHub rate-limits the request and automatic retries are exhausted."""

    error_code = "rate_limited"


class GitHubAuthError(GitHubAPIError):
    """Raised when the token is invalid/expired (HTTP 401) or lacks required scopes (HTTP 403).

    The ``error_code`` distinguishes the two auth failure modes:
    ``token_expired`` (401 — bad credentials) vs ``insufficient_scope``
    (403 — the token is valid but lacks the required permission).
    """

    error_code = "authentication_failed"


class GitHubNotFoundError(GitHubAPIError):
    """Raised when GitHub reports a resource does not exist (HTTP 404)."""

    error_code = "not_found"


class GitHubNetworkError(GitHubError):
    """Raised on transport-level failures (timeout, connection error)."""

    error_code = "network_error"


class GitHubCircuitOpenError(GitHubError):
    """Raised when the circuit breaker is open and the call fails fast.

    Indicates the upstream API is in a sustained failure state (>= the
    configured failure threshold of consecutive service-level errors) and the
    connector refuses to keep contacting it until the cooldown elapses.
    ``retry_after_seconds`` is the remaining cooldown before a half-open probe
    is allowed (``None`` when unknown).
    """

    error_code = "circuit_open"

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message, error_code="circuit_open")
        self.retry_after_seconds = retry_after_seconds


def _error_for_status(status_code: int, detail: str) -> GitHubError:
    """Map a GitHub HTTP status to the matching structured error type."""
    if status_code == 429:
        return GitHubRateLimitError(detail, status_code=429)
    if status_code == 401:
        return GitHubAuthError(detail, status_code=401, error_code="token_expired")
    if status_code == 403:
        return GitHubAuthError(detail, status_code=403, error_code="insufficient_scope")
    if status_code == 404:
        return GitHubNotFoundError(detail, status_code=404)
    return GitHubAPIError(detail, status_code=status_code)


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse Retry-After header from GitHub API response."""
    return parse_retry_after(response)


def _parse_rate_limit_reset(response: httpx.Response) -> float | None:
    """Parse GitHub's rate-limit reset header (epoch seconds) into a retry delay."""
    return parse_rate_limit_reset(response, _RATE_LIMIT_RESET_HEADERS)


def _rate_limit_detail(response: httpx.Response) -> str:
    """Summarise GitHub rate-limit quota headers for error/health detail strings."""
    return format_rate_limit_detail(response, _RATE_LIMIT_HEADERS)


def _rate_limit_metadata(response: httpx.Response) -> dict[str, str | None]:
    """Extract GitHub ``X-RateLimit-*`` headers into a metadata dict."""
    return extract_rate_limit_metadata(response, _RATE_LIMIT_HEADERS)


def _parse_link_header(response: httpx.Response) -> dict[str, str]:
    """Parse GitHub Link header into {rel: url} dict."""
    link_value = response.headers.get("Link", "")
    if not link_value:
        return {}
    return {rel: url for url, rel in _LINK_HEADER_RE.findall(link_value)}


def _validate_path(path: Any, resource: str) -> str:
    """Validate a repository file path before it reaches the GitHub API.

    Rejects absolute paths and ``..`` segments locally so a path traversal
    attempt is blocked with a fast, unambiguous error instead of relying only
    on GitHub's server-side validation.
    """
    if not isinstance(path, str) or not path:
        raise ValueError(f"GitHub resource {resource!r} requires a non-empty 'path'")
    if path.startswith(("/", "\\")):
        raise ValueError(f"GitHub resource {resource!r}: path must be relative: {path!r}")
    normalized = path.replace("\\", "/")
    if any(segment == ".." for segment in normalized.split("/")):
        raise ValueError(f"GitHub resource {resource!r}: path traversal blocked: {path!r}")
    return path


def _normalise_commit_file_path(path: Any, resource: str) -> str:
    validated = _validate_path(path, resource)
    normalized = validated.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _validate_pinned_commit_sha(value: Any, resource: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"GitHub resource {resource!r} requires a 40-hex commit SHA")
    sha = value.strip().lower()
    if _PINNED_COMMIT_SHA_RE.fullmatch(sha) is None:
        raise ValueError(f"GitHub resource {resource!r} requires a 40-hex commit SHA")
    return sha


def _validate_owner_repo(repo: str, resource: str) -> str:
    """Validate an ``owner/name`` repository id before it enters a URL path.

    Thin wrapper around the shared validator; the ``forge="GitHub"`` label keeps
    the error wording every call site and test relies on.
    """
    return validate_owner_repo(repo, forge="GitHub", resource=resource)


_SAFE_GIT_REF_RE = re.compile(r"[A-Za-z0-9._/-]+")


def _validate_git_ref(ref: Any, resource: str) -> str:
    value = ref.strip() if isinstance(ref, str) else ""
    if not value:
        raise ValueError(f"GitHub {resource} requires a non-empty git ref")
    if _COMMIT_SHA_RE.fullmatch(value) is not None:
        return value
    if _SAFE_GIT_REF_RE.fullmatch(value) is None or ".." in value or "//" in value or value.startswith("/") or value.endswith("/"):
        raise ValueError(f"GitHub {resource} ref {value!r} is not a safe ref path")
    if any(segment in {"", ".", ".."} for segment in value.split("/")):
        raise ValueError(f"GitHub {resource} ref {value!r} is not a safe ref path")
    return value


def _validate_branch_ref(branch: Any, resource: str) -> str:
    branch_name = branch.strip() if isinstance(branch, str) else ""
    if not branch_name:
        raise ValueError(f"GitHub {resource} requires a non-empty 'branch' name")
    return _validate_git_ref(branch_name, resource)


def _validate_commit_sha(sha: str, resource: str) -> str:
    """Validate a full Git object id before it enters a URL path.

    Thin wrapper around the shared validator; the ``forge="GitHub"`` label keeps
    the error wording every call site and test relies on.
    """
    return validate_commit_sha(sha, forge="GitHub", resource=resource)


def _encode_write_content(data: dict[str, Any], resource: str) -> str:
    """Encode file content for the GitHub Contents API (which requires base64).

    Accepts either ``content`` (raw text, base64-encoded here) or
    ``content_base64`` (already base64-encoded, passed through unchanged for
    binary content). Exactly one of the two is required.
    """
    has_raw = "content" in data
    has_encoded = "content_base64" in data
    if has_raw and has_encoded:
        raise ValueError(f"GitHub {resource} write requires exactly one of 'content' or 'content_base64' in data")
    if has_encoded:
        value = data["content_base64"]
        if not isinstance(value, str) or not value:
            raise ValueError(f"GitHub {resource} write field 'content_base64' must be a non-empty string")
        return value
    if has_raw:
        value = data["content"]
        if not isinstance(value, str):
            raise ValueError(f"GitHub {resource} write field 'content' must be a string")
        return base64.b64encode(value.encode("utf-8")).decode("ascii")
    raise ValueError(f"GitHub {resource} write requires 'content' (raw text) or 'content_base64' (pre-encoded) in data")


def _is_base64_text(info: dict[str, Any]) -> bool:
    """True when a Contents API payload carries base64-encoded text content."""
    return info.get("encoding") == "base64" and isinstance(info.get("content"), str)


def _decode_read_content(info: Any) -> None:
    """Decode base64 file content from the GitHub Contents API in place.

    Text files are returned with ``encoding == "base64"``; the decoded UTF-8
    text replaces ``content`` so agents can consume it directly. Content that
    is not decodable text (binary blobs) is left as the raw base64 value.
    Non-object responses (e.g. a directory listing array) are left untouched.
    """
    if not isinstance(info, dict):
        return
    if not _is_base64_text(info):
        return
    try:
        info["content"] = base64.b64decode(info["content"]).decode("utf-8")
    except ValueError:
        return


def _required_status_check_contexts(
    required_checks: Any,
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    """Extract required status-check contexts from a branch-protection payload.

    GitHub reports required status checks in two shapes inside
    ``required_status_checks``: a legacy ``contexts`` list of plain context
    names, and a newer ``checks`` list of ``{"context", "app_id"}`` entries.

    Returns ``(contexts, checks, satisfiable)``:

    - ``contexts`` — every context the branch requires (legacy and ``checks``),
      de-duplicated, order preserved. This is what the result reports back.
    - ``checks`` — the raw ``checks`` entries, so a caller can see ``app_id``.
    - ``satisfiable`` — the subset a plain commit status can satisfy. A plain
      status satisfies a context only when the context is *not* pinned to a
      GitHub App: it must appear in the legacy ``contexts`` list or in a
      ``checks`` entry whose ``app_id`` is null, AND no ``checks`` entry for
      that context may carry a non-null ``app_id``. The pin decides, never the
      legacy list: real GitHub lists an App-pinned context in BOTH the legacy
      ``contexts`` array and an app-pinned ``checks`` entry, so legacy presence
      must not resurrect a pinned context as satisfiable. An App-pinned context
      is still required but is excluded here (and reported as
      ``required_by_app_only``).

    Tolerant of a malformed shape: a non-dict input, or entries that are not
    strings/objects, are ignored rather than raising — an unreadable config is
    reported as "not in the required set", never as a crash.
    """
    if not isinstance(required_checks, dict):
        return [], [], []
    checks: list[dict[str, Any]] = []
    app_pinned: set[str] = set()
    check_contexts: list[str] = []
    null_app_contexts: list[str] = []
    raw_checks = required_checks.get("checks")
    if isinstance(raw_checks, list):
        for entry in raw_checks:
            if not isinstance(entry, dict):
                continue
            context = entry.get("context")
            if not isinstance(context, str):
                continue
            app_id = entry.get("app_id")
            checks.append({"context": context, "app_id": app_id})
            check_contexts.append(context)
            if app_id is None:
                null_app_contexts.append(context)
            else:
                app_pinned.add(context)
    legacy_contexts: list[str] = []
    raw_contexts = required_checks.get("contexts")
    if isinstance(raw_contexts, list):
        legacy_contexts = [item for item in raw_contexts if isinstance(item, str)]

    contexts: list[str] = list(dict.fromkeys(legacy_contexts + check_contexts))
    satisfiable: list[str] = list(
        dict.fromkeys(context for context in legacy_contexts + null_app_contexts if context not in app_pinned),
    )
    return contexts, checks, satisfiable


class GitHubConnector(ConnectorBase):
    """Read/write GitHub via the REST API.

    Supports configurable ``base_url`` for GHES (default: ``https://api.github.com``).
    Retries 429/502/503/504 with exponential backoff + jitter (max 3 retries).
    Includes random jitter in retry delays to avoid thundering herd.
    Parses Link header for pagination cursor on list endpoints.

    Supported query resources:
      "repos"           — list repositories accessible to the token
      "file"            — read a file; filters: {"repo": "owner/repo", "path": "...", "ref": "main"}
                         (base64 content is decoded to UTF-8 text)
      "tree"            — recursive file/directory listing; filters: {"repo": "owner/repo",
                         "ref": "main", "path": "subdir", "recursive": true}
      "pulls"           — list pull requests; filters: {"repo": ..., "state": "open", "sort": ..., "direction": ...}
      "pull"            — get a single pull request; filters: {"repo": ..., "pull_number": ...}
                         (returns the PR object: title, state, merged, html_url — FAR-737)
      "pr_commits"      — list commits on a PR; filters: {"repo": ..., "pull_number": ...}
      "pr_files"        — list changed files on a PR; filters: {"repo": ..., "pull_number": ...}
      "commit_files"    — list the changed file paths of a commit; filters: {"repo": ..., "ref": <sha-or-ref>}
                          (GET /repos/{owner}/{repo}/commits/{ref}; one record per changed file with a
                          normalised ``path``; metadata ``files_truncated`` is true when GitHub's
                          3000-file response cap is reached, so a caller never reads a truncated list
                          as a complete changed set)
      "compare_files"   — list the paths changed between a PR's merge-base and pinned head;
                          filters: {"repo": ..., "base": <40-hex-sha>, "head": <40-hex-sha>}
                          (resolves the merge-base of the two pinned commits and diffs its tree
                          against the head tree; metadata ``files_truncated`` is true when GitHub
                          marks either tree truncated)
      "issues"          — list issues; filters: {"repo": ..., "state": ..., "labels": ..., ...}
      "issue"           — get a single issue; filters: {"repo": ..., "issue_number": ...}
      "labels"          — list labels; filters: {"repo": ...}
      "milestones"      — list milestones; filters: {"repo": ..., "state": ..., "sort": ...}
      "issue_comments"  — list issue comments; filters: {"repo": ..., "issue_number": ...}
      "issue_events"    — list issue events; filters: {"repo": ..., "issue_number": ...}
      "assignees"       — list assignees; filters: {"repo": ...}
      "timeline"        — list issue timeline; filters: {"repo": ..., "issue_number": ...}
      "pr_diff"         — get raw diff of a PR; filters: {"repo": ..., "pull_number": ...}
      "pull_reviews"    — list reviews on a PR; filters: {"repo": ..., "pull_number": ...}
      "checks"          — list check runs for a commit ref; filters: {"repo": ..., "ref": ...}
      "search_issues"   — search issues via the Search API; filters: {"q": ..., optional sort/order/state/labels}
                          (returns total_count and Link-header pagination)
      "rate_limit"      — current rate-limit budget via GET /rate_limit; records[0] is the full
                          {"core": ..., "search": ..., ...} resources map
      "branch_protection" — read a branch's protection and report whether the Farna required
                          check context is in its required status checks; filters: {"repo": ...,
                          "branch": ...} and optional "context" (default
                          REQUIRED_CHECK_CONTEXT). Returns ONE record: {context, branch,
                          connector_type, protected, status_checks_required, enforced, state,
                          required_contexts, required_checks, reason}. A context pinned to a
                          GitHub App counts as
                          required but is NOT enforced by a plain status — the pin decides even
                          when the legacy ``contexts`` list also names the context — so it is
                          reported with reason "required_by_app_only". A branch with no protection rule returns
                          protected=False / enforced=False (state="advisory"), not an error; a
                          response whose config cannot be read returns state="unknown" (reason
                          "protection_unreadable") so a caller can fail closed.

    Every query result exposes ``metadata["rate_limit"]`` — the ``X-RateLimit-*`` headers
    reported by GitHub on the response (limit/remaining/used/reset/resource) so agents can
    schedule work within the remaining quota window.

    Supported write resources:
      "commit"          — batch file operations in one commit via the Git Database API
                           (create/update/delete/move); data: {"repo": ..., "actions": [...],
                           optional "message", "ref"/"branch" (default "main")}; each action is
                           {"action": "create"|"update"|"delete"|"move", "path": ..., "content": <raw text>
                           for create/update, "previous_path": ... for move}
      "files"           — alias for "commit"
      "file"            — create/update a file; data: {"repo": ..., "path": ..., "content": <raw text, encoded here>
                           or "content_base64": <pre-encoded>, "message": ..., "sha": <required for update>}
      "issue"           — create an issue; data: {"repo": ..., "title": ..., "body": ...,
                           "labels": [...], "assignees": [...], "milestone": ...}
      "issue_update"    — update an issue; data: {"repo": ..., "issue_number": ..., ...}
      "issue_comment"   — comment on an issue; data: {"repo": ..., "issue_number": ..., "body": ...}
      "issue_label"     — add labels to an issue; data: {"repo": ..., "issue_number": ..., "labels": [...]}
      "issue_reaction"  — react to an issue; data: {"repo": ..., "issue_number": ..., "content": ...}
      "label"           — create a label; data: {"repo": ..., "name": ..., "color": ..., "description": ...}
      "milestone"       — create a milestone; data: {"repo": ..., "title": ..., "description": ..., "due_on": ...}
      "pr"              — create a pull request; data: {"repo": ..., "title": ..., "head": ..., "base": ...,
                           "body": ..., "draft": ..., "maintainer_can_modify": ...}
      "pr_review"       — submit a PR review; data: {"repo": ..., "pull_number": ..., "event": "APPROVE"|
                           "REQUEST_CHANGES"|"COMMENT", "body": ..., "comments": [{"path": ..., "position": ...,
                           "body": ...}]}
      "pr_comment"      — review comment on a PR; data: {"repo": ..., "pull_number": ..., "body": ...}
      "pr_update"       — update a pull request; data: {"repo": ..., "pull_number": ..., "title": ...,
                           "body": ..., "state": ..., "base": ...}
      "pr_merge"        — merge a pull request; data: {"repo": ..., "pull_number": ..., optional
                           "commit_title", "commit_message", "merge_method", "sha"}
      "pr_review_request" — request reviewers on a PR; data: {"repo": ..., "pull_number": ...,
                           "reviewers": [...] and/or "team_reviewers": [...]}
      "pr_label"        — add labels to a pull request; data: {"repo": ..., "pull_number": ..., "labels": [...]}
      "issue_assign"    — assign an issue; data: {"repo": ..., "issue_number": ..., "assignees": [...]}
      "commit_status"   — publish a Farna Control delivery verdict as a commit status; data:
                           {"repo": ..., "sha": ..., "state": "success"|"failure", optional
                           "context" (default REQUIRED_CHECK_CONTEXT), "description", "target_url",
                           "branch"}. Returns {"check": {...}}. When "branch" is supplied the
                           result also carries "enforcement" (the branch_protection read for that
                           branch and context), so a caller can display enforced versus advisory
                           from the publish result. The read happens BEFORE the status is
                           published, so a protection-read failure (e.g. 403) leaves no status
                           behind. Farna Control NEVER merges: the forge's branch protection
                           enforces the verdict.
    """

    def __init__(
        self,
        token: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        *,
        app: GitHubAppCredentials | None = None,
        agent_identity: AgentIdentity | None = None,
        circuit_failure_threshold: int = _CIRCUIT_FAILURE_THRESHOLD,
        circuit_cooldown_seconds: float = _CIRCUIT_COOLDOWN_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if token is None and app is None:
            raise ValueError("GitHubConnector requires a token or GitHub App credentials")
        self._token = token
        self._app = app
        self._agent_identity = agent_identity
        self._base_url = base_url
        self._transport = transport
        self.credential_class = CREDENTIAL_CLASS_SHORT_LIVED if app is not None else CREDENTIAL_CLASS_STATIC
        redacted_values = [value for value in (token, app.private_key if app is not None else None) if value]
        self._redactor = CredentialRedactor(redacted_values)
        if circuit_failure_threshold < 1:
            raise ValueError("circuit_failure_threshold must be >= 1")
        if circuit_cooldown_seconds <= 0:
            raise ValueError("circuit_cooldown_seconds must be > 0")
        self._circuit_failure_threshold = circuit_failure_threshold
        self._circuit_cooldown_seconds = circuit_cooldown_seconds
        self._consecutive_failures = 0
        self._circuit_open = False
        self._circuit_open_until = 0.0
        self._circuit_half_open = False

    def _credential_values(self) -> Sequence[str]:
        return self._redactor.secrets

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.GITHUB

    def circuit_state(self) -> dict[str, Any]:
        """Expose the circuit breaker state for observability.

        Lets agents and the health UI see whether the connector is currently
        failing fast (``open``), how many consecutive service-level failures led
        there, and how long until a half-open probe is allowed.
        """
        remaining = max(0.0, self._circuit_open_until - time.monotonic()) if self._circuit_open else 0.0
        return {
            "open": self._circuit_open,
            "half_open": self._circuit_half_open,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self._circuit_failure_threshold,
            "cooldown_seconds": self._circuit_cooldown_seconds,
            "remaining_cooldown": round(remaining, 2),
        }

    def _record_success(self) -> None:
        """Record a successful API call, closing the circuit if it was open."""
        self._consecutive_failures = 0
        self._circuit_open = False
        self._circuit_half_open = False
        self._circuit_open_until = 0.0

    def _record_failure(self) -> None:
        """Record a service-level failure, tripping the breaker at the threshold.

        Only service-level failures (server errors, exhausted rate limits,
        transport failures) count — client errors (4xx) never open the circuit
        from the closed state. A half-open recovery probe is the exception: any
        terminal error on the probe (including 4xx) is recorded so the breaker
        re-trips with a fresh cooldown and the half-open flag is always cleared
        — a probe can never wedge the circuit half-open forever.
        """
        self._consecutive_failures += 1
        self._circuit_half_open = False
        if self._consecutive_failures >= self._circuit_failure_threshold:
            self._circuit_open = True
            self._circuit_open_until = time.monotonic() + self._circuit_cooldown_seconds

    def _check_circuit(self) -> None:
        """Fail fast while the circuit is open; allow a half-open probe on cooldown expiry.

        While open, every API call raises ``GitHubCircuitOpenError`` without
        contacting the network. When the cooldown window has elapsed, exactly
        one half-open probe is admitted: a probe success closes the circuit,
        a probe failure re-opens it for another cooldown period.
        """
        if not self._circuit_open:
            return
        if time.monotonic() < self._circuit_open_until:
            remaining = self._circuit_open_until - time.monotonic()
            raise GitHubCircuitOpenError(
                f"GitHub circuit is open after {self._consecutive_failures} consecutive failures; retry after circuit cooldown ({remaining:.1f}s remaining)",
                retry_after_seconds=remaining,
            )
        if self._circuit_half_open:
            raise GitHubCircuitOpenError(
                "GitHub circuit is half-open — a recovery probe is already in flight",
                retry_after_seconds=0.0,
            )
        self._circuit_half_open = True

    @staticmethod
    def _ref_to_git_ref(ref: str) -> str:
        """Convert a short branch name to a Git Database ref path.

        ``main`` -> ``refs/heads/main``; already-qualified refs pass through.
        """
        if ref.startswith("refs/"):
            return ref
        return f"refs/heads/{ref}"

    async def _resolve_commit_sha(self, owner_repo: str, ref: str, resource: str) -> str:
        """Resolve a ref (branch/tag/SHA) to a commit SHA via the commits API."""
        safe_ref = validate_code_source_ref(_validate_git_ref(ref, resource))
        commit_r = await self._call_api("GET", f"/repos/{owner_repo}/commits/{quote(safe_ref, safe='/')}")
        commit_body = self._parse_json_object(commit_r)
        commit_sha = commit_body.get("sha")
        if not isinstance(commit_sha, str) or not commit_sha:
            raise ValueError(f"GitHub {resource} could not resolve ref {ref!r} to a commit SHA")
        return commit_sha

    async def _read_file_text(self, owner_repo: str, path: str, ref: str) -> str:
        """Read a file's text content from the Contents API (used by move actions).

        Mirrors ``query("file")`` decoding: base64 content is decoded to UTF-8
        text so a ``move`` can carry the file's content into the new blob. A
        file that is not decodable as UTF-8 text is rejected with a descriptive
        ``ValueError`` instead of surfacing a raw decode error.
        """
        r = await self._call_api("GET", f"/repos/{owner_repo}/contents/{path}", params={"ref": ref})
        info = self._parse_json_object(r)
        content = info.get("content")
        if not isinstance(content, str):
            raise ValueError(f"GitHub commit write: could not read content of {path!r}")
        if info.get("encoding") == "base64":
            try:
                return base64.b64decode(content).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                raise ValueError(
                    f"GitHub commit write: file {path!r} is not decodable UTF-8 text; cannot move a binary file",
                ) from None
        return content

    async def _create_blob(self, owner_repo: str, content: str) -> str:
        """Create a Git blob and return its SHA."""
        r = await self._call_api(
            "POST",
            f"/repos/{owner_repo}/git/blobs",
            json={"content": content, "encoding": "utf-8"},
        )
        blob = self._parse_json_object(r)
        blob_sha = blob.get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise ValueError("GitHub commit write: blob creation did not return a sha")
        return blob_sha

    async def _create_tree(self, owner_repo: str, base_sha: str, entries: list[dict[str, Any]]) -> str:
        """Create a Git tree on top of a base commit and return its SHA."""
        r = await self._call_api(
            "POST",
            f"/repos/{owner_repo}/git/trees",
            json={"base_tree": base_sha, "tree": entries},
        )
        tree = self._parse_json_object(r)
        tree_sha = tree.get("sha")
        if not isinstance(tree_sha, str) or not tree_sha:
            raise ValueError("GitHub commit write: tree creation did not return a sha")
        return tree_sha

    async def _create_commit(self, owner_repo: str, message: str, tree_sha: str, parent_sha: str) -> str:
        """Create a Git commit with a single parent and return its SHA."""
        r = await self._call_api(
            "POST",
            f"/repos/{owner_repo}/git/commits",
            json={"message": self._commit_message(message), "tree": tree_sha, "parents": [parent_sha]},
        )
        commit = self._parse_json_object(r)
        commit_sha = commit.get("sha")
        if not isinstance(commit_sha, str) or not commit_sha:
            raise ValueError("GitHub commit write: commit creation did not return a sha")
        return commit_sha

    async def _update_ref(self, owner_repo: str, ref: str, commit_sha: str) -> httpx.Response:
        """Fast-forward a ref to a new commit via the Git refs API."""
        git_ref = self._ref_to_git_ref(ref)
        return await self._call_api(
            "PATCH",
            f"/repos/{owner_repo}/git/refs/{git_ref}",
            json={"sha": commit_sha, "force": False},
        )

    def _headers(self) -> dict[str, str]:
        headers = {
            _API_VERSION_HEADER: _API_VERSION,
            "Accept": _GITHUB_ACCEPT,
        }
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if self._agent_identity is not None:
            headers[AGENT_IDENTITY_HEADER] = self._agent_identity.header_value
        return headers

    def _app_auth_headers(self) -> dict[str, str]:
        if self._app is None:
            raise GitHubAuthError(
                "GitHub App credentials are not configured for this connector",
                error_code="github_app_missing",
            )
        headers = {
            "Authorization": f"Bearer {self._app.app_jwt()}",
            _API_VERSION_HEADER: _API_VERSION,
            "Accept": _GITHUB_ACCEPT,
        }
        if self._agent_identity is not None:
            headers[AGENT_IDENTITY_HEADER] = self._agent_identity.header_value
        return headers

    def _bearer_headers(self, token: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            _API_VERSION_HEADER: _API_VERSION,
            "Accept": _GITHUB_ACCEPT,
        }
        if self._agent_identity is not None:
            headers[AGENT_IDENTITY_HEADER] = self._agent_identity.header_value
        return headers

    def _client(self, headers: Mapping[str, str] | None = None) -> httpx.AsyncClient:
        effective_headers = dict(headers) if headers is not None else self._headers()
        if self._transport is not None:
            return injected_transport_client(
                self._transport,
                base_url=self._base_url,
                headers=effective_headers,
                timeout=30,
            )
        # PINNED TRANSPORT (FAR-512): validate + resolve the base_url's host and
        # pin the validated IP onto the transport so the connection never
        # re-resolves at connect time (closes DNS-rebind). The `_base_url` is
        # tenant-configurable (GHES), so it is gated + pinned here just like the
        # other base_url-bearing connectors. ``trust_env=False`` stops a proxy
        # from re-resolving the destination and defeating the pin.
        return pinned_async_client_sync(
            self._base_url,
            base_url=self._base_url,
            headers=effective_headers,
            timeout=30,
            verify=egress_ssl_context(self),
        )

    def _commit_message(self, message: str) -> str:
        if self._agent_identity is None:
            return message
        trailer = f"{AGENT_IDENTITY_TRAILER}: {self._agent_identity.header_value}"
        if trailer in message:
            return message
        return f"{message}\n\n{trailer}"

    def with_agent_identity(self, identity: AgentIdentity) -> GitHubConnector:
        if identity == self._agent_identity:
            return self
        return GitHubConnector(
            token=self._token,
            base_url=self._base_url,
            app=self._app,
            agent_identity=identity,
            circuit_failure_threshold=self._circuit_failure_threshold,
            circuit_cooldown_seconds=self._circuit_cooldown_seconds,
            transport=self._transport,
        )

    def with_issued_credential(self, credential: IssuedConnectorCredential) -> GitHubConnector:
        return GitHubConnector(
            token=credential.secret,
            base_url=self._base_url,
            app=self._app,
            agent_identity=self._agent_identity,
            circuit_failure_threshold=self._circuit_failure_threshold,
            circuit_cooldown_seconds=self._circuit_cooldown_seconds,
            transport=self._transport,
        )

    def _mint_error(self, response: httpx.Response) -> GitHubError:
        detail = self._redactor.redact(response.text)[:300]
        status_code = response.status_code
        if status_code in (401, 403):
            return GitHubAuthError(
                f"GitHub App installation token request failed (HTTP {status_code}): {detail}",
                error_code="github_app_auth_failed",
                status_code=status_code,
            )
        return GitHubAPIError(
            f"GitHub App installation token request failed (HTTP {status_code}): {detail}",
            error_code="github_app_token_failed",
            status_code=status_code,
        )

    async def issue_connector_credential(  # NOSONAR python:S7503 — async connector credential issuance capability contract
        self,
        request: ConnectorCredentialRequest,
    ) -> IssuedConnectorCredential | None:
        if self._app is None:
            return None
        scope = derive_github_installation_scope(
            capability_scope=request.capability_scope,
            operation=request.operation,
            resources=request.resources,
            filters=request.filters,
            data=request.data,
        )
        headers = self._app_auth_headers()
        path = f"/app/installations/{self._app.installation_id}/access_tokens"
        try:
            async with self._client(headers) as client:
                response = await client.post(path, json=scope.request_body())
        except httpx.HTTPError as exc:
            raise GitHubNetworkError(
                f"GitHub App installation token request failed: {self._redactor.redact(str(exc))}",
            ) from exc
        if response.status_code != 201:
            raise self._mint_error(response)
        try:
            body = response.json()
            token, expires_at = parse_installation_token_response(body)
        except ValueError as exc:
            raise ConnectorCredentialScopeError(
                "github_token_malformed",
                self._redactor.redact(str(exc)),
            ) from exc
        return IssuedConnectorCredential(
            issuer="github_app",
            credential_class=CREDENTIAL_CLASS_SHORT_LIVED,
            secret=token,
            expires_at=expires_at,
            scopes=scope.to_dict(),
            revocation_supported=True,
        )

    async def revoke_connector_credential(  # NOSONAR python:S7503 — async connector credential issuance capability contract
        self,
        credential: IssuedConnectorCredential,
    ) -> bool:
        if not credential.revocation_supported:
            return False
        headers = self._bearer_headers(credential.secret)
        try:
            async with self._client(headers) as client:
                response = await client.delete("/installation/token")
        except httpx.HTTPError:
            return False
        return response.status_code in (200, 204)

    @staticmethod
    def _jitter(delay: float, *, tight: bool = False) -> float:
        """Add jitter to a retry delay.

        Full jitter (``[0, delay)``) is used for exponential backoff to avoid
        the thundering herd. Server-derived waits (quota reset / Retry-After)
        use tight jitter around the requested value so the window is honoured
        instead of being collapsed to near-immediate retries.
        """
        if tight:
            return random.uniform(delay * 0.9, delay)  # noqa: S311  # nosec B311 — non-cryptographic jitter for retry delays
        return random.uniform(0, delay)  # noqa: S311  # nosec B311 — non-cryptographic jitter for retry delays

    @staticmethod
    def _has_server_delay(response: httpx.Response) -> bool:
        """Whether the response carries an explicit server-provided retry delay.

        ``Retry-After`` is honoured on any retryable status. GitHub reports the
        ``X-RateLimit-Reset`` header on *every* response while rate limiting is
        active, so it only counts as a server delay on HTTP 429 (the quota
        window); on other retryable statuses it would otherwise switch the
        backoff to tight jitter and undermine thundering-herd protection.
        """
        if _parse_retry_after(response) is not None:
            return True
        return response.status_code == 429 and _parse_rate_limit_reset(response) is not None

    def _sleep_delay(self, response: httpx.Response, attempt: int) -> float:
        """Compute the sleep before a retry, honouring server-provided wait times."""
        delay = self._retry_delay(response, attempt)
        if self._has_server_delay(response):
            return self._jitter(delay, tight=True)
        return self._jitter(delay)

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        """Compute the delay before the next retry attempt.

        On HTTP 429 prefers GitHub's ``X-RateLimit-Reset`` (epoch seconds — the
        quota reset window), then ``Retry-After``, then exponential backoff.

        The quota reset window is left uncapped so a quota window longer than
        ``_MAX_DELAY`` is truly honoured (capping it would fire the retry early
        and hit another 429). ``Retry-After`` and backoff remain capped at
        ``_MAX_DELAY``.
        """
        if response.status_code == 429:
            reset_delay = _parse_rate_limit_reset(response)
            if reset_delay is not None:
                return reset_delay
        retry_after = _parse_retry_after(response)
        if retry_after is not None:
            return min(retry_after, _MAX_DELAY)
        return backoff_delay(attempt)

    async def _call_api(
        self,
        method: str,
        path: str,
        *,
        _bypass_circuit: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        """Call GitHub API with retry/backoff for retryable statuses.

        Retries on 429, 502, 503, 504 with exponential backoff + jitter.
        On 429 responses, prefers ``X-RateLimit-Reset`` (the quota window) then
        ``Retry-After`` to compute the wait instead of blind backoff.
        Wraps HTTP/network/parse errors as ValueError.

        A circuit breaker fails fast while the upstream is in a sustained
        failure state (``_bypass_circuit`` skips the gate, used by health
        checks so the diagnostic path can always probe recovery).
        """
        if not _bypass_circuit:
            self._check_circuit()
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            response, error = await self._request_attempt(method, path, attempt, kwargs)
            if response is not None:
                return response
            last_exc = error
        self._record_failure()
        raise GitHubNetworkError("GitHub API request failed after retries") from last_exc

    async def _request_attempt(
        self,
        method: str,
        path: str,
        attempt: int,
        kwargs: dict[str, Any],
    ) -> tuple[httpx.Response | None, Exception | None]:
        """One attempt: a retry returns ``(None, exc)``; a terminal error raises."""
        try:
            return await self._attempt_request(method, path, attempt, kwargs), None
        except httpx.HTTPStatusError as exc:
            if self._should_retry_status(exc.response.status_code, attempt):
                await asyncio.sleep(self._sleep_delay(exc.response, attempt))
                return None, exc
            self._raise_status_error(exc)
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            if await self._sleep_network_retry(attempt):
                return None, exc
            message, error_code = self._network_error_kind(exc)
            self._raise_network_error(exc, message, error_code)

    async def _attempt_request(
        self,
        method: str,
        path: str,
        attempt: int,
        kwargs: dict[str, Any],
    ) -> httpx.Response | None:
        """Perform one request attempt; None means "retry after the sleep"."""
        async with self._client() as client:
            r = await client.request(method, path, **kwargs)
            if r.status_code == 304:
                self._raise_not_modified()
            if self._should_retry_status(r.status_code, attempt):
                await asyncio.sleep(self._sleep_delay(r, attempt))
                return None
            r.raise_for_status()
            self._record_success()
            return r

    def _network_error_kind(self, exc: Exception) -> tuple[str, str]:
        """Map a transport error to its ``(message, error_code)`` pair."""
        if isinstance(exc, httpx.TimeoutException):
            return ("GitHub API timeout", "network_timeout")
        return ("GitHub API connection error", "network_connection")

    def _should_trip_circuit(self, status_code: int) -> bool:
        """Whether a terminal HTTP status should be recorded as a circuit failure.

        Service-level failures (retryable statuses and 5xx) count toward the
        breaker. A 4xx never counts from the closed state, but a client error
        on a half-open recovery probe means the probe did not confirm recovery
        — re-trip so a fresh probe is admitted after the next cooldown.
        """
        return status_code in _RETRYABLE_STATUSES or status_code >= 500 or self._circuit_half_open

    def _raise_status_error(self, exc: httpx.HTTPStatusError) -> NoReturn:
        """Raise a structured GitHub error for a terminal (non-retryable) HTTP status.

        Also re-trips the circuit breaker for service-level failures. A 4xx
        never counts toward the breaker from the closed state, but a client
        error on a half-open recovery probe means the probe did not confirm
        recovery — re-trip so a fresh probe is admitted after the next
        cooldown instead of wedging half-open.
        """
        status_code = exc.response.status_code
        if self._should_trip_circuit(status_code):
            self._record_failure()
        detail = self._redacted_detail(f"GitHub API HTTP {status_code}: {exc.response.text}")[:200]
        if status_code == 429:
            quota = _rate_limit_detail(exc.response)
            if quota:
                detail = f"{detail} (quota: {quota})"
        raise _error_for_status(status_code, detail) from exc

    @staticmethod
    def _should_retry_status(status_code: int, attempt: int) -> bool:
        """True when a retryable status still has retry budget remaining."""
        return should_retry_status(status_code, attempt)

    async def _sleep_network_retry(self, attempt: int) -> bool:
        """Sleep before a transport-level retry; True when a retry should run."""
        if attempt < _MAX_RETRIES:
            await asyncio.sleep(self._jitter(self._backoff_delay(attempt)))
            return True
        return False

    def _raise_network_error(self, exc: Exception, message: str, error_code: str) -> NoReturn:
        """Record a transport failure and raise a typed network error."""
        self._record_failure()
        raise GitHubNetworkError(message, error_code=error_code) from exc

    def _raise_not_modified(self) -> NoReturn:
        """Record a healthy 304 response and surface it as a typed API error.

        304 is a healthy service response (the resource is unchanged) — record it
        as a success so a half-open probe closes the circuit instead of wedging it.
        """
        self._record_success()
        raise GitHubAPIError(
            "GitHub API returned 304 Not Modified — resource unchanged",
            error_code="not_modified",
            status_code=304,
        )

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        """Compute the exponential backoff delay for a retry attempt (capped)."""
        return backoff_delay(attempt)

    def _parse_json(self, response: httpx.Response) -> Any:
        """Parse JSON response, wrapping decode errors as a typed API error."""
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise GitHubAPIError(
                self._redacted_detail(f"GitHub API returned invalid JSON: {response.text}")[:200],
                error_code="invalid_response",
            ) from exc

    def _parse_json_object(self, response: httpx.Response) -> dict[str, Any]:
        return cast(dict[str, Any], self._parse_json(response))

    @staticmethod
    def _parse_scopes_from_headers(response: httpx.Response) -> set[str]:
        header_value = response.headers.get("X-OAuth-Scopes", "")
        if header_value.strip():
            return {s.strip() for s in header_value.split(",")}
        return set()

    @staticmethod
    def _parse_accepted_permissions(response: httpx.Response) -> set[str]:
        """Parse GitHub's ``X-Accepted-GitHub-Permissions`` header.

        GitHub attaches this header to responses whose endpoint exercised a
        permission, listing the fine-grained permissions (e.g. ``contents:read``,
        ``pull_requests:write``) the token holds for the accessed resource. It is
        the only permission signal GitHub exposes for fine-grained PATs.
        """
        header_value = response.headers.get("X-Accepted-GitHub-Permissions", "")
        if header_value.strip():
            return {s.strip() for s in header_value.split(",")}
        return set()

    def _fine_grained_missing_permissions(self, response: httpx.Response) -> set[str]:
        """Return the missing PRD §7.11 fine-grained permissions for this token.

        GitHub does not return ``X-OAuth-Scopes`` for fine-grained PATs and
        exposes no endpoint that enumerates a token's permissions, so the only
        signal is the ``X-Accepted-GitHub-Permissions`` header GitHub attaches to
        responses whose endpoint required a permission. When the header is absent
        (typical for the ``/user`` probe, which needs no repository permission)
        the missing set is empty — the GitHub API remains the enforcement point
        and a denied request already surfaces as a typed ``insufficient_scope``
        error.
        """
        accepted = self._parse_accepted_permissions(response)
        if not accepted:
            return set()
        return set(REQUIRED_FINE_GRAINED_PERMISSIONS - accepted)

    @redacting
    async def verify_scopes(self) -> set[str]:
        """Verify the token's scopes/permissions.

        Returns the set of missing required scopes (empty if all present).

        Classic PATs are verified against ``REQUIRED_SCOPES`` via GitHub's
        ``X-OAuth-Scopes`` header. Fine-grained PATs (``github_pat_`` prefix)
        never receive that header and are verified against the PRD §7.11
        fine-grained permissions via ``X-Accepted-GitHub-Permissions`` when
        GitHub reports them.

        Raises ``GitHubAuthError`` when the token itself is invalid/expired
        (401) or lacks the required permission (403).
        """
        r = await self._call_api("GET", "/user")

        if is_fine_grained_pat(self._token or ""):
            return self._fine_grained_missing_permissions(r)

        token_scopes = self._parse_scopes_from_headers(r)
        # admin:org is a superset of read:org
        if "admin:org" in token_scopes:
            token_scopes.add("read:org")
        return set(REQUIRED_SCOPES - token_scopes)

    @redacting
    # Defence-in-depth: health_check catches internally today; guards against a future escape.
    async def health_check(self) -> HealthResult:
        """Check API access and verify required scopes/permissions.

        Classic PATs are verified against the required scopes (``repo``,
        ``read:org``) via the ``X-OAuth-Scopes`` header; fine-grained PATs
        (``github_pat_`` prefix) are verified against the PRD §7.11 permissions
        (``contents:read``, ``contents:write``, ``pull_requests:write``) via
        ``X-Accepted-GitHub-Permissions`` when GitHub reports them. Distinguishes
        expired/invalid tokens (HTTP 401), missing scopes (HTTP 403),
        rate-limit exhaustion (HTTP 429), and transport failures so the failure
        mode is actionable.

        Health checks bypass the circuit breaker so the diagnostic path always
        probes the API — a healthy probe closes an open circuit, a failing
        probe re-opens it.
        """
        if self._token is None and self._app is not None:
            return await self._app_health_check()
        try:
            r = await self._call_api("GET", "/user", _bypass_circuit=True)
        except GitHubAuthError as exc:
            if exc.status_code == 401:
                return HealthResult(ok=False, detail="Invalid or expired GitHub token (HTTP 401)")
            return HealthResult(ok=False, detail="Missing scopes: token lacks required permission (HTTP 403)")
        except GitHubRateLimitError as exc:
            return HealthResult(ok=False, detail=self._redactor.redact(f"GitHub rate limit exhausted: {exc}"))
        except GitHubNetworkError as exc:
            return HealthResult(ok=False, detail=self._redactor.redact(f"GitHub network error: {exc}"))
        except ValueError as exc:
            return health_check_failure(self._redactor.redact_exc(exc), self._redacted_detail)

        try:
            user_login = (self._parse_json(r)).get("login", "")
        except ValueError as exc:
            return health_check_failure(self._redactor.redact_exc(exc), self._redacted_detail)

        token_scopes = self._parse_scopes_from_headers(r)
        if is_fine_grained_pat(self._token or ""):
            missing = self._fine_grained_missing_permissions(r)
            if missing:
                return self._missing_scopes_result(missing, REQUIRED_FINE_GRAINED_PERMISSIONS)
            return HealthResult(ok=True, detail=user_login)

        missing_classic = REQUIRED_SCOPES - token_scopes
        if missing_classic:
            return self._missing_scopes_result(missing_classic, REQUIRED_SCOPES)

        return HealthResult(ok=True, detail=user_login)

    async def _app_health_check(self) -> HealthResult:
        try:
            headers = self._app_auth_headers()
        except GitHubAuthError as exc:
            return HealthResult(ok=False, detail=self._redacted_detail(str(exc)))
        except Exception as exc:
            return HealthResult(
                ok=False,
                detail=self._redacted_detail(f"GitHub App authentication failed: {type(exc).__name__}: {exc}"),
            )
        try:
            async with self._client(headers) as client:
                response = await client.get("/app")
        except httpx.HTTPError as exc:
            return health_check_failure(exc, self._redacted_detail)
        if response.status_code != 200:
            return HealthResult(
                ok=False,
                detail=self._redacted_detail(f"GitHub App authentication failed (HTTP {response.status_code})"),
            )
        try:
            payload = self._parse_json_object(response)
        except ValueError as exc:
            return health_check_failure(exc, self._redacted_detail)
        slug = payload.get("slug")
        return HealthResult(ok=True, detail=str(slug) if slug else "github_app")

    @staticmethod
    def _missing_scopes_result(missing: set[str] | frozenset[str], required: frozenset[str]) -> HealthResult:
        """Build a failing HealthResult describing missing scopes/permissions."""
        missing_codes = ", ".join(f"missing_scope:{scope}" for scope in sorted(missing))
        return HealthResult(
            ok=False,
            detail=(f"Missing scopes: {missing_codes} ({', '.join(sorted(missing))}). Required: {', '.join(sorted(required))}"),
        )

    async def compensate(
        self,
        operation: CompensationOperation,
        *,
        context: CompensationContext,
        error: str,
    ) -> CompensationResult:
        """Compensate a performed GitHub write (FAR-213): close a PR the run opened.

        Supports the ``pr`` write resource (a pull request the run created is
        closed). Any other resource has no invertible inverse and returns
        ``not_supported``. Best-effort: an API failure returns ``failed`` with a
        summary detail and never raises into the terminalization path.
        """
        if operation.resource != "pr":
            return CompensationResult(
                outcome=CompensationOutcome.NOT_SUPPORTED,
                detail=f"no inverse for GitHub write resource {operation.resource!r}",
            )
        repo = operation.data.get("repo")
        pr_number = operation.output.get("number")
        if not isinstance(repo, str) or not repo:
            return CompensationResult(
                outcome=CompensationOutcome.NOT_SUPPORTED,
                detail="cannot compensate a GitHub pr write without a 'repo' in the write payload",
            )
        if pr_number is None:
            return CompensationResult(
                outcome=CompensationOutcome.NOT_SUPPORTED,
                detail="cannot compensate a GitHub pr write without a 'number' in the created PR output",
            )
        try:
            r = await self._call_api(
                "PATCH",
                f"/repos/{repo}/pulls/{pr_number}",
                json={"state": "closed"},
            )
            self._parse_json_object(r)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return CompensationResult(
                outcome=CompensationOutcome.FAILED,
                detail=f"close PR failed: {type(exc).__name__}",
            )
        return CompensationResult(
            outcome=CompensationOutcome.COMPENSATED,
            detail=f"closed PR #{pr_number} on {repo}",
            resource_id=str(pr_number),
        )

    def _require_filter(self, filters: dict[str, Any], key: str, resource: str) -> str:
        """Get a required filter or raise a descriptive ValueError."""
        if key not in filters:
            raise ValueError(f"GitHub {resource} query requires '{key}' filter")
        value = filters[key]
        if not isinstance(value, str):
            raise ValueError(f"GitHub {resource} query filter '{key}' must be a string")
        return value

    def _result(
        self,
        records: list[dict[str, Any]],
        response: httpx.Response,
        *,
        total: int | None = None,
        next_cursor: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ConnectorResult:
        """Build a ConnectorResult, wiring GitHub rate-limit budget metadata."""
        result_metadata: dict[str, Any] = {"rate_limit": _rate_limit_metadata(response)}
        if metadata:
            result_metadata.update(metadata)
        return ConnectorResult(
            records=records,
            total=total,
            next_cursor=next_cursor,
            metadata=result_metadata,
        )

    def _paginated_result(
        self,
        records: list[dict[str, Any]],
        response: httpx.Response,
    ) -> ConnectorResult:
        """Build a paginated list result with total and the Link-header cursor."""
        links = _parse_link_header(response)
        return self._result(records, response, total=len(records), next_cursor=links.get("next"))

    @redacting
    async def create_branch(self, owner_repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        """Create a branch ref with an initial empty commit above the resolved *from_ref*.

        A GitHub pull request cannot be opened for a branch that points at the
        same commit as its base, so the new branch is seeded with a commit that
        reuses the base tree (an empty commit) before the ref is created.
        """
        validated_repo = _validate_owner_repo(owner_repo, "branch")
        branch_name = _validate_branch_ref(branch, "branch creation")
        source_ref = from_ref.strip() if isinstance(from_ref, str) and from_ref.strip() else "main"
        base_sha = await self._resolve_commit_sha(validated_repo, source_ref, "branch")
        base_commit = self._parse_json_object(
            await self._call_api("GET", f"/repos/{validated_repo}/git/commits/{base_sha}"),
        )
        tree = base_commit.get("tree")
        tree_sha = tree.get("sha") if isinstance(tree, Mapping) else None
        if not isinstance(tree_sha, str) or not tree_sha:
            raise ValueError("GitHub branch creation could not resolve the base commit tree")
        commit = self._parse_json_object(
            await self._call_api(
                "POST",
                f"/repos/{validated_repo}/git/commits",
                json={
                    "message": self._commit_message(f"Initialize {branch_name} for governed ticket-to-PR delivery"),
                    "tree": tree_sha,
                    "parents": [base_sha],
                },
            ),
        )
        commit_sha = commit.get("sha")
        if not isinstance(commit_sha, str) or not commit_sha:
            raise ValueError("GitHub empty commit creation returned no commit SHA")
        response = await self._call_api(
            "POST",
            f"/repos/{validated_repo}/git/refs",
            json={"ref": self._ref_to_git_ref(branch_name), "sha": commit_sha},
        )
        return self._parse_json_object(response)

    @redacting
    async def get_branch(self, owner_repo: str, branch: str) -> dict[str, Any] | None:
        """Read one branch ref; return ``None`` when the branch does not exist."""
        validated_repo = _validate_owner_repo(owner_repo, "branch")
        branch_name = _validate_branch_ref(branch, "branch read")
        encoded_branch = quote(branch_name, safe="/")
        try:
            response = await self._call_api("GET", f"/repos/{validated_repo}/git/ref/heads/{encoded_branch}")
        except GitHubNotFoundError:
            await self.get_repository(validated_repo)
            return None
        return self._parse_json_object(response)

    @redacting
    async def get_repository(self, owner_repo: str) -> dict[str, Any]:
        """Read one repository's metadata by ``owner/name``."""
        validated_repo = _validate_owner_repo(owner_repo, "repo")
        response = await self._call_api("GET", f"/repos/{validated_repo}")
        return self._parse_json_object(response)

    @redacting
    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        handlers: dict[str, Callable[[ConnectorQuery], Awaitable[ConnectorResult]]] = {
            "repos": self._query_repos,
            "repo": self._query_repo,
            "ref": self._query_ref,
            "branches": self._query_branches,
            "file": self._query_file,
            "tree": self._query_tree,
            "pulls": self._query_pulls,
            "pull": self._query_pull,
            "pr_commits": self._query_pr_commits,
            "pr_files": self._query_pr_files,
            "commit_files": self._query_commit_files,
            "compare_files": self._query_compare_files,
            "issues": self._query_issues,
            "issue": self._query_issue,
            "labels": self._query_labels,
            "milestones": self._query_milestones,
            "issue_comments": self._query_issue_comments,
            "issue_events": self._query_issue_events,
            "assignees": self._query_assignees,
            "timeline": self._query_timeline,
            "pr_diff": self._query_pr_diff,
            "pull_reviews": self._query_pr_reviews,
            "checks": self._query_checks,
            "search_issues": self._query_search_issues,
            "rate_limit": self._query_rate_limit,
            "branch_protection": self._query_branch_protection,
        }
        handler = handlers.get(q.resource)
        if handler is None:
            raise ValueError(f"Unsupported GitHub resource: {q.resource!r}")
        return await handler(q)

    async def _query_repos(self, q: ConnectorQuery) -> ConnectorResult:
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        r = await self._call_api("GET", "/user/repos", params=params)
        data: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(data, r)

    async def _query_repo(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "repo"), "repo")
        r = await self._call_api("GET", f"/repos/{owner_repo}")
        return self._result([self._parse_json_object(r)], r)

    async def _query_ref(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "ref"), "ref")
        ref = validate_code_source_ref(self._require_filter(q.filters, "ref", "ref"))
        r = await self._call_api("GET", f"/repos/{owner_repo}/commits/{quote(ref, safe='/')}")
        info = self._parse_json_object(r)
        return self._result([{"ref": ref, "sha": info.get("sha")}], r)

    async def _query_branches(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "branches"), "branches")
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        r = await self._call_api("GET", f"/repos/{owner_repo}/branches", params=params)
        branches: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(branches, r)

    async def _query_file(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "file")
        path = _validate_path(self._require_filter(q.filters, "path", "file"), "file")
        ref = q.filters.get("ref", "main")
        r = await self._call_api("GET", f"/repos/{owner_repo}/contents/{path}", params={"ref": ref})
        info = self._parse_json_object(r)
        _decode_read_content(info)
        return self._result([info], r)

    async def _query_tree(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "tree")
        path_filter = _validate_path(q.filters["path"], "tree") if "path" in q.filters else None
        ref = q.filters.get("ref", "main")
        tree_sha = await self._resolve_commit_sha(owner_repo, ref, "tree")
        tree_params: dict[str, Any] = {}
        if q.filters.get("recursive", True):
            tree_params["recursive"] = "1"
        tree_r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/git/trees/{tree_sha}",
            params=tree_params,
        )
        body = self._parse_json_object(tree_r)
        entries: list[dict[str, Any]] = cast("list[dict[str, Any]]", body.get("tree", []))
        if path_filter is not None:
            path_prefix = path_filter.rstrip("/") + "/"
            entries = [e for e in entries if e.get("path", "").startswith(path_prefix)]
        page, next_cursor = bounded_page(entries, q.cursor, q.limit)
        return self._result(page, tree_r, total=len(entries), next_cursor=next_cursor)

    async def _query_pulls(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "pulls"), "pulls")
        state = q.filters.get("state", "open")
        params: dict[str, Any] = {"state": state, "per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        for key in ("sort", "direction", "base", "head"):
            if key in q.filters:
                value = q.filters[key]
                if not isinstance(value, str) or not value:
                    raise ValueError(f"GitHub pulls query filter {key!r} must be a non-empty string")
                params[key] = value
        r = await self._call_api("GET", f"/repos/{owner_repo}/pulls", params=params)
        prs: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(prs, r)

    async def _query_pull(self, q: ConnectorQuery) -> ConnectorResult:
        """Fetch a single PR object (title/state/merged/html_url — FAR-737 badge enrichment)."""
        owner_repo = self._require_filter(q.filters, "repo", "pull")
        pull_number = validate_code_source_number(self._require_filter(q.filters, "pull_number", "pull"))
        r = await self._call_api("GET", f"/repos/{owner_repo}/pulls/{pull_number}")
        return self._result([self._parse_json(r)], r)

    async def _query_pr_commits(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "pr_commits")
        pull_number = self._require_filter(q.filters, "pull_number", "pr_commits")
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/pulls/{pull_number}/commits",
            params={"per_page": q.limit},
        )
        commits: list[dict[str, Any]] = self._parse_json(r)
        return self._result(commits, r, total=len(commits))

    async def _query_pr_files(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "pr_files")
        pull_number = self._require_filter(q.filters, "pull_number", "pr_files")
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/pulls/{pull_number}/files",
            params=params,
        )
        files: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(files, r)

    async def _commit_tree_map(
        self,
        owner_repo: str,
        commit_sha: str,
        resource: str,
    ) -> tuple[dict[str, tuple[str, str]], bool, httpx.Response]:
        commit_r = await self._call_api("GET", f"/repos/{owner_repo}/git/commits/{commit_sha}")
        commit_body = self._parse_json_object(commit_r)
        tree = commit_body.get("tree")
        tree_sha = tree.get("sha") if isinstance(tree, dict) else None
        if not isinstance(tree_sha, str) or _PINNED_COMMIT_SHA_RE.fullmatch(tree_sha.lower()) is None:
            raise ValueError(f"GitHub {resource} commit response has no valid tree SHA")
        tree_r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/git/trees/{tree_sha.lower()}",
            params={"recursive": "1"},
        )
        tree_body = self._parse_json_object(tree_r)
        entries = tree_body.get("tree")
        if entries is None:
            entries = []
        if not isinstance(entries, list):
            raise ValueError(f"GitHub {resource} tree response 'tree' is not a list")
        paths: dict[str, tuple[str, str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"GitHub {resource} tree entry is not an object")
            entry_type = entry.get("type")
            if entry_type == "tree":
                continue
            if entry_type not in ("blob", "commit"):
                raise ValueError(f"GitHub {resource} tree entry has unknown type")
            path = _normalise_commit_file_path(entry.get("path"), resource)
            sha = entry.get("sha")
            if not isinstance(sha, str) or not sha:
                raise ValueError(f"GitHub {resource} tree entry has no sha")
            mode = entry.get("mode")
            if mode is not None and not isinstance(mode, str):
                raise ValueError(f"GitHub {resource} tree entry has an invalid mode")
            paths[path] = (mode or "", sha)
        return paths, tree_body.get("truncated") is True, tree_r

    async def _query_compare_files(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "compare_files"), "compare_files")
        base_sha = _validate_pinned_commit_sha(self._require_filter(q.filters, "base", "compare_files"), "compare_files")
        head_sha = _validate_pinned_commit_sha(self._require_filter(q.filters, "head", "compare_files"), "compare_files")
        compare_r = await self._call_api("GET", f"/repos/{owner_repo}/compare/{base_sha}...{head_sha}")
        compare_body = self._parse_json_object(compare_r)
        merge_base = compare_body.get("merge_base_commit")
        merge_base_raw = merge_base.get("sha") if isinstance(merge_base, dict) else None
        merge_base_sha = _validate_pinned_commit_sha(merge_base_raw, "compare_files")
        merge_base_paths, merge_base_truncated, _ = await self._commit_tree_map(owner_repo, merge_base_sha, "compare_files")
        head_paths, head_truncated, head_response = await self._commit_tree_map(owner_repo, head_sha, "compare_files")
        changed = sorted(path for path in set(merge_base_paths) | set(head_paths) if merge_base_paths.get(path) != head_paths.get(path))
        records = [{"path": path} for path in changed]
        page, next_cursor = bounded_page(records, q.cursor, q.limit)
        return self._result(
            page,
            head_response,
            total=len(records),
            next_cursor=next_cursor,
            metadata={
                "files_truncated": merge_base_truncated or head_truncated,
                "base_sha": base_sha,
                "merge_base_sha": merge_base_sha,
                "head_sha": head_sha,
                "commit_sha": head_sha,
            },
        )

    async def _query_commit_files(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = _validate_owner_repo(self._require_filter(q.filters, "repo", "commit_files"), "commit_files")
        ref = validate_code_source_ref(_validate_git_ref(self._require_filter(q.filters, "ref", "commit_files"), "commit_files"))
        r = await self._call_api("GET", f"/repos/{owner_repo}/commits/{quote(ref, safe='/')}")
        body = self._parse_json_object(r)
        raw_files = body.get("files")
        if raw_files is None:
            raw_file_list: list[Any] = []
        elif isinstance(raw_files, list):
            raw_file_list = raw_files
        else:
            raise ValueError("GitHub commit_files response 'files' is not a list")
        records: list[dict[str, Any]] = []
        for entry in raw_file_list:
            if not isinstance(entry, dict):
                raise ValueError("GitHub commit_files response 'files' entry is not an object")
            path = _normalise_commit_file_path(entry.get("filename"), "commit_files")
            previous_raw = entry.get("previous_filename")
            previous = _normalise_commit_file_path(previous_raw, "commit_files") if previous_raw is not None else None
            records.append(
                {
                    "path": path,
                    "status": entry.get("status") if isinstance(entry.get("status"), str) else None,
                    "previous_path": previous,
                    "additions": entry.get("additions") if isinstance(entry.get("additions"), int) else None,
                    "deletions": entry.get("deletions") if isinstance(entry.get("deletions"), int) else None,
                    "changes": entry.get("changes") if isinstance(entry.get("changes"), int) else None,
                }
            )
        page, next_cursor = bounded_page(records, q.cursor, q.limit)
        truncated = len(raw_file_list) >= _COMMIT_FILES_RESPONSE_CAP
        return self._result(
            page,
            r,
            total=len(records),
            next_cursor=next_cursor,
            metadata={"files_truncated": truncated, "commit_sha": body.get("sha")},
        )

    async def _query_issues(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "issues")
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        for key in ("state", "labels", "sort", "direction", "milestone", "assignee", "since"):
            if key in q.filters:
                params[key] = q.filters[key]
        r = await self._call_api("GET", f"/repos/{owner_repo}/issues", params=params)
        issues: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(issues, r)

    async def _query_issue(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "issue")
        issue_number = self._require_filter(q.filters, "issue_number", "issue")
        r = await self._call_api("GET", f"/repos/{owner_repo}/issues/{issue_number}")
        return self._result([self._parse_json(r)], r)

    async def _query_labels(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "labels")
        r = await self._call_api("GET", f"/repos/{owner_repo}/labels", params={"per_page": q.limit})
        labels: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(labels, r)

    async def _query_milestones(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "milestones")
        params = {"per_page": q.limit}
        if "state" in q.filters:
            params["state"] = q.filters["state"]
        if "sort" in q.filters:
            params["sort"] = q.filters["sort"]
        if "direction" in q.filters:
            params["direction"] = q.filters["direction"]
        r = await self._call_api("GET", f"/repos/{owner_repo}/milestones", params=params)
        milestones: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(milestones, r)

    async def _query_issue_comments(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "issue_comments")
        issue_number = self._require_filter(q.filters, "issue_number", "issue_comments")
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/issues/{issue_number}/comments",
            params={"per_page": q.limit},
        )
        comments: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(comments, r)

    async def _query_issue_events(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "issue_events")
        issue_number = self._require_filter(q.filters, "issue_number", "issue_events")
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/issues/{issue_number}/events",
            params={"per_page": q.limit},
        )
        events: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(events, r)

    async def _query_assignees(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "assignees")
        r = await self._call_api("GET", f"/repos/{owner_repo}/assignees", params={"per_page": q.limit})
        assignees: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(assignees, r)

    async def _query_timeline(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "timeline")
        issue_number = self._require_filter(q.filters, "issue_number", "timeline")
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/issues/{issue_number}/timeline",
            params={"per_page": q.limit},
        )
        timeline: list[dict[str, Any]] = self._parse_json(r)
        return self._paginated_result(timeline, r)

    async def _query_pr_diff(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "pr_diff")
        pull_number = self._require_filter(q.filters, "pull_number", "pr_diff")
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/pulls/{pull_number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        return self._result([{"diff": r.text}], r, total=1)

    async def _query_pr_reviews(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "pull_reviews")
        pull_number = self._require_filter(q.filters, "pull_number", "pull_reviews")
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/pulls/{pull_number}/reviews",
            params=params,
        )
        reviews = self._parse_json(r)
        return self._paginated_result(reviews, r)

    async def _query_checks(self, q: ConnectorQuery) -> ConnectorResult:
        owner_repo = self._require_filter(q.filters, "repo", "checks")
        ref = validate_code_source_ref(self._require_filter(q.filters, "ref", "checks"))
        params: dict[str, Any] = {"per_page": q.limit}
        page = _cursor_page(q.cursor)
        if page is not None:
            params["page"] = page
        r = await self._call_api(
            "GET",
            f"/repos/{owner_repo}/commits/{quote(ref, safe='/')}/check-runs",
            params=params,
        )
        body = self._parse_json_object(r)
        checks = cast(list[dict[str, Any]], body.get("check_runs", []))
        return self._paginated_result(checks, r)

    async def _query_search_issues(self, q: ConnectorQuery) -> ConnectorResult:
        search_query = self._require_filter(q.filters, "q", "search_issues")
        params = {"q": search_query, "per_page": q.limit}
        for key in ("sort", "order", "state", "labels", "assignee", "created", "updated"):
            if key in q.filters:
                params[key] = q.filters[key]
        r = await self._call_api("GET", "/search/issues", params=params)
        body = self._parse_json_object(r)
        items = cast("list[dict[str, Any]]", body.get("items", []))
        links = _parse_link_header(r)
        return self._result(items, r, total=_search_total(body), next_cursor=links.get("next"))

    async def _query_rate_limit(self, _q: ConnectorQuery) -> ConnectorResult:
        r = await self._call_api("GET", "/rate_limit")
        body = self._parse_json_object(r)
        resources = cast(dict[str, Any], body.get("resources", {}))
        return self._result([resources], r, total=1)

    async def _query_branch_protection(self, q: ConnectorQuery) -> ConnectorResult:
        """Read a branch's protection; report whether our check is required.

        The result record is the structured enforced-versus-advisory dict built
        by :func:`farna.connectors.required_check.build_enforcement_record`. A branch with no protection rule
        (GitHub's ``404 {"message": "Branch not protected"}``) is a legitimate
        "advisory" answer, not an error; any other 404, or a 403 from a token
        without branch-protection read permission, propagates so the caller
        never mistakes an unreadable config for "not enforced".
        """
        owner_repo = _validate_owner_repo(
            self._require_filter(q.filters, "repo", "branch_protection"),
            "branch_protection",
        )
        branch = self._require_filter(q.filters, "branch", "branch_protection")
        if not branch:
            raise ValueError("GitHub branch_protection query requires a non-empty 'branch' filter")
        context = q.filters.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError("GitHub branch_protection query filter 'context' must be a non-empty string")
        enforcement, response = await self._read_required_check_enforcement(owner_repo, branch, context)
        if response is None:
            return ConnectorResult(records=[enforcement], total=1)
        return self._result([enforcement], response, total=1)

    async def _read_required_check_enforcement(
        self,
        owner_repo: str,
        branch: str,
        context: str,
    ) -> tuple[dict[str, Any], httpx.Response | None]:
        """Read branch protection; return (enforcement dict, response-or-None).

        ``response`` is ``None`` only for the "branch is not protected" 404, so
        a caller building a ``ConnectorResult`` can attach rate-limit metadata
        when there is a real response and skip it when there is not.

        A 200 whose body cannot be interpreted (not an object, or
        ``required_status_checks`` present but neither an object nor null) is
        reported as ``state="unknown"`` rather than being downgraded to advisory
        — an unreadable config is unknown, never "not enforced".
        """
        encoded_branch = quote(branch, safe="")
        connector_type = self.connector_type.value
        try:
            response = await self._call_api(
                "GET",
                f"/repos/{owner_repo}/branches/{encoded_branch}/protection",
            )
        except GitHubNotFoundError as exc:
            if _BRANCH_NOT_PROTECTED_MARKER not in str(exc).lower():
                raise
            return (
                build_enforcement_record(
                    context=context,
                    branch=branch,
                    connector_type=connector_type,
                    protected=False,
                    status_checks_required=False,
                    required_contexts=[],
                    required_checks=[],
                    satisfiable_contexts=[],
                ),
                None,
            )
        body = self._parse_json(response)
        if not isinstance(body, dict):
            return unreadable_protection_record(context, branch, connector_type=connector_type), response
        required_checks = body.get("required_status_checks")
        if required_checks is not None and not isinstance(required_checks, dict):
            return unreadable_protection_record(context, branch, connector_type=connector_type), response
        required_contexts, raw_checks, satisfiable = _required_status_check_contexts(required_checks)
        return (
            build_enforcement_record(
                context=context,
                branch=branch,
                connector_type=connector_type,
                protected=True,
                status_checks_required=isinstance(required_checks, dict),
                required_contexts=required_contexts,
                required_checks=raw_checks,
                satisfiable_contexts=satisfiable,
            ),
            response,
        )

    def _require_write_filter(self, data: dict[str, Any], key: str, resource: str) -> str:
        """Get a required write field or raise a descriptive ValueError."""
        if key not in data:
            raise ValueError(f"GitHub {resource} write requires '{key}' in data")
        value = data[key]
        if not isinstance(value, str):
            raise ValueError(f"GitHub {resource} write field '{key}' must be a string")
        return value

    def _require_string_list(self, data: dict[str, Any], key: str, resource: str) -> list[str]:
        """Get a required non-empty list of strings or raise a descriptive ValueError."""
        if key not in data:
            raise ValueError(f"GitHub {resource} write requires '{key}' in data")
        value = data[key]
        if not isinstance(value, list) or not value or any(not isinstance(item, str) for item in value):
            raise ValueError(f"GitHub {resource} write field '{key}' must be a non-empty list of strings")
        return value

    def _write_body(self, data: dict[str, Any], required: dict[str, str], optional: tuple[str, ...]) -> dict[str, Any]:
        """Build a write body from required fields (validated) plus present optional fields."""
        body: dict[str, Any] = {}
        for key, resource in required.items():
            body[key] = self._require_write_filter(data, key, resource)
        for key in optional:
            if key in data:
                body[key] = data[key]
        return body

    async def _post_subresource(
        self,
        owner_repo: str,
        entity: str,
        item_number: str,
        subpath: str,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST a write to a GitHub item sub-resource and parse the JSON response."""
        r = await self._call_api(
            "POST",
            f"/repos/{owner_repo}/{entity}/{item_number}/{subpath}",
            json=body,
            headers=headers,
        )
        return self._parse_json_object(r)

    @redacting
    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        handlers: dict[str, Callable[[ConnectorPayload], Awaitable[dict[str, Any]]]] = {
            "commit": self._write_commit,
            "files": self._write_commit,
            "file": self._write_file,
            "issue": self._write_issue,
            "issue_update": self._write_issue_update,
            "issue_comment": self._write_issue_comment,
            "issue_label": self._write_issue_label,
            "issue_reaction": self._write_issue_reaction,
            "label": self._write_label,
            "milestone": self._write_milestone,
            "pr": self._write_pr,
            "pr_review": self._write_pr_review,
            "pr_comment": self._write_pr_comment,
            "pr_update": self._write_pr_update,
            "pr_merge": self._write_pr_merge,
            "pr_review_request": self._write_pr_review_request,
            "pr_label": self._write_pr_label,
            "issue_assign": self._write_issue_assign,
            "commit_status": self._write_commit_status,
            "branch": self._write_branch,
        }
        handler = handlers.get(payload.resource)
        if handler is None:
            raise ValueError(f"Unsupported GitHub write resource: {payload.resource!r}")
        return await handler(payload)

    def _require_commit_actions(self, data: dict[str, Any], resource: str) -> list[Any]:
        """Get the required non-empty 'actions' list for a batch commit."""
        actions = data.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValueError(f"GitHub resource {resource!r} requires a non-empty 'actions' list")
        return actions

    def _require_commit_ref(self, data: dict[str, Any], resource: str) -> str:
        """Get the target ref/branch for a batch commit (default 'main')."""
        ref = data.get("ref", data.get("branch", "main"))
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"GitHub resource {resource!r} requires a non-empty 'ref' or 'branch'")
        return ref

    def _require_commit_message(self, data: dict[str, Any], resource: str) -> str:
        """Get the commit message for a batch commit (default 'Update via Farna Control')."""
        message = data.get("message", "Update via Farna Control")
        if not isinstance(message, str) or not message:
            raise ValueError(f"GitHub resource {resource!r} requires a non-empty 'message'")
        return message

    def _validate_commit_actions(self, actions: list[Any], resource: str) -> set[str]:
        """Validate batch-commit actions, returning the set of targeted paths.

        Each action must be an object with a known action type, a relative
        ``path`` (``previous_path`` for moves), and string ``content`` for
        create/update actions. No path may be targeted more than once.
        """
        targeted_paths: set[str] = set()
        for action in actions:
            self._validate_commit_action(action, resource)
            action_type = action["action"]
            path = action["path"]
            targets: tuple[str, ...] = (action["previous_path"], path) if action_type == "move" else (path,)
            for targeted in targets:
                if targeted in targeted_paths:
                    raise ValueError(
                        f"GitHub resource {resource!r}: path {targeted!r} is targeted more than once by the batch",
                    )
                targeted_paths.add(targeted)
        return targeted_paths

    def _validate_commit_action(self, action: Any, resource: str) -> None:
        """Validate a single batch-commit action in place."""
        if not isinstance(action, dict):
            raise ValueError(f"GitHub resource {resource!r}: each action must be an object")
        action_type = action.get("action")
        if action_type not in _COMMIT_ACTIONS:
            raise ValueError(
                f"GitHub resource {resource!r}: action {action_type!r} must be one of {sorted(_COMMIT_ACTIONS)}",
            )
        path = action.get("path")
        if not isinstance(path, str) or not path:
            raise ValueError(f"GitHub resource {resource!r}: each action requires 'path'")
        _validate_path(path, resource)
        if action_type == "move":
            previous_path = action.get("previous_path")
            if not isinstance(previous_path, str) or not previous_path:
                raise ValueError(f"GitHub resource {resource!r}: move action requires 'previous_path'")
            _validate_path(previous_path, resource)
        if action_type not in {"move", "delete"} and not isinstance(action.get("content"), str):
            raise ValueError(
                f"GitHub resource {resource!r}: action {action_type!r} requires string 'content'",
            )

    async def _write_commit(self, payload: ConnectorPayload) -> dict[str, Any]:
        resource = payload.resource
        owner_repo = self._require_write_filter(payload.data, "repo", resource)
        actions = self._require_commit_actions(payload.data, resource)
        ref = self._require_commit_ref(payload.data, resource)
        message = self._require_commit_message(payload.data, resource)
        self._validate_commit_actions(actions, resource)
        base_sha = await self._resolve_commit_sha(owner_repo, ref, resource)
        tree_entries = await self._build_tree_entries(actions, owner_repo, ref)
        tree_sha = await self._create_tree(owner_repo, base_sha, tree_entries)
        commit_sha = await self._create_commit(owner_repo, message, tree_sha, base_sha)
        ref_response = await self._update_ref(owner_repo, ref, commit_sha)
        return self._parse_json_object(ref_response)

    async def _build_tree_entries(
        self,
        actions: list[Any],
        owner_repo: str,
        ref: str,
    ) -> list[dict[str, Any]]:
        """Turn batch actions into Git tree entries, creating blobs as needed."""
        tree_entries: list[dict[str, Any]] = []
        for action in actions:
            tree_entries.extend(await self._build_tree_entry(action, owner_repo, ref))
        return tree_entries

    async def _build_tree_entry(self, action: dict[str, Any], owner_repo: str, ref: str) -> list[dict[str, Any]]:
        """Build the Git tree entries for a single commit action.

        ``delete`` removes the old path; ``move`` deletes the old path and adds
        the content read from it under the new path; create/update add a blob
        for the path with the supplied content.
        """
        action_type = action["action"]
        path = action["path"]
        if action_type == "delete":
            return [self._tree_blob_entry(path, None)]
        if action_type == "move":
            previous_path = action["previous_path"]
            content = await self._read_file_text(owner_repo, previous_path, ref)
            return [
                self._tree_blob_entry(previous_path, None),
                self._tree_blob_entry(path, await self._create_blob(owner_repo, content)),
            ]
        blob_sha = await self._create_blob(owner_repo, action["content"])
        return [self._tree_blob_entry(path, blob_sha)]

    @staticmethod
    def _tree_blob_entry(path: str, sha: str | None) -> dict[str, Any]:
        """Build a single Git tree blob entry dict."""
        return {"path": path, "mode": "100644", "type": "blob", "sha": sha}

    async def _write_branch(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "branch")
        branch = payload.data.get("branch")
        if not isinstance(branch, str) or not branch.strip():
            raise ValueError("GitHub branch creation requires a non-empty 'branch' name")
        from_ref = payload.data.get("from_ref", payload.data.get("ref", "main"))
        return cast(dict[str, Any], await self.create_branch(owner_repo, branch, from_ref=from_ref))

    async def _write_file(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "file")
        path = _validate_path(self._require_write_filter(payload.data, "path", "file"), "file")
        body: dict[str, Any] = {
            "message": self._commit_message(payload.data.get("message") or "Update via Farna Control"),
            "content": _encode_write_content(payload.data, "file"),
        }
        if "sha" in payload.data:
            body["sha"] = payload.data["sha"]
        r = await self._call_api("PUT", f"/repos/{owner_repo}/contents/{path}", json=body)
        return self._parse_json_object(r)

    async def _write_issue(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue")
        issue_body = self._write_body(
            payload.data,
            {"title": "issue"},
            ("body", "labels", "assignees", "milestone"),
        )
        r = await self._call_api("POST", f"/repos/{owner_repo}/issues", json=issue_body)
        return self._parse_json_object(r)

    async def _write_issue_update(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue_update")
        issue_number = self._require_write_filter(payload.data, "issue_number", "issue_update")
        update_body: dict[str, Any] = {}
        for key in ("state", "title", "body", "labels", "milestone"):
            if key in payload.data:
                update_body[key] = payload.data[key]
        r = await self._call_api("PATCH", f"/repos/{owner_repo}/issues/{issue_number}", json=update_body)
        return self._parse_json_object(r)

    async def _write_issue_comment(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue_comment")
        issue_number = self._require_write_filter(payload.data, "issue_number", "issue_comment")
        return await self._post_subresource(
            owner_repo,
            "issues",
            issue_number,
            "comments",
            {"body": self._require_write_filter(payload.data, "body", "issue_comment")},
        )

    async def _write_issue_label(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue_label")
        issue_number = self._require_write_filter(payload.data, "issue_number", "issue_label")
        return await self._post_subresource(
            owner_repo,
            "issues",
            issue_number,
            "labels",
            {"labels": self._require_string_list(payload.data, "labels", "issue_label")},
        )

    async def _write_issue_reaction(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue_reaction")
        issue_number = self._require_write_filter(payload.data, "issue_number", "issue_reaction")
        return await self._post_subresource(
            owner_repo,
            "issues",
            issue_number,
            "reactions",
            {"content": self._require_write_filter(payload.data, "content", "issue_reaction")},
            headers={"Accept": "application/vnd.github.squirrel-girl-preview+json"},
        )

    async def _write_label(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "label")
        label_body = self._write_body(payload.data, {"name": "label", "color": "label"}, ("description",))
        r = await self._call_api("POST", f"/repos/{owner_repo}/labels", json=label_body)
        return self._parse_json_object(r)

    async def _write_milestone(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "milestone")
        milestone_body = self._write_body(payload.data, {"title": "milestone"}, ("description", "due_on"))
        r = await self._call_api("POST", f"/repos/{owner_repo}/milestones", json=milestone_body)
        return self._parse_json_object(r)

    async def _write_pr(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr")
        pr_body = self._write_body(
            payload.data,
            {"title": "pr", "head": "pr", "base": "pr"},
            ("body", "draft", "maintainer_can_modify"),
        )
        r = await self._call_api("POST", f"/repos/{owner_repo}/pulls", json=pr_body)
        return self._parse_json_object(r)

    async def _write_pr_review(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_review")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_review")
        event = self._require_write_filter(payload.data, "event", "pr_review")
        if event not in _REVIEW_EVENTS:
            raise ValueError(f"GitHub pr_review 'event' must be one of APPROVE, REQUEST_CHANGES, COMMENT; got {event!r}")
        review_body = self._write_body(payload.data, {}, ("comments",))
        review_body["event"] = event
        review_body["body"] = payload.data.get("body", "")
        return await self._post_subresource(
            owner_repo,
            "pulls",
            pull_number,
            "reviews",
            review_body,
        )

    async def _write_pr_comment(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_comment")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_comment")
        body_value = self._require_write_filter(payload.data, "body", "pr_comment")
        return await self._post_subresource(
            owner_repo,
            "pulls",
            pull_number,
            "comments",
            {"body": body_value},
        )

    async def _write_pr_update(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_update")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_update")
        update: dict[str, Any] = {}
        for key in ("title", "body", "state", "base"):
            if key in payload.data:
                update[key] = payload.data[key]
        r = await self._call_api("PATCH", f"/repos/{owner_repo}/pulls/{pull_number}", json=update)
        return self._parse_json_object(r)

    async def _write_pr_merge(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_merge")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_merge")
        merge_body: dict[str, Any] = {}
        for key in ("commit_title", "commit_message", "merge_method", "sha"):
            if key in payload.data:
                value = payload.data[key]
                if key == "commit_message" and isinstance(value, str):
                    value = self._commit_message(value)
                merge_body[key] = value
        r = await self._call_api("PUT", f"/repos/{owner_repo}/pulls/{pull_number}/merge", json=merge_body)
        return self._parse_json_object(r)

    async def _write_pr_review_request(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_review_request")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_review_request")
        request_body = self._optional_reviewer_lists(payload.data)
        return await self._post_subresource(
            owner_repo,
            "pulls",
            pull_number,
            "requested_reviewers",
            request_body,
        )

    async def _write_pr_label(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "pr_label")
        pull_number = self._require_write_filter(payload.data, "pull_number", "pr_label")
        return await self._post_subresource(
            owner_repo,
            "issues",
            pull_number,
            "labels",
            {"labels": self._require_string_list(payload.data, "labels", "pr_label")},
        )

    async def _write_issue_assign(self, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = self._require_write_filter(payload.data, "repo", "issue_assign")
        issue_number = self._require_write_filter(payload.data, "issue_number", "issue_assign")
        return await self._post_subresource(
            owner_repo,
            "issues",
            issue_number,
            "assignees",
            {"assignees": self._require_string_list(payload.data, "assignees", "issue_assign")},
        )

    async def _write_commit_status(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Publish a Farna Control verdict as a commit status.

        The status is published under the stable :data:`REQUIRED_CHECK_CONTEXT`
        (or a caller-supplied ``context``) so a repository's branch-protection
        rule can require it. When ``branch`` is supplied the method also reads
        that branch's protection and returns ``enforcement``, so the caller can
        display enforced versus advisory without a second call.

        Every input is validated BEFORE the network write, so a malformed
        payload never publishes a status. When ``branch`` is supplied the
        protection read happens before the publish as well: a token that may
        write statuses but not read branch protection must fail before the
        status is posted, never after a real side effect (which a retry would
        duplicate).
        """
        data = payload.data
        owner_repo = _validate_owner_repo(
            self._require_write_filter(data, "repo", "commit_status"),
            "commit_status",
        )
        sha = _validate_commit_sha(
            self._require_write_filter(data, "sha", "commit_status"),
            "commit_status",
        )
        state = self._require_write_filter(data, "state", "commit_status")
        if state not in _VERDICT_STATES:
            raise ValueError(f"GitHub commit_status 'state' must be one of {sorted(_VERDICT_STATES)}; got {state!r}")
        context = data.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError("GitHub commit_status 'context' must be a non-empty string")
        branch = data.get("branch")
        if branch is not None and (not isinstance(branch, str) or not branch):
            raise ValueError("GitHub commit_status 'branch' must be a non-empty string when supplied")
        body: dict[str, Any] = {"state": state, "context": context}
        if "description" in data:
            if not isinstance(data["description"], str):
                raise ValueError("GitHub commit_status 'description' must be a string")
            body["description"] = data["description"]
        if "target_url" in data:
            if not isinstance(data["target_url"], str):
                raise ValueError("GitHub commit_status 'target_url' must be a string")
            body["target_url"] = data["target_url"]
        enforcement: dict[str, Any] | None = None
        if branch is not None:
            enforcement, _ = await self._read_required_check_enforcement(owner_repo, branch, context)
        response = await self._call_api("POST", f"/repos/{owner_repo}/statuses/{sha}", json=body)
        published = self._parse_json_object(response)
        result: dict[str, Any] = {
            "check": {
                "context": context,
                "state": state,
                "description": body.get("description", ""),
                "sha": sha,
                "target_url": body.get("target_url"),
                "status_id": published.get("id"),
                "url": published.get("url"),
            },
        }
        if enforcement is not None:
            result["enforcement"] = enforcement
        return result

    def _optional_reviewer_lists(self, data: dict[str, Any]) -> dict[str, Any]:
        """Build the reviewers/team_reviewers request body, requiring at least one."""
        reviewers = data.get("reviewers")
        team_reviewers = data.get("team_reviewers")
        if not reviewers and not team_reviewers:
            raise ValueError("GitHub pr_review_request write requires 'reviewers' or 'team_reviewers' in data")
        request_body: dict[str, Any] = {}
        if reviewers:
            request_body["reviewers"] = self._require_string_list(data, "reviewers", "pr_review_request")
        if team_reviewers:
            request_body["team_reviewers"] = self._require_string_list(data, "team_reviewers", "pr_review_request")
        return request_body
