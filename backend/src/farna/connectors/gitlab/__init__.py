"""GitLabConnector — async GitLab API connector via REST API v4."""

import asyncio
import base64
import contextlib
import json
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, cast
from urllib.parse import quote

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
    should_retry_network,
    should_retry_status,
)
from farna.connectors.base import (
    ConnectorBase,
    ConnectorPartialWriteError,
    ConnectorPayload,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
    validate_code_source_number,
    validate_code_source_ref,
)
from farna.connectors.required_check import (
    REQUIRED_CHECK_CONTEXT,
    VERDICT_STATES,
    build_enforcement_record,
    json_list,
    json_object,
    optional_string_field,
    unreadable_protection_record,
    validate_commit_sha,
)
from farna.connectors.rest.injected_transport import injected_transport_client
from farna.connectors.security import CredentialRedactor, redacting
from farna.core.ssrf import pinned_async_client_sync

_GITLAB_API = "https://gitlab.com/api/v4"

REQUIRED_SCOPES = frozenset({"read_api", "write_repository", "api"})

# GitLab's ``api`` scope grants full API access, subsuming the read and
# repository-write scopes — a token declaring ``api`` satisfies them all.
_SCOPE_SUPERSETS: dict[str, frozenset[str]] = {
    "api": frozenset({"read_api", "write_repository"}),
}

# GitLab RateLimit-* headers reported on API responses
_RATE_LIMIT_HEADERS = (
    "RateLimit-Limit",
    "RateLimit-Remaining",
    "RateLimit-Observed",
    "RateLimit-Reset",
    "RateLimit-ResetTime",
)

# Preferred headers (epoch seconds) for the quota-reset retry delay, in order.
_RATE_LIMIT_RESET_HEADERS = ("RateLimit-ResetTime", "RateLimit-Reset")

# Retry/backoff configuration (canonical values live in _retry_headers)
_RETRYABLE_STATUSES = RETRYABLE_STATUSES
_MAX_RETRIES = MAX_RETRIES
_MAX_DELAY = MAX_DELAY

# Actions accepted by the Commits API for multi-file (batch) operations
_COMMIT_ACTIONS = frozenset({"create", "update", "delete", "move", "chmod"})

# Formal review decisions accepted by the ``mr_review`` write resource. GitLab
# has no native "request changes" state: an approval is withdrawn and the reason
# recorded as a note, which is the formal equivalent (see ``_write_mr_review``).
_MR_REVIEW_DECISIONS = frozenset({"approve", "request_changes"})

# GitLab commit-status states are lowercase verbs and name the failing verdict
# ``failed``, where Farna's binary verdict vocabulary uses ``failure``.
_GITLAB_STATUS_STATES: dict[str, str] = {"success": "success", "failure": "failed"}

# Per-operation scope requirements. GitLab PAT scopes are coarse: ``api``
# grants full read/write API access, ``write_repository`` grants repository
# (git + repository-files API) writes, and ``read_api`` is read-only.
# Repository-file writes require ``write_repository`` (the ``api`` superset
# also satisfies them); every other write operation requires ``api``.
_WRITE_SCOPE_REQUIREMENTS: dict[str, str] = {
    "file": "write_repository",
    "files": "write_repository",
    "commit": "write_repository",
    "file_delete": "write_repository",
    "branch": "write_repository",
    "mr": "api",
    "merge_request": "api",
    "mr_comment": "api",
    "mr_note": "api",
    "mr_merge": "api",
    "mr_approve": "api",
    "mr_review": "api",
    "mr_approval_request": "api",
    "mr_labels": "api",
    "issue": "api",
    "issue_update": "api",
    "issue_note": "api",
    "issue_label": "api",
    "label": "api",
    "milestone": "api",
    "pipeline_run": "api",
    "commit_status": "api",
}

# How long declared-scope results are cached before a write re-probes the
# instance. Bounds per-write token-info round-trips to one per window.
_SCOPE_CACHE_TTL = 300.0


def _instance_root(base_url: str) -> str:
    """Derive the GitLab instance root from an API base URL.

    The Doorkeeper token-introspection endpoint (``/oauth/token/info``) lives
    at the instance root, *outside* the versioned API path — i.e.
    ``https://gitlab.com/oauth/token/info`` rather than
    ``https://gitlab.com/api/v4/oauth/token/info``. Strip a trailing
    ``/api/vN`` segment when present so the root is correct for both hosted and
    self-hosted instances (including those mounted under a reverse-proxy path).
    """
    root = base_url.rstrip("/")
    return re.sub(r"/api/v\d+$", "", root) or root


def _effective_scopes(declared: frozenset[str]) -> frozenset[str]:
    """Expand declared scopes through the known superset relations.

    ``api`` implies ``read_api`` and ``write_repository`` on GitLab, so a token
    declaring only ``api`` satisfies all of ``REQUIRED_SCOPES``.
    """
    effective = set(declared)
    for scope in declared:
        effective.update(_SCOPE_SUPERSETS.get(scope, ()))
    return frozenset(effective)


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse Retry-After header from GitLab API response."""
    return parse_retry_after(response)


def _parse_rate_limit_reset(response: httpx.Response) -> float | None:
    """Parse GitLab's rate-limit reset header (epoch seconds) into a retry delay."""
    return parse_rate_limit_reset(response, _RATE_LIMIT_RESET_HEADERS)


def _rate_limit_detail(response: httpx.Response) -> str:
    """Summarise GitLab rate-limit quota headers for error/health detail strings."""
    return format_rate_limit_detail(response, _RATE_LIMIT_HEADERS)


def _rate_limit_metadata(response: httpx.Response) -> dict[str, str | None]:
    """Extract GitLab ``RateLimit-*`` headers into a metadata dict."""
    return extract_rate_limit_metadata(response, _RATE_LIMIT_HEADERS)


def _parse_next_page(response: httpx.Response) -> str | None:
    """Parse the X-Next-Page header for pagination cursor on list endpoints.

    GitLab reports ``X-Next-Page`` (the next page number) on paginated
    responses. Absent or "0" means this is the last page.
    """
    value = response.headers.get("X-Next-Page", "")
    if not value:
        return None
    try:
        page = int(value)
    except (ValueError, TypeError):
        return None
    return str(page) if page > 0 else None


def _parse_next_page_strict(response: httpx.Response) -> tuple[bool, str | None]:
    """Parse ``X-Next-Page`` strictly for fail-closed protection reads.

    Returns ``(valid, next_page)``. An absent or empty header, or ``"0"``,
    means the last page (``valid=True``, ``next_page=None``). Any other
    non-empty value must be a non-negative ASCII integer after stripping
    surrounding whitespace; a malformed value (``"abc"``, ``"-1"``, ``"1.5"``)
    returns ``(False, None)`` so the caller fails closed with
    ``protection_unreadable`` instead of silently truncating the list.
    """
    value = response.headers.get("X-Next-Page", "").strip()
    if not value:
        return True, None
    if not value.isascii() or not value.isdigit():
        return False, None
    page = int(value)
    return True, (str(page) if page > 0 else None)


def _request_id(response: httpx.Response) -> str | None:
    """Read GitLab's ``X-Request-Id`` header for support debugging.

    GitLab tags every API response (including errors) with a request id that
    support can correlate against server logs. Surfacing it on failures makes
    it possible to open a meaningful support ticket.
    """
    value = response.headers.get("X-Request-Id")
    return value or None


def _error_detail(response: httpx.Response, redact: Callable[[str], str]) -> str:
    """Build an error detail string, appending the request id when present.

    ``redact`` scrubs the FULL response body before truncation (FAR-1651):
    truncating first can split a secret in half and leave the surviving
    fragment unrecoverable by the redactor. It is REQUIRED (fail-closed) —
    every caller passes the connector's credential redactor, and a response
    body never reaches a user-visible detail unredacted. The request id suffix
    is header data (never a credential) and is appended after truncation.
    """
    detail = redact(response.text)[:200]
    request_id = _request_id(response)
    if request_id:
        detail = f"{detail} (request_id: {request_id})"
    return detail


def _id_suffix(response: httpx.Response) -> str:
    """Return the `` (request_id: ...)`` suffix for a response, if reported."""
    request_id = _request_id(response)
    return f" (request_id: {request_id})" if request_id else ""


def _validate_path(path: str, resource: str) -> None:
    """Reject path traversal attempts before they reach the GitLab API.

    GitLab validates repository file paths server-side, but a local check
    gives a fast, unambiguous error and prevents ``..`` segments from ever
    being URL-encoded and sent to the repository-files endpoints.
    """
    if not isinstance(path, str) or not path:
        raise ValueError(f"GitLab resource {resource!r} requires a non-empty 'path'")
    if path.startswith(("/", "\\")):
        raise ValueError(f"GitLab resource {resource!r}: path must be relative: {path!r}")
    normalized = path.replace("\\", "/")
    if any(segment == ".." for segment in normalized.split("/")):
        raise ValueError(f"GitLab resource {resource!r}: path traversal blocked: {path!r}")


def _paginate_params(params: dict[str, Any], cursor: str | None) -> None:
    """Add GitLab page param from a pagination cursor, if present."""
    if cursor:
        try:
            params["page"] = int(cursor)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid GitLab pagination cursor: {cursor!r}") from None


def _copy_optional(source: dict[str, Any], target: dict[str, Any], keys: Iterable[str]) -> None:
    """Copy present keys from ``source`` into ``target``, skipping absent ones."""
    for key in keys:
        if key in source:
            target[key] = source[key]


def _safe_json(response: httpx.Response) -> Any:
    """Safely parse JSON response, handling decode errors."""
    try:
        return response.json()
    except json.JSONDecodeError as exc:
        raise ValueError(f"GitLab API invalid response: {exc}") from exc


def _safe_json_object(response: httpx.Response) -> dict[str, Any]:
    return cast("dict[str, Any]", _safe_json(response))


def _single_result(response: httpx.Response) -> ConnectorResult:
    """Build a single-record ConnectorResult carrying rate-limit metadata."""
    return ConnectorResult(records=[_safe_json(response)], metadata={"rate_limit": _rate_limit_metadata(response)})


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff delay (capped at ``_MAX_DELAY``) for a retry attempt."""
    return backoff_delay(attempt)


def _should_retry_status(status_code: int, attempt: int) -> bool:
    """Whether a retryable HTTP status may be retried on this attempt."""
    return should_retry_status(status_code, attempt)


def _should_retry_attempt(attempt: int) -> bool:
    """Whether a transport-level failure may be retried on this attempt."""
    return should_retry_network(attempt)


def _http_error_message(exc: httpx.HTTPStatusError, redact: Callable[[str], str]) -> str:
    """Build the ValueError detail for an HTTPStatusError, adding quota info on 429.

    ``redact`` is REQUIRED (fail-closed, FAR-1651) — the ``redact=None`` escape
    hatch and the ``_identity`` no-op are removed so no GitLab error detail can
    ever reach a user-visible field with the raw response body intact.
    """
    detail = _error_detail(exc.response, redact)
    if exc.response.status_code == 429:
        quota = _rate_limit_detail(exc.response)
        if quota:
            detail = f"{detail} (quota: {quota})"
    return f"GitLab API HTTP {exc.response.status_code}: {detail}"


def _parse_scope_field(raw: Any) -> frozenset[str]:
    """Parse a token-info ``scope``/``scopes`` value into a declared-scope set.

    Accepts a space-delimited string or a list/tuple of scope strings. Anything
    else (``None``, non-collection, empty) yields an empty set.
    """
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(s for s in raw if isinstance(s, str) and s)


_PROJECT_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")


def _validate_project_path(value: str, *, label: str) -> str:
    """Validate a GitLab project path or numeric ID; return it unchanged.

    GitLab resolves a numeric project ID or a slash-separated namespace path.
    Anything else can add or traverse URL path segments once interpolated into
    ``/projects/{encoded}/...``: surrounding or interior whitespace, backslashes,
    empty segments (leading/trailing/doubled ``/``), ``.``/``..`` segments, and
    characters outside GitLab's safe project path set are all rejected.
    """
    if any(char.isspace() for char in value):
        raise ValueError(f"{label} must not contain whitespace: {value!r}")
    if "\\" in value:
        raise ValueError(f"{label} must not contain a backslash: {value!r}")
    if value.isdigit():
        return value
    segments = value.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"{label} must not contain empty, '.' or '..' path segments: {value!r}")
    if any(_PROJECT_SEGMENT_RE.fullmatch(segment) is None for segment in segments):
        raise ValueError(f"{label} must use only safe path characters [A-Za-z0-9._-] per segment: {value!r}")
    return value


def _project_path(project_id: str) -> str:
    """URL-encode a validated project path like 'group/subgroup/project'.

    Numeric project IDs are accepted (coerced to strings) because GitLab
    resolves them. ``None``, booleans, empty/whitespace-only strings, unsafe or
    traversal paths, and other non-scalar values raise a descriptive
    ``ValueError`` instead of a raw ``TypeError`` from ``quote()``.
    """
    if project_id is None or isinstance(project_id, bool):
        raise ValueError(f"GitLab 'project' filter must be a project ID or path, got {project_id!r}")
    if not isinstance(project_id, str):
        if not isinstance(project_id, (int, float)):
            raise ValueError(f"GitLab 'project' filter must be a project ID or path, got {project_id!r}")
        project_id = str(project_id)
    if not project_id.strip():
        raise ValueError("GitLab 'project' filter must be a non-empty project ID or path")
    validated = _validate_project_path(project_id, label="GitLab 'project' filter")
    return quote(validated, safe="")


def _resolve_project_ref(data: dict[str, Any], resource: str, *, write: bool = False) -> str:
    """Resolve and validate a GitLab project identifier from a ``project`` or ``repo`` key.

    GitLab addresses projects by path (``group/subgroup/project``); ``repo`` is
    accepted as an alias so callers can share the forge-neutral filter shape.
    Exactly one of the two keys must be present as a non-empty string; the value
    must be a numeric project ID or a safe, non-traversing namespace path.
    """
    present = [key for key in ("project", "repo") if key in data]
    if not present:
        if write:
            raise ValueError(f"GitLab {resource} write requires 'project' in data")
        raise ValueError(f"Missing required filter 'project' for GitLab resource {resource!r}")
    if len(present) > 1:
        raise ValueError(f"GitLab resource {resource!r} accepts only one of 'project' or 'repo', not both")
    key = present[0]
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        if write:
            raise ValueError(f"GitLab {resource} write field '{key}' must be a non-empty string")
        raise ValueError(f"GitLab {resource} filter '{key}' must be a non-empty string")
    label = f"GitLab {resource} write field '{key}'" if write else f"GitLab {resource} project filter '{key}'"
    return _validate_project_path(value, label=label)


#: Upper bound on paginated list pages followed while evaluating protection
#: (protected-branch rules or External Status Checks). Exceeding it is
#: unreadable (fail closed) rather than risking a missed rule.
_PROTECTED_BRANCHES_MAX_PAGES = 100


def _rule_matches_branch(rule_name: str, branch: str) -> bool:
    """Whether a GitLab protected-branch rule name covers *branch*.

    GitLab returns the RULE name (e.g. ``release/*``), not the branch name.
    GitLab's only wildcard is ``*`` (any characters, including ``/``); every
    other character — including ``?`` and ``[...]`` — is literal, unlike shell
    globs. So a rule without ``*`` matches only an exact branch name.
    """
    if rule_name == branch:
        return True
    if "*" not in rule_name:
        return False
    pattern = ".*".join(re.escape(part) for part in rule_name.split("*"))
    return re.fullmatch(pattern, branch) is not None


def _parse_external_status_check(entry: Any) -> tuple[str, list[str]] | None:
    """Parse one External Status Check entry into (name, rule_names).

    Returns ``None`` when the entry shape cannot be interpreted.
    """
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return None
    protected_branches = entry.get("protected_branches")
    if protected_branches is None:
        protected_branches = []
    if not isinstance(protected_branches, list):
        return None
    rule_names: list[str] = []
    for rule in protected_branches:
        if not isinstance(rule, dict) or not isinstance(rule.get("name"), str):
            return None
        rule_names.append(rule["name"])
    return name, rule_names


def _applicable_external_status_checks(body: list[Any], branch: str) -> list[str] | None:
    """Names of GitLab External Status Checks that gate *branch*, or ``None``.

    An entry applies to every branch when ``protected_branches`` is absent or
    empty, and to a branch when any rule ``name`` equals *branch* or matches it
    with GitLab's ``*``-only wildcard (e.g. ``release/*``). Any entry whose
    shape cannot be interpreted yields ``None`` so the caller reports
    ``protection_unreadable`` instead of guessing which checks apply.
    """
    names: list[str] = []
    for entry in body:
        parsed = _parse_external_status_check(entry)
        if parsed is None:
            return None
        name, rule_names = parsed
        if not rule_names or any(_rule_matches_branch(rule_name, branch) for rule_name in rule_names):
            names.append(name)
    return list(dict.fromkeys(names))


class GitLabConnector(ConnectorBase):
    """Read/write GitLab via the REST API v4.

    Supports self-hosted GitLab instances via the ``base_url`` constructor
    argument (defaults to the hosted ``https://gitlab.com/api/v4`` endpoint).
    Pass ``base_url`` (e.g. ``https://gitlab.example.com/api/v4``) to target
    a self-hosted GitLab instance.
    List resources return ``next_cursor`` from GitLab's ``X-Next-Page``
    header; pass it back as ``ConnectorQuery.cursor`` to fetch the next page
    (GitLab ``page`` query param). List results also expose ``metadata["rate_limit"]``
    mirroring GitLab's ``RateLimit-*`` response headers when present.

    Supported query resources:
      "projects"          — list projects accessible to the token
      "file"              — read a file
      "tree"              — list repository tree entries (optional recursive + path filters)
      "mrs"               — list merge requests (legacy, alias for merge_requests)
      "issues"            — list project issues (filters: state, labels, milestone, search, sort, order_by, assignee_id)
      "issue"             — get single issue by IID
      "labels"            — list project labels
      "label"             — get single label by ID
      "milestones"        — list project milestones
      "issue_notes"       — list notes on an issue
      "issue_discussions" — list discussions on an issue
      "merge_requests"    — list merge requests (filters: state, labels, milestone, source_branch, target_branch)
      "merge_request"     — get single MR by IID
      "mr_changes"        — get the diff/changed files of a merge request (records[0]["changes"])
      "pr_diff"           — get the unified diff of a merge request
      "pr_files"          — list the changed files of a merge request
      "pull_reviews"      — list notes on a merge request
      "checks"            — list commit statuses for a commit SHA
      "branch"            — get single branch
      "branches"          — list branches
      "tags"              — list tags
      "pipelines"         — list pipelines
      "jobs"              — list jobs for a pipeline
      "branch_protection" — read a branch's required-check enforcement for the
                 Farna context; filters: {"project" (or "repo"): ..., "branch": ...}
                 and optional "context" (default REQUIRED_CHECK_CONTEXT). Returns ONE
                 record: {context, branch, connector_type, protected,
                 status_checks_required, enforced, state, required_contexts,
                 required_checks, reason}. Protected-branch rules are listed and matched
                 against the branch by exact name or GitLab wildcard (``release/*``).
                 GitLab has no per-branch required-status-check-by-context model: its
                 ``only_allow_merge_if_all_status_checks_passed`` project setting gates
                 External Status Checks, which a plain commit status cannot satisfy.
                 So this read fails closed and truthfully reports: a 404 on the branch
                 raises; an unprotected branch returns protected=False /
                 reason="branch_not_protected"; a protected branch with status checks
                 not required returns reason="status_checks_not_required"; an unreadable
                 protected-branch list, project setting or External Status Checks
                 response returns state="unknown" (reason "protection_unreadable"); and
                 when checks are required the matching External Status Check names are
                 listed as required contexts with satisfiable_contexts=[] — so the
                 record is advisory ("required_by_app_only" when our context is named,
                 else "not_required") and is NEVER "enforced" for a plain commit status.

    Supported write resources:
      "file"              — create/update a file
      "files"             — batch file operations in one commit via the Commits API (create/update/delete/move)
      "file_delete"       — delete a file
      "mr"                — create a merge request (legacy)
      "issue"             — create an issue
      "issue_update"      — update an issue (close/reopen, edit title/description)
      "issue_note"        — add a note to an issue
      "issue_label"       — replace labels on an issue
      "label"             — create a project label
      "milestone"         — create a project milestone
      "merge_request"     — create a merge request (filters: source_branch, target_branch, title, description)
      "file_delete"       — delete a file (data: project, path, ref, commit_message)
      "mr_merge"          — merge a merge request (data: project, iid, optional squash)
      "mr_approve"        — approve a merge request (data: project, iid)
      "mr_review"         — post a formal review decision (data: project, iid,
                            decision: "approve"|"request_changes", body)
      "mr_approval_request" — request approval from specific users via an approval rule
                             (data: project, iid, user_ids/user_emails)
      "mr_comment"        — add a comment to a merge request (data: project, iid, body)
      "mr_note"           — add a comment to a merge request (data: project, iid, body)
      "mr_labels"         — set labels on a merge request (data: project, iid, labels)
      "pipeline_run"      — trigger a pipeline
      "commit_status"     — publish a Farna Control delivery verdict as a commit
                            status (GitLab status name = the check context); data:
                            {"project" (or "repo"), "sha", "state": "success"|"failure",
                            optional "context" (default REQUIRED_CHECK_CONTEXT),
                            "description", "target_url", "branch"}. Returns
                            {"check": {...}}. When "branch" is supplied the
                            branch-protection read runs BEFORE the status is posted and
                            the result also carries "enforcement"; a failed read leaves
                            no status behind.
    """

    def __init__(self, token: str, base_url: str = _GITLAB_API, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not token or not token.strip():
            raise ValueError("GitLabConnector requires a non-empty token")
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._scope_cache: tuple[float, frozenset[str]] | None = None
        self._redactor = CredentialRedactor([token])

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

        ``Retry-After`` is honoured on any retryable status. GitLab reports the
        ``RateLimit-Reset`` headers on *every* response while rate limiting is
        active, so they only count as a server delay on HTTP 429 (the quota
        window); on other retryable statuses they would otherwise switch the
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

    def _require_filter(self, filters: dict[str, Any], key: str, resource: str) -> Any:
        try:
            return filters[key]
        except KeyError:
            raise ValueError(f"Missing required filter {key!r} for GitLab resource {resource!r}") from None

    def _require_write_field(self, data: dict[str, Any], key: str, resource: str) -> str:
        """Get a required write field or raise a write-appropriate ValueError."""
        if key not in data:
            raise ValueError(f"GitLab {resource} write requires '{key}' in data")
        value = data[key]
        if not isinstance(value, str):
            raise ValueError(f"GitLab {resource} write field '{key}' must be a string")
        return value

    async def _call_api(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Call GitLab API with retry/backoff for retryable statuses.

        Retries on 429, 502, 503, 504 with exponential backoff + jitter.
        On 429 responses, prefers ``Retry-After`` then ``RateLimit-ResetTime``
        to compute the wait instead of blind backoff. Wraps HTTP/network/parse
        errors as ValueError.
        """
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                async with self._client() as client:
                    r = await client.request(method, path, **kwargs)
                    if r.status_code == 304:
                        raise ValueError("GitLab API returned 304 Not Modified — resource unchanged")
                    if _should_retry_status(r.status_code, attempt):
                        await asyncio.sleep(self._sleep_delay(r, attempt))
                        continue
                    r.raise_for_status()
                    return r
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                if await self._retry_status_error(exc, attempt):
                    continue
            except httpx.HTTPError as exc:
                last_exc = exc
                if await self._retry_network_error(exc, attempt):
                    continue
        raise ValueError("GitLab API request failed after retries") from last_exc

    async def _retry_status_error(self, exc: httpx.HTTPStatusError, attempt: int) -> bool:
        """Handle an HTTP status error: sleep and return True to retry, or
        raise ValueError when the status is not retryable."""
        if _should_retry_status(exc.response.status_code, attempt):
            await asyncio.sleep(self._sleep_delay(exc.response, attempt))
            return True
        raise ValueError(_http_error_message(exc, self._redactor.redact)) from exc

    async def _retry_network_error(self, exc: httpx.HTTPError, attempt: int) -> bool:
        """Handle a transient network error: sleep and return True to retry,
        or raise ValueError when retries are exhausted."""
        if not _should_retry_attempt(attempt):
            raise ValueError(self._network_error_message(exc)) from exc
        await asyncio.sleep(self._jitter(_backoff_delay(attempt)))
        return True

    def _network_error_message(self, exc: httpx.HTTPError) -> str:
        if isinstance(exc, httpx.TimeoutException):
            return "GitLab API timeout"
        if isinstance(exc, httpx.ConnectError):
            return "GitLab API connection error"
        return self._redactor.redact(f"GitLab API HTTP error: {exc}")

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        """Compute the delay before the next retry attempt.

        Prefers ``Retry-After``, then GitLab's rate-limit reset headers
        (``RateLimit-ResetTime`` / ``RateLimit-Reset`` — only on HTTP 429, the
        quota reset window), then exponential backoff.

        The quota reset window is left uncapped so a GitLab quota window longer
        than ``_MAX_DELAY`` is truly honoured (capping it would fire the retry
        early and hit another 429). ``Retry-After`` and backoff remain capped
        at ``_MAX_DELAY``.
        """
        if response.status_code == 429:
            reset_delay = _parse_rate_limit_reset(response)
            if reset_delay is not None:
                return reset_delay
        retry_after = _parse_retry_after(response)
        if retry_after is not None:
            return min(retry_after, _MAX_DELAY)
        return _backoff_delay(attempt)

    def _parse_json(self, response: httpx.Response) -> dict[str, Any]:
        """Safely parse JSON response, wrapping decode errors."""
        return cast("dict[str, Any]", _safe_json(response))

    def _credential_values(self) -> Sequence[str]:
        return self._redactor.secrets

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.GITLAB

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }

    def _client(self) -> httpx.AsyncClient:
        if self._transport is not None:
            return injected_transport_client(
                self._transport,
                base_url=self._base_url,
                headers=self._headers(),
                timeout=30,
            )
        # PINNED TRANSPORT (FAR-512): validate + resolve the base_url's host and
        # pin the validated IP onto the transport so the connection never
        # re-resolves at connect time (closes DNS-rebind). ``trust_env=False``
        # stops a proxy from re-resolving the destination and defeating the pin.
        return pinned_async_client_sync(
            self._base_url,
            base_url=self._base_url,
            headers=self._headers(),
            timeout=30,
            verify=egress_ssl_context(self),
        )

    async def _declared_effective_scopes(self, client: httpx.AsyncClient) -> frozenset[str]:
        """Return the token's declared scopes, expanded through superset relations.

        Reads the token's declared scopes from the instance ``/oauth/token/info``
        endpoint (best-effort, reusing the open *client*). When the endpoint is
        unavailable (older self-hosted versions return 404), unreachable, or
        returns no usable scope list, returns an empty set so callers degrade
        to the endpoint probes already performed.
        """
        root = _instance_root(self._base_url)
        try:
            r = await client.get(f"{root}/oauth/token/info")
        except (httpx.RequestError, ValueError):
            return frozenset()
        if not r.is_success:
            return frozenset()
        try:
            info = r.json()
        except json.JSONDecodeError:
            return frozenset()
        if not isinstance(info, dict):
            return frozenset()
        declared = _parse_scope_field(info.get("scope", info.get("scopes")))
        if not declared:
            return frozenset()
        return _effective_scopes(declared)

    async def _probe_declared_scopes(self) -> frozenset[str]:
        """Probe the instance for the token's declared scopes via a fresh client.

        Strictly best-effort and never raises: any failure (network error,
        non-2xx, unparseable body, unavailable endpoint, or a test harness
        rejecting the request) yields an empty set so callers treat an unknown
        scope set as "allow and let the GitLab API enforce".
        """
        try:
            async with self._client() as client:
                return await self._declared_effective_scopes(client)
        except Exception:
            return frozenset()

    async def _declared_scopes_cached(self) -> frozenset[str]:
        """Return the token's effective declared scopes, cached for ``_SCOPE_CACHE_TTL``.

        Populates the cache with a best-effort probe on first use. A failure to
        determine the scopes caches an empty set (unknown) so write verification
        degrades to allow rather than failing closed on a flaky endpoint.
        """
        now = time.monotonic()
        if self._scope_cache is not None:
            cached_at, scopes = self._scope_cache
            if now - cached_at < _SCOPE_CACHE_TTL:
                return scopes
        scopes = await self._probe_declared_scopes()
        self._scope_cache = (now, scopes)
        return scopes

    async def verify_write_scopes(self, resource: str) -> frozenset[str]:
        """Return the scopes a write resource requires that the token lacks.

        Probes the instance for the token's declared scopes (cached per instance
        for ``_SCOPE_CACHE_TTL`` seconds). Returns an empty set when the token
        satisfies the requirement or when the token's declared scopes cannot be
        determined (best-effort — the GitLab API enforces scopes on every call).
        """
        required = _WRITE_SCOPE_REQUIREMENTS.get(resource)
        if required is None:
            return frozenset()
        declared = await self._declared_scopes_cached()
        if not declared:
            return frozenset()
        if required in declared:
            return frozenset()
        return frozenset({required})

    async def _ensure_write_scope(self, resource: str) -> None:
        """Fail fast when the token lacks the scope a write operation requires.

        Best-effort: when the token's declared scopes cannot be determined the
        check is skipped (the API still enforces scope). Declared scopes are
        cached per instance so the token-info round-trip happens at most once
        per ``_SCOPE_CACHE_TTL`` window rather than on every write.
        """
        required = _WRITE_SCOPE_REQUIREMENTS.get(resource)
        if required is None:
            return
        declared = await self._declared_scopes_cached()
        if not declared or required in declared:
            return
        raise ValueError(
            f"GitLab write resource {resource!r} requires scope {required!r}; token declares: {', '.join(sorted(declared))}. Grant the scope or use a token with the 'api' scope, which covers all GitLab write operations.",
        )

    @staticmethod
    def _result(records: list[dict[str, Any]], response: httpx.Response, total: int | None = None) -> ConnectorResult:
        """Build a ConnectorResult, wiring pagination cursor + rate-limit metadata."""
        return ConnectorResult(
            records=records,
            total=len(records) if total is None else total,
            next_cursor=_parse_next_page(response),
            metadata={"rate_limit": _rate_limit_metadata(response)},
        )

    def _user_health_result(self, r: httpx.Response) -> HealthResult | None:
        """Map a ``/user`` response to a failure HealthResult, or ``None`` when healthy."""
        if r.status_code == 401:
            detail = f"Invalid or expired GitLab token (HTTP 401){_id_suffix(r)}"
        elif r.status_code == 403:
            detail = "Missing scopes: token cannot access /user (needs read_user/api)" + _id_suffix(r)
        elif r.status_code != 200:
            detail = f"HTTP {r.status_code}: {_error_detail(r, self._redactor.redact)}"
        else:
            return None
        return HealthResult(ok=False, detail=self._redactor.redact(detail))

    def _projects_health_result(self, r: httpx.Response) -> HealthResult | None:
        """Map a ``/projects`` response to a failure HealthResult, or ``None`` when healthy."""
        if r.status_code == 401:
            detail = f"Invalid or expired GitLab token (HTTP 401){_id_suffix(r)}"
        elif r.status_code == 403:
            detail = "Missing scopes: read_api/api not granted (projects API denied)" + _id_suffix(r)
        elif not r.is_success:
            detail = f"Projects API returned HTTP {r.status_code}: {_error_detail(r, self._redactor.redact)}"
        else:
            return None
        return HealthResult(ok=False, detail=self._redactor.redact(detail))

    @staticmethod
    def _scope_missing_result(declared_scopes: frozenset[str]) -> HealthResult | None:
        """Return a missing-scopes HealthResult, or ``None`` when satisfied/unknown."""
        if not declared_scopes:
            return None
        missing_scopes = REQUIRED_SCOPES - declared_scopes
        if not missing_scopes:
            return None
        return HealthResult(
            ok=False,
            detail=("Missing scopes: " + ", ".join(sorted(missing_scopes)) + f". Required: {', '.join(sorted(REQUIRED_SCOPES))}"),
        )

    async def _probe_instance_version(self, client: httpx.AsyncClient) -> str | None:
        """Best-effort fetch of the instance version (self-hosted diagnostics only).

        Never fails the health check: a missing or inaccessible ``/version``
        endpoint simply yields ``None``.
        """
        if self._base_url == _GITLAB_API:
            return None
        try:
            version_r = await client.get("/version")
            if version_r.is_success:
                version_info = _safe_json(version_r)
                if isinstance(version_info, dict):
                    return version_info.get("version")
        except (httpx.RequestError, ValueError):
            pass
        return None

    @redacting
    async def health_check(self) -> HealthResult:
        try:
            async with self._client() as client:
                r = await client.get("/user")
                user_health = self._user_health_result(r)
                if user_health is not None:
                    return user_health

                try:
                    user_info = r.json()
                except json.JSONDecodeError:
                    return HealthResult(ok=False, detail=self._redacted_detail(f"Invalid JSON in /user response: {r.text}")[:200])
                username = user_info.get("username", "")

                projects_r = await client.get("/projects", params={"per_page": 1})
                projects_health = self._projects_health_result(projects_r)
                if projects_health is not None:
                    return projects_health

                # Diagnostic-only: report the instance version (most useful for
                # self-hosted GitLab). Best-effort — a missing/inaccessible
                # /version endpoint must never fail the health check.
                version = await self._probe_instance_version(client)

                # Scope verification — read the token's declared scopes from the
                # Doorkeeper token-introspection endpoint so the
                # write_repository/api scopes can be reported individually
                # instead of only being inferred from endpoint HTTP status.
                # Also warms the instance scope cache so the first write() after
                # a successful health check is verified without re-probing.
                declared_scopes = await self._declared_effective_scopes(client)
                if declared_scopes:
                    self._scope_cache = (time.monotonic(), declared_scopes)
                scope_health = self._scope_missing_result(declared_scopes)
                if scope_health is not None:
                    return scope_health

            detail = username
            if version:
                detail = f"{username} (GitLab {version})"
            return HealthResult(ok=True, detail=detail)
        except httpx.RequestError as e:
            return HealthResult(ok=False, detail=self._redactor.redact(str(e)))
        except ValueError as e:
            # The outbound SSRF guard in ``_client`` rejects a private/internal
            # base_url by raising. A health check must REPORT that as unhealthy
            # (with the remediation text the guard produced), never propagate it.
            return HealthResult(ok=False, detail=self._redactor.redact(str(e))[:200])

    @redacting
    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        handler = _QUERY_HANDLERS.get(q.resource)
        if handler is None:
            raise ValueError(f"Unsupported GitLab resource: {q.resource!r}")
        return await handler(self, q)

    @staticmethod
    def _list_params(q: ConnectorQuery, filter_keys: Iterable[str] = ()) -> dict[str, Any]:
        """Build base list-query params: per-page limit, optional filters, and cursor."""
        params: dict[str, Any] = {"per_page": q.limit}
        _copy_optional(q.filters, params, filter_keys)
        _paginate_params(params, q.cursor)
        return params

    def _query_project_encoded(self, q: ConnectorQuery) -> str:
        """Return the URL-encoded project path required by a query resource."""
        project = self._require_filter(q.filters, "project", q.resource)
        return _project_path(project)

    def _write_project_encoded(self, payload: ConnectorPayload) -> str:
        """Return the URL-encoded project path required by a write resource."""
        project = self._require_filter(payload.data, "project", payload.resource)
        return _project_path(project)

    async def _query_projects(self, q: ConnectorQuery) -> ConnectorResult:
        """List projects accessible to the token."""
        params = self._list_params(q, ("search", "membership", "visibility", "owned"))
        r = await self._call_api("GET", "/projects", params=params)
        data = _safe_json(r)
        return self._result(data, r)

    async def _query_project(self, q: ConnectorQuery) -> ConnectorResult:
        """Get a single project by URL-encoded path or numeric ID."""
        encoded = self._query_project_encoded(q)
        r = await self._call_api("GET", f"/projects/{encoded}")
        return _single_result(r)

    async def _query_ref(self, q: ConnectorQuery) -> ConnectorResult:
        encoded = self._query_project_encoded(q)
        ref = validate_code_source_ref(self._require_filter(q.filters, "ref", q.resource))
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/branches/{quote(ref, safe='')}",
        )
        return _single_result(r)

    async def _query_file(self, q: ConnectorQuery) -> ConnectorResult:
        """Read a single repository file, base64-decoding its content."""
        project = self._require_filter(q.filters, "project", q.resource)
        path = self._require_filter(q.filters, "path", q.resource)
        _validate_path(path, q.resource)
        ref = q.filters.get("ref", "main")
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/files/{quote(path, safe='')}",
            params={"ref": ref},
        )
        info = _safe_json(r)
        if "content" in info:
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                info["content"] = base64.b64decode(info["content"]).decode("utf-8")
        return ConnectorResult(records=[info], metadata={"rate_limit": _rate_limit_metadata(r)})

    async def _query_tree(self, q: ConnectorQuery) -> ConnectorResult:
        """List repository tree entries (optional recursive + path filters)."""
        encoded = self._query_project_encoded(q)
        tree_params: dict[str, Any] = {"per_page": q.limit}
        if "path" in q.filters:
            path = q.filters["path"]
            _validate_path(path, q.resource)
            tree_params["path"] = path
        if "ref" in q.filters:
            tree_params["ref"] = q.filters["ref"]
        if q.filters.get("recursive"):
            tree_params["recursive"] = True
        _paginate_params(tree_params, q.cursor)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/tree",
            params=tree_params,
        )
        entries = _safe_json(r)
        return self._result(entries, r)

    async def _query_merge_requests(self, q: ConnectorQuery) -> ConnectorResult:
        """List project merge requests (filters: state, labels, milestone, source_branch, target_branch)."""
        encoded = self._query_project_encoded(q)
        mr_params = self._list_params(q, ("state", "labels", "milestone", "source_branch", "target_branch"))
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/merge_requests",
            params=mr_params,
        )
        mrs = _safe_json(r)
        return self._result(mrs, r)

    async def _query_merge_request(self, q: ConnectorQuery) -> ConnectorResult:
        """Get a single merge request by IID."""
        project = self._require_filter(q.filters, "project", q.resource)
        mr_iid = validate_code_source_number(self._require_filter(q.filters, "iid", q.resource))
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/merge_requests/{mr_iid}",
        )
        return _single_result(r)

    async def _query_mr_changes(self, q: ConnectorQuery) -> ConnectorResult:
        """Get the diff/changed files of a merge request."""
        project = self._require_filter(q.filters, "project", q.resource)
        mr_iid = self._require_filter(q.filters, "iid", q.resource)
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/merge_requests/{mr_iid}/changes",
        )
        return _single_result(r)

    async def _query_mr_diff(self, q: ConnectorQuery) -> ConnectorResult:
        project = self._require_filter(q.filters, "project", q.resource)
        mr_iid = validate_code_source_number(self._require_filter(q.filters, "iid", q.resource))
        encoded = _project_path(project)
        r = await self._call_api("GET", f"/projects/{encoded}/merge_requests/{mr_iid}/changes")
        body = _safe_json(r)
        changes = body.get("changes", []) if isinstance(body, dict) else []
        parts = [f"diff --git a/{change.get('old_path') or change.get('new_path')} b/{change.get('new_path') or change.get('old_path')}\n{change.get('diff', '')}" for change in changes if isinstance(change, dict)]
        return ConnectorResult(records=[{"diff": "\n".join(parts)}], total=1)

    async def _query_mr_files(self, q: ConnectorQuery) -> ConnectorResult:
        project = self._require_filter(q.filters, "project", q.resource)
        mr_iid = validate_code_source_number(self._require_filter(q.filters, "iid", q.resource))
        encoded = _project_path(project)
        r = await self._call_api("GET", f"/projects/{encoded}/merge_requests/{mr_iid}/changes")
        body = _safe_json(r)
        changes = body.get("changes", []) if isinstance(body, dict) else []
        records = [
            {
                "path": change.get("new_path") or change.get("old_path"),
                "old_path": change.get("old_path"),
                "status": "added" if change.get("new_file") else "deleted" if change.get("deleted_file") else "renamed" if change.get("renamed_file") else "modified",
                "patch": change.get("diff", ""),
            }
            for change in changes
            if isinstance(change, dict)
        ]
        return ConnectorResult(records=records[: q.limit], total=len(records))

    async def _query_mr_reviews(self, q: ConnectorQuery) -> ConnectorResult:
        project = self._require_filter(q.filters, "project", q.resource)
        mr_iid = validate_code_source_number(self._require_filter(q.filters, "iid", q.resource))
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/merge_requests/{mr_iid}/notes",
            params=self._list_params(q),
        )
        notes = _safe_json(r)
        return self._result(notes, r)

    async def _query_checks(self, q: ConnectorQuery) -> ConnectorResult:
        project = self._require_filter(q.filters, "project", q.resource)
        encoded = _project_path(project)
        ref = validate_code_source_ref(self._require_filter(q.filters, "sha", q.resource))
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/commits/{quote(ref, safe='')}/statuses",
            params=self._list_params(q),
        )
        statuses = _safe_json(r)
        return self._result(statuses, r)

    async def _query_issues(self, q: ConnectorQuery) -> ConnectorResult:
        """List project issues (filters: state, labels, milestone, search, sort, order_by, assignee_id)."""
        encoded = self._query_project_encoded(q)
        params = self._list_params(
            q,
            ("state", "labels", "milestone", "search", "sort", "order_by", "assignee_id"),
        )
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/issues",
            params=params,
        )
        issues = _safe_json(r)
        return self._result(issues, r)

    async def _query_issue(self, q: ConnectorQuery) -> ConnectorResult:
        """Get a single issue by IID."""
        project = self._require_filter(q.filters, "project", q.resource)
        issue_iid = self._require_filter(q.filters, "iid", q.resource)
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/issues/{issue_iid}",
        )
        return _single_result(r)

    async def _query_labels(self, q: ConnectorQuery) -> ConnectorResult:
        """List project labels."""
        encoded = self._query_project_encoded(q)
        label_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/labels",
            params=label_params,
        )
        labels = _safe_json(r)
        return self._result(labels, r)

    async def _query_label(self, q: ConnectorQuery) -> ConnectorResult:
        """Get a single label by ID."""
        project = self._require_filter(q.filters, "project", q.resource)
        label_id = self._require_filter(q.filters, "label_id", q.resource)
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/labels/{label_id}",
        )
        return _single_result(r)

    async def _query_milestones(self, q: ConnectorQuery) -> ConnectorResult:
        """List project milestones."""
        encoded = self._query_project_encoded(q)
        milestone_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/milestones",
            params=milestone_params,
        )
        milestones = _safe_json(r)
        return self._result(milestones, r)

    async def _query_issue_notes(self, q: ConnectorQuery) -> ConnectorResult:
        """List notes on an issue."""
        encoded = self._query_project_encoded(q)
        issue_iid = self._require_filter(q.filters, "iid", q.resource)
        params = self._list_params(q, ("sort", "order_by"))
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/issues/{issue_iid}/notes",
            params=params,
        )
        notes = _safe_json(r)
        return self._result(notes, r)

    async def _query_issue_discussions(self, q: ConnectorQuery) -> ConnectorResult:
        """List discussions on an issue."""
        encoded = self._query_project_encoded(q)
        issue_iid = self._require_filter(q.filters, "iid", q.resource)
        discussion_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/issues/{issue_iid}/discussions",
            params=discussion_params,
        )
        discussions = _safe_json(r)
        return self._result(discussions, r)

    async def _query_branch(self, q: ConnectorQuery) -> ConnectorResult:
        """Get a single branch by name."""
        project = self._require_filter(q.filters, "project", q.resource)
        branch_name = self._require_filter(q.filters, "name", q.resource)
        encoded = _project_path(project)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/branches/{quote(branch_name, safe='')}",
        )
        return _single_result(r)

    async def _query_branches(self, q: ConnectorQuery) -> ConnectorResult:
        """List repository branches."""
        encoded = self._query_project_encoded(q)
        branch_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/branches",
            params=branch_params,
        )
        branches = _safe_json(r)
        return self._result(branches, r)

    async def _query_branch_protection(self, q: ConnectorQuery) -> ConnectorResult:
        """Read a branch's required-check enforcement; report enforced vs advisory.

        GitLab has no per-branch required-status-check-by-context model, so the
        record can never report ``enforced`` for a plain commit status (see
        :meth:`_read_required_check_enforcement`). Inputs are validated before
        any request; a missing branch or project propagates as the connector's
        normal error and an unprotected branch is a legitimate advisory answer.
        """
        encoded = _project_path(_resolve_project_ref(q.filters, "branch_protection"))
        raw_branch = self._require_filter(q.filters, "branch", "branch_protection")
        if not isinstance(raw_branch, str):
            raise ValueError("GitLab branch_protection query filter 'branch' must be a string")
        branch = raw_branch.strip()
        if not branch:
            raise ValueError("GitLab branch_protection query requires a non-empty 'branch' filter")
        branch = validate_code_source_ref(branch)
        context = q.filters.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError("GitLab branch_protection query filter 'context' must be a non-empty string")
        record = await self._read_required_check_enforcement(encoded, branch, context)
        return ConnectorResult(records=[record], total=1)

    async def _paginated_list(self, encoded: str, path: str) -> list[Any] | None:
        """Read a paginated project list endpoint, following ``X-Next-Page``.

        Requests 100 entries per page and aggregates every page. Returns
        ``None`` when any page body is not a JSON list, a non-empty
        ``X-Next-Page`` header is malformed, or more pages than the bound are
        required, so the caller fails closed with ``protection_unreadable`` —
        never advisory. HTTP errors propagate via ``_call_api``.
        """
        page = "1"
        entries: list[Any] = []
        for _ in range(_PROTECTED_BRANCHES_MAX_PAGES):
            response = await self._call_api(
                "GET",
                f"/projects/{encoded}/{path}",
                params={"per_page": 100, "page": page},
            )
            body = json_list(response)
            if body is None:
                return None
            entries.extend(body)
            valid, next_page = _parse_next_page_strict(response)
            if not valid:
                return None
            if next_page is None:
                return entries
            page = next_page
        return None

    async def _protected_branch_rules(self, encoded: str) -> list[str] | None:
        """Return every protected-branch rule name, following pagination.

        GitLab returns the RULE name (which may be a wildcard such as
        ``release/*``), not every branch the rule covers, so the whole list is
        read. Returns ``None`` when the response cannot be interpreted (a
        non-list body, a non-dict entry, a missing/non-string/empty ``name``, or
        more pages than the bound) so the caller fails closed with
        ``protection_unreadable`` — never advisory.
        """
        body = await self._paginated_list(encoded, "protected_branches")
        if body is None:
            return None
        names: list[str] = []
        for entry in body:
            if not isinstance(entry, dict):
                return None
            rule_name = entry.get("name")
            if not isinstance(rule_name, str) or not rule_name:
                return None
            names.append(rule_name)
        return names

    async def _read_required_check_enforcement(self, encoded: str, branch: str, context: str) -> dict[str, Any]:
        """Read GitLab protection state for one branch/context; never "enforced".

        Order of reads (fail closed at each step):

        1. the branch must exist — a 404 propagates as an error;
        2. list ``protected_branches`` and match *branch* against every rule
           name (exact or GitLab wildcard such as ``release/*``); no matching
           rule means unprotected -> advisory (``branch_not_protected``); a
           malformed list yields ``protection_unreadable``;
        3. the project's ``only_allow_merge_if_all_status_checks_passed`` gates
           External Status Checks; a missing/non-bool/unreadable project body
           yields ``protection_unreadable``; ``False`` yields advisory
           (``status_checks_not_required``);
        4. when enabled, read ``external_status_checks`` and select the checks
           that apply to this branch (all-branch, exact or wildcard-scoped
           matching); a malformed list/entry yields ``protection_unreadable``.

        GitLab External Status Checks are satisfied per merge request via
        ``status_check_responses``, never by a plain commit status, so
        ``satisfiable_contexts`` is always empty: a named context yields
        ``required_by_app_only`` and anything else ``not_required`` — both
        advisory, never ``enforced``.
        """
        connector_type = self.connector_type.value
        encoded_branch = quote(branch, safe="")
        await self._call_api("GET", f"/projects/{encoded}/repository/branches/{encoded_branch}")
        rule_names = await self._protected_branch_rules(encoded)
        if rule_names is None:
            return unreadable_protection_record(context, branch, connector_type=connector_type)
        if not any(_rule_matches_branch(rule_name, branch) for rule_name in rule_names):
            return build_enforcement_record(
                context=context,
                branch=branch,
                connector_type=connector_type,
                protected=False,
                status_checks_required=False,
                required_contexts=[],
                required_checks=[],
            )
        project_response = await self._call_api("GET", f"/projects/{encoded}")
        project_body = json_object(project_response)
        if project_body is None:
            return unreadable_protection_record(context, branch, connector_type=connector_type)
        status_checks_required = project_body.get("only_allow_merge_if_all_status_checks_passed")
        if not isinstance(status_checks_required, bool):
            return unreadable_protection_record(context, branch, connector_type=connector_type)
        if not status_checks_required:
            return build_enforcement_record(
                context=context,
                branch=branch,
                connector_type=connector_type,
                protected=True,
                status_checks_required=False,
                required_contexts=[],
                required_checks=[],
            )
        checks_body = await self._paginated_list(encoded, "external_status_checks")
        if checks_body is None:
            return unreadable_protection_record(context, branch, connector_type=connector_type)
        required_contexts = _applicable_external_status_checks(checks_body, branch)
        if required_contexts is None:
            return unreadable_protection_record(context, branch, connector_type=connector_type)
        return build_enforcement_record(
            context=context,
            branch=branch,
            connector_type=connector_type,
            protected=True,
            status_checks_required=True,
            required_contexts=required_contexts,
            satisfiable_contexts=[],
        )

    async def _query_tags(self, q: ConnectorQuery) -> ConnectorResult:
        """List repository tags."""
        encoded = self._query_project_encoded(q)
        tag_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/repository/tags",
            params=tag_params,
        )
        tags = _safe_json(r)
        return self._result(tags, r)

    async def _query_pipelines(self, q: ConnectorQuery) -> ConnectorResult:
        """List pipelines for a project."""
        encoded = self._query_project_encoded(q)
        pipeline_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/pipelines",
            params=pipeline_params,
        )
        pipelines = _safe_json(r)
        return self._result(pipelines, r)

    async def _query_jobs(self, q: ConnectorQuery) -> ConnectorResult:
        """List jobs for a pipeline."""
        encoded = self._query_project_encoded(q)
        pipeline_id = self._require_filter(q.filters, "pipeline_id", q.resource)
        job_params = self._list_params(q)
        r = await self._call_api(
            "GET",
            f"/projects/{encoded}/pipelines/{pipeline_id}/jobs",
            params=job_params,
        )
        jobs = _safe_json(r)
        return self._result(jobs, r)

    @redacting
    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        await self._ensure_write_scope(payload.resource)
        handler = _WRITE_HANDLERS.get(payload.resource)
        if handler is None:
            raise ValueError(f"Unsupported GitLab write resource: {payload.resource!r}")
        return await handler(self, payload)

    async def _write_file(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create or update a repository file.

        Probes file existence first: creates (POST) when the path does not
        yet exist, and updates (PUT) when it does.  When the caller supplies
        an explicit ``sha`` the probe is skipped and a PUT is issued directly
        (the caller is signalling they hold the current SHA).

        A CREATE that GitLab rejects with "A file with this name already
        exists" is retried as an UPDATE, so a miss on the probe can never
        turn a write to an existing file into a lost one.
        """
        project = self._require_filter(payload.data, "project", payload.resource)
        path = self._require_filter(payload.data, "path", payload.resource)
        _validate_path(path, payload.resource)
        encoded = _project_path(project)
        branch = payload.data.get("ref", payload.data.get("branch", "main"))
        content = payload.data["content"]
        message = payload.data.get("message", "Update via Farna Control")
        explicit_sha = payload.data.get("sha")
        file_url = f"/projects/{encoded}/repository/files/{quote(path, safe='')}"

        # When the caller supplies an explicit SHA they hold the current
        # version — issue a PUT directly (same behaviour as before).
        if explicit_sha:
            body: dict[str, Any] = {
                "branch": branch,
                "content": content,
                "commit_message": message,
                "sha": explicit_sha,
            }
            r = await self._call_api("PUT", file_url, json=body)
            return _safe_json_object(r)

        # Probe existence so we can choose the correct HTTP method.
        # GET returns 200 + the current SHA when the file exists, or
        # 404 when it does not.  GitLab requires POST to create a file
        # and PUT to update one — PUT on a non-existent path returns 400.
        existing_sha = await self._probe_file_sha(file_url, branch)

        if existing_sha:
            body = {
                "branch": branch,
                "content": content,
                "commit_message": message,
                "sha": existing_sha,
            }
            r = await self._call_api("PUT", file_url, json=body)
        else:
            body = {
                "branch": branch,
                "content": content,
                "commit_message": message,
            }
            try:
                r = await self._call_api("POST", file_url, json=body)
            except ValueError as exc:
                if "already exists" not in str(exc).lower():
                    raise
                # The probe answered "absent" for a path GitLab's create
                # endpoint can see, so the CREATE was refused as a duplicate
                # and the write would be lost.  Converge on UPDATE instead:
                # re-probe for the current SHA (used when it resolves) and
                # fall back to a sha-less PUT — `sha` is optional on the
                # update endpoint, so the write still lands when the probe
                # keeps failing for the very reason it missed the file.
                update: dict[str, Any] = dict(body)
                reprobe_sha = await self._probe_file_sha(file_url, branch)
                if reprobe_sha:
                    update["sha"] = reprobe_sha
                r = await self._call_api("PUT", file_url, json=update)

        return _safe_json_object(r)

    async def _probe_file_sha(self, file_url: str, branch: Any) -> str | None:
        """Current SHA of the file at *file_url* on *branch*, else ``None``.

        Any answer that is not a usable SHA — a 404 for a path that does not
        exist (yet), a bad-ref 400, a transient 5xx/timeout that exhausted the
        retry budget, or a non-object body — is reported as "no SHA" so the
        caller falls through to the CREATE path rather than failing the write.
        """
        existing_sha: str | None = None
        try:
            probe = await self._call_api("GET", file_url, params={"ref": branch})
            probe_data = _safe_json_object(probe)
            existing_sha = probe_data.get("sha")
        except ValueError:
            return None
        return existing_sha

    @staticmethod
    def _normalize_commit_action(action: Any, resource: str) -> dict[str, Any]:
        """Validate and normalise a single Commits-API action into its wire payload."""
        if not isinstance(action, dict):
            raise ValueError(f"GitLab resource {resource!r}: each action must be an object")
        action_type = action.get("action")
        if action_type not in _COMMIT_ACTIONS:
            raise ValueError(
                f"GitLab resource {resource!r}: action {action_type!r} must be one of {sorted(_COMMIT_ACTIONS)}",
            )
        file_path = action.get("file_path")
        if not file_path:
            raise ValueError(f"GitLab resource {resource!r}: each action requires 'file_path'")
        _validate_path(file_path, resource)
        normalized: dict[str, Any] = {"action": action_type, "file_path": file_path}
        if "content" in action:
            normalized["content"] = action["content"]
        if action_type == "move":
            previous_path = action.get("previous_path")
            if not previous_path:
                msg = f"GitLab resource {resource!r}: move action requires 'previous_path'"
                raise ValueError(msg)
            _validate_path(previous_path, resource)
            normalized["previous_path"] = previous_path
        return normalized

    async def _write_files(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Batch file operations in one commit via the Commits API."""
        encoded = self._write_project_encoded(payload)
        actions = self._require_filter(payload.data, "actions", payload.resource)
        if not isinstance(actions, list) or not actions:
            raise ValueError(f"GitLab resource {payload.resource!r} requires a non-empty 'actions' list")
        commit_body: dict[str, Any] = {
            "branch": payload.data.get("ref", payload.data.get("branch", "main")),
            "commit_message": payload.data.get("message", "Update via Farna Control"),
            "actions": [self._normalize_commit_action(a, payload.resource) for a in actions],
        }
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/repository/commits",
            json=commit_body,
        )
        return _safe_json_object(r)

    async def _write_file_delete(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Delete a repository file."""
        project = self._require_filter(payload.data, "project", payload.resource)
        path = self._require_filter(payload.data, "path", payload.resource)
        _validate_path(path, payload.resource)
        encoded = _project_path(project)
        delete_params: dict[str, Any] = {
            "branch": payload.data.get("ref", payload.data.get("branch", "main")),
        }
        if payload.data.get("sha"):
            delete_params["sha"] = payload.data["sha"]
        delete_body: dict[str, Any] = {
            "commit_message": payload.data.get("message", f"Delete {path} via Farna Control"),
        }
        r = await self._call_api(
            "DELETE",
            f"/projects/{encoded}/repository/files/{quote(path, safe='')}",
            params=delete_params,
            json=delete_body,
        )
        return _safe_json_object(r)

    async def _write_branch(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create a repository branch from a ref."""
        encoded = self._write_project_encoded(payload)
        branch = validate_code_source_ref(self._require_filter(payload.data, "branch", payload.resource))
        ref = validate_code_source_ref(payload.data.get("from_ref", payload.data.get("ref", "main")))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/repository/branches",
            json={"branch": branch, "ref": ref},
        )
        return _safe_json_object(r)

    async def _write_merge_request(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create a merge request."""
        encoded = self._write_project_encoded(payload)
        source_branch = self._require_filter(payload.data, "source_branch", payload.resource)
        title = self._require_filter(payload.data, "title", payload.resource)
        body = {
            "source_branch": source_branch,
            "target_branch": payload.data.get("target_branch", "main"),
            "title": title,
        }
        _copy_optional(payload.data, body, ("description",))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/merge_requests",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_mr_comment(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Add a note to a merge request."""
        encoded = self._write_project_encoded(payload)
        mr_iid = self._require_filter(payload.data, "iid", payload.resource)
        note_body = self._require_filter(payload.data, "body", payload.resource)
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/merge_requests/{mr_iid}/notes",
            json={"body": note_body},
        )
        return _safe_json_object(r)

    async def _write_mr_merge(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Merge a merge request."""
        encoded = self._write_project_encoded(payload)
        mr_iid = self._require_filter(payload.data, "iid", payload.resource)
        merge_body: dict[str, Any] = {}
        _copy_optional(
            payload.data,
            merge_body,
            ("merge_commit_message", "squash", "should_remove_source_branch", "merge_when_pipeline_succeeds"),
        )
        r = await self._call_api(
            "PUT",
            f"/projects/{encoded}/merge_requests/{mr_iid}/merge",
            json=merge_body,
        )
        return _safe_json_object(r)

    async def _write_mr_approve(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Approve a merge request."""
        encoded = self._write_project_encoded(payload)
        mr_iid = self._require_filter(payload.data, "iid", payload.resource)
        approve_body: dict[str, Any] = {}
        _copy_optional(payload.data, approve_body, ("sha",))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/merge_requests/{mr_iid}/approve",
            json=approve_body,
        )
        return _safe_json_object(r)

    async def _write_mr_review(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Post a formal review decision on a merge request (approve / request changes).

        ``approve`` records an approval. ``request_changes`` withdraws any
        existing approval and posts the reason as a note - GitLab has no native
        "request changes" state, so the withdrawal plus the recorded reason is
        the formal equivalent, and ``body`` (the reason) is required for it.

        The returned record carries ``decision`` so the caller can store the
        formal verdict with its inputs; both branches return an ``id`` for the
        posted review artefact (the approval id, or the note id).
        """
        encoded = self._write_project_encoded(payload)
        mr_iid = validate_code_source_number(self._require_filter(payload.data, "iid", payload.resource))
        decision = self._require_filter(payload.data, "decision", payload.resource)
        if decision not in _MR_REVIEW_DECISIONS:
            raise ValueError(
                f"GitLab resource {payload.resource!r}: 'decision' must be one of {sorted(_MR_REVIEW_DECISIONS)}; got {decision!r}",
            )
        body = payload.data.get("body", "")
        if decision == "approve":
            approve_body: dict[str, Any] = {}
            _copy_optional(payload.data, approve_body, ("sha",))
            r = await self._call_api(
                "POST",
                f"/projects/{encoded}/merge_requests/{mr_iid}/approve",
                json=approve_body,
            )
            result = _safe_json_object(r)
            result["decision"] = "approve"
            if str(body).strip():
                # GitLab's approve endpoint carries no body, so the rendered
                # summary/findings would be invisible on the MR. Post them as a
                # note; the record then genuinely stores a body that was posted.
                posted_id = str(result.get("id") or "") or None
                result["note"] = await self._post_mr_review_note(encoded, mr_iid, body, posted_id=posted_id, label="approval")
            return result

        if not str(body).strip():
            raise ValueError(
                f"GitLab resource {payload.resource!r}: 'request_changes' requires a non-empty 'body' (the reason)",
            )
        unapproved, unapproved_id = await self._unapprove_mr(encoded, mr_iid)
        if unapproved:
            note = await self._post_mr_review_note(encoded, mr_iid, body, posted_id=unapproved_id, label="approval withdrawal")
        else:
            note = await self._post_mr_note_without_prior_side_effect(encoded, mr_iid, body)
        # The note IS the posted review artefact. A note response without an id
        # must not fail AFTER the side effect (a retry would duplicate the note),
        # so fall back to a deterministic id derived from the target.
        note_id = note.get("id")
        if note_id is None:
            note_id = f"mr-{mr_iid}-request-changes"
        return {"decision": "request_changes", "id": note_id, "note": note, "unapproved": unapproved}

    async def _post_mr_review_note(self, encoded: str, mr_iid: Any, body: Any, *, posted_id: str | None, label: str) -> dict[str, Any]:
        try:
            r = await self._call_api(
                "POST",
                f"/projects/{encoded}/merge_requests/{mr_iid}/notes",
                json={"body": body},
            )
        except ValueError as exc:
            raise ConnectorPartialWriteError(
                f"GitLab {label} succeeded but the review body note failed: {exc}",
                posted_id=posted_id,
            ) from exc
        try:
            return _safe_json_object(r)
        except ValueError as exc:
            raise ConnectorPartialWriteError(
                f"GitLab {label} succeeded but the review body note response was unreadable: {exc}",
                posted_id=posted_id,
            ) from exc

    async def _post_mr_note_without_prior_side_effect(self, encoded: str, mr_iid: Any, body: Any) -> dict[str, Any]:
        """Post the review-body note when no approval was withdrawn.

        An HTTP failure here happened before any side effect, so it must not be
        reported as a partial write. A response that cannot be parsed after the
        note POST was accepted is a partial write with no known id.
        """
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/merge_requests/{mr_iid}/notes",
            json={"body": body},
        )
        try:
            return _safe_json_object(r)
        except ValueError as exc:
            raise ConnectorPartialWriteError(
                f"GitLab review body note was accepted but its response was unreadable: {exc}",
                posted_id=None,
            ) from exc

    async def _unapprove_mr(self, encoded: str, mr_iid: Any) -> tuple[bool, str | None]:
        """Withdraw an existing approval on a merge request.

        Best-effort: GitLab answers 404 when the request has no approval of the
        caller's to withdraw, which is not a refusal to post a decision, so it is
        reported as ``(False, None)`` rather than raised. Every OTHER
        ``ValueError`` (401/403 auth, network, exhausted retries) is a real
        failure and propagates — silently treating it as "nothing to unapprove"
        would post the note while the stale approval stands.

        Returns whether an approval was withdrawn and the identifier the
        withdrawal response reported (when any), so a later note failure can
        report a partial write with the applied side effect's identifier.
        """
        try:
            r = await self._call_api(
                "POST",
                f"/projects/{encoded}/merge_requests/{mr_iid}/unapprove",
            )
        except ValueError as exc:
            if "HTTP 404" in str(exc):
                return False, None
            raise
        try:
            body = _safe_json_object(r)
        except ValueError:
            body = {}
        raw_id = body.get("id") if isinstance(body, Mapping) else None
        return True, str(raw_id) if raw_id is not None else None

    async def _write_mr_approval_request(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Request approval from specific users via an approval rule."""
        encoded = self._write_project_encoded(payload)
        mr_iid = self._require_filter(payload.data, "iid", payload.resource)
        user_ids = payload.data.get("user_ids") or []
        user_emails = payload.data.get("user_emails") or []
        if not user_ids and not user_emails:
            raise ValueError(
                f"GitLab resource {payload.resource!r} requires 'user_ids' and/or 'user_emails'",
            )
        rule_body: dict[str, Any] = {
            "name": payload.data.get("name", "Requested approvers"),
            "rule_type": "approval",
            "approvals_required": payload.data.get("approvals_required", 1),
        }
        if user_ids:
            rule_body["user_ids"] = user_ids
        if user_emails:
            rule_body["user_emails"] = user_emails
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/merge_requests/{mr_iid}/approval_rules",
            json=rule_body,
        )
        return _safe_json_object(r)

    async def _write_mr_labels(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Set labels on a merge request."""
        encoded = self._write_project_encoded(payload)
        mr_iid = self._require_filter(payload.data, "iid", payload.resource)
        labels = self._require_filter(payload.data, "labels", payload.resource)
        r = await self._call_api(
            "PUT",
            f"/projects/{encoded}/merge_requests/{mr_iid}",
            json={"labels": labels},
        )
        return _safe_json_object(r)

    async def _write_issue(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create an issue."""
        encoded = self._write_project_encoded(payload)
        title = self._require_filter(payload.data, "title", payload.resource)
        body = {
            "title": title,
        }
        _copy_optional(payload.data, body, ("description", "labels", "milestone_id", "assignee_ids"))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/issues",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_issue_update(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Update an issue (close/reopen, edit title/description)."""
        encoded = self._write_project_encoded(payload)
        issue_iid = self._require_filter(payload.data, "iid", payload.resource)
        body: dict[str, Any] = {}
        _copy_optional(payload.data, body, ("state_event", "title", "description"))
        r = await self._call_api(
            "PUT",
            f"/projects/{encoded}/issues/{issue_iid}",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_issue_note(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Add a note to an issue."""
        encoded = self._write_project_encoded(payload)
        issue_iid = self._require_filter(payload.data, "iid", payload.resource)
        note_body = self._require_filter(payload.data, "body", payload.resource)
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/issues/{issue_iid}/notes",
            json={"body": note_body},
        )
        return _safe_json_object(r)

    async def _write_issue_label(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Replace labels on an issue."""
        encoded = self._write_project_encoded(payload)
        issue_iid = self._require_filter(payload.data, "iid", payload.resource)
        labels = self._require_filter(payload.data, "labels", payload.resource)
        body = {
            "labels": labels,
        }
        r = await self._call_api(
            "PUT",
            f"/projects/{encoded}/issues/{issue_iid}",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_label(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create a project label."""
        encoded = self._write_project_encoded(payload)
        name = self._require_filter(payload.data, "name", payload.resource)
        body = {
            "name": name,
            "color": payload.data.get("color", "#428BCA"),
        }
        _copy_optional(payload.data, body, ("description",))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/labels",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_milestone(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Create a project milestone."""
        encoded = self._write_project_encoded(payload)
        title = self._require_filter(payload.data, "title", payload.resource)
        body = {
            "title": title,
        }
        _copy_optional(payload.data, body, ("description", "due_date"))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/milestones",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_pipeline_run(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Trigger a pipeline."""
        encoded = self._write_project_encoded(payload)
        ref = self._require_filter(payload.data, "ref", payload.resource)
        body = {
            "ref": ref,
        }
        _copy_optional(payload.data, body, ("variables",))
        r = await self._call_api(
            "POST",
            f"/projects/{encoded}/pipeline",
            json=body,
        )
        return _safe_json_object(r)

    async def _write_commit_status(self, payload: ConnectorPayload) -> dict[str, Any]:
        """Publish a Farna Control verdict as a GitLab commit status.

        Every input is validated BEFORE any network call, so a malformed
        payload never reaches GitLab. GitLab calls the check context ``name``
        and names the failing state ``failed``; the returned ``check`` keeps
        Farna's ``failure`` vocabulary. When ``branch`` is supplied the
        branch-protection read runs BEFORE the status is posted, so a token
        that may write statuses but not read protection fails before a real
        side effect (which a retry would duplicate).
        """
        data = payload.data
        encoded = _project_path(_resolve_project_ref(data, "commit_status", write=True))
        raw_sha = self._require_write_field(data, "sha", "commit_status")
        sha = validate_commit_sha(raw_sha, forge="GitLab", resource="commit_status")
        state = self._require_write_field(data, "state", "commit_status")
        if state not in VERDICT_STATES:
            raise ValueError(f"GitLab commit_status 'state' must be one of {sorted(VERDICT_STATES)}; got {state!r}")
        context = data.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError("GitLab commit_status 'context' must be a non-empty string")
        branch = data.get("branch")
        if branch is not None:
            if not isinstance(branch, str) or not branch.strip():
                raise ValueError("GitLab commit_status 'branch' must be a non-empty string when supplied")
            branch = validate_code_source_ref(branch.strip())
        body: dict[str, Any] = {"name": context, "state": _GITLAB_STATUS_STATES[state]}
        description = optional_string_field(data, "description", forge="GitLab")
        if description is not None:
            body["description"] = description
        target_url = optional_string_field(data, "target_url", forge="GitLab")
        if target_url is not None:
            body["target_url"] = target_url
        enforcement: dict[str, Any] | None = None
        if branch is not None:
            enforcement = await self._read_required_check_enforcement(encoded, branch, context)
        response = await self._call_api("POST", f"/projects/{encoded}/statuses/{sha}", json=body)
        published = json_object(response) or {}
        result: dict[str, Any] = {
            "check": {
                "context": context,
                "state": state,
                "description": body.get("description", ""),
                "sha": sha,
                "target_url": body.get("target_url"),
                "status_id": published.get("id"),
                "url": published.get("web_url") or published.get("url"),
            },
        }
        if enforcement is not None:
            result["enforcement"] = enforcement
        return result


# Per-resource dispatch tables for :meth:`GitLabConnector.query` /
# :meth:`GitLabConnector.write` (resource string -> unbound handler; unknown
# resources raise ValueError in the dispatcher).
_QUERY_HANDLERS: dict[str, Callable[[GitLabConnector, ConnectorQuery], Awaitable[ConnectorResult]]] = {
    "projects": GitLabConnector._query_projects,
    "project": GitLabConnector._query_project,
    "repo": GitLabConnector._query_project,
    "ref": GitLabConnector._query_ref,
    "file": GitLabConnector._query_file,
    "tree": GitLabConnector._query_tree,
    "mrs": GitLabConnector._query_merge_requests,
    "merge_requests": GitLabConnector._query_merge_requests,
    "merge_request": GitLabConnector._query_merge_request,
    "mr_changes": GitLabConnector._query_mr_changes,
    "pr_diff": GitLabConnector._query_mr_diff,
    "pr_files": GitLabConnector._query_mr_files,
    "pull_reviews": GitLabConnector._query_mr_reviews,
    "checks": GitLabConnector._query_checks,
    "issues": GitLabConnector._query_issues,
    "issue": GitLabConnector._query_issue,
    "labels": GitLabConnector._query_labels,
    "label": GitLabConnector._query_label,
    "milestones": GitLabConnector._query_milestones,
    "issue_notes": GitLabConnector._query_issue_notes,
    "issue_discussions": GitLabConnector._query_issue_discussions,
    "branch": GitLabConnector._query_branch,
    "branches": GitLabConnector._query_branches,
    "branch_protection": GitLabConnector._query_branch_protection,
    "tags": GitLabConnector._query_tags,
    "pipelines": GitLabConnector._query_pipelines,
    "jobs": GitLabConnector._query_jobs,
}

_WRITE_HANDLERS: dict[str, Callable[[GitLabConnector, ConnectorPayload], Awaitable[dict[str, Any]]]] = {
    "file": GitLabConnector._write_file,
    "files": GitLabConnector._write_files,
    "commit": GitLabConnector._write_files,
    "file_delete": GitLabConnector._write_file_delete,
    "branch": GitLabConnector._write_branch,
    "mr": GitLabConnector._write_merge_request,
    "merge_request": GitLabConnector._write_merge_request,
    "mr_comment": GitLabConnector._write_mr_comment,
    "mr_note": GitLabConnector._write_mr_comment,
    "mr_merge": GitLabConnector._write_mr_merge,
    "mr_approve": GitLabConnector._write_mr_approve,
    "mr_review": GitLabConnector._write_mr_review,
    "mr_approval_request": GitLabConnector._write_mr_approval_request,
    "mr_labels": GitLabConnector._write_mr_labels,
    "issue": GitLabConnector._write_issue,
    "issue_update": GitLabConnector._write_issue_update,
    "issue_note": GitLabConnector._write_issue_note,
    "issue_label": GitLabConnector._write_issue_label,
    "label": GitLabConnector._write_label,
    "milestone": GitLabConnector._write_milestone,
    "pipeline_run": GitLabConnector._write_pipeline_run,
    "commit_status": GitLabConnector._write_commit_status,
}
