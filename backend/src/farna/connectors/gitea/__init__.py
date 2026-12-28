"""GiteaConnector — async Gitea API connector for self-hosted Gitea instances."""

import base64
from collections.abc import Sequence
from typing import Any, ClassVar
from urllib.parse import quote

import httpx

from farna.connectors._egress import egress_ssl_context
from farna.connectors._safe_page import bounded_page
from farna.connectors._safe_page import safe_records_list as _safe_records_list
from farna.connectors.base import (
    ConnectorBase,
    ConnectorPayload,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
    health_check_failure,
    validate_code_source_number,
    validate_code_source_ref,
    validate_code_source_segment,
)
from farna.connectors.required_check import (
    REQUIRED_CHECK_CONTEXT,
    VERDICT_STATES,
    build_enforcement_record,
    unreadable_protection_record,
    validate_commit_sha,
    validate_owner_repo,
)
from farna.core.ssrf import pinned_async_client_sync

__all__ = [
    "REQUIRED_CHECK_CONTEXT",
    "REQUIRED_SCOPES",
    "GiteaConnector",
]

REQUIRED_SCOPES = frozenset({"read:user", "read:repository", "write:repository"})


def _page_from_cursor(cursor: str | None) -> int:
    if cursor and cursor.isdigit():
        return int(cursor)
    return 1


def _next_page_cursor(page: int, count: int, limit: int) -> str | None:
    if count >= limit:
        return str(page + 1)
    return None


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    """Return *response*'s JSON body when it is an object, else ``None``.

    A malformed or non-object body is unreadable configuration (reported as
    ``protection_unreadable``), never a crash and never advisory.
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _parse_status_check_config(body: dict[str, Any]) -> tuple[bool, list[str]] | None:
    """Read (enable_status_check, status_check_contexts) from a protection object.

    Returns ``None`` when the status-check fields are missing or cannot be
    interpreted (an older instance or unknown shape) so the caller reports
    ``protection_unreadable`` instead of guessing advisory.
    """
    enable_status_check = body.get("enable_status_check")
    if not isinstance(enable_status_check, bool):
        return None
    raw_contexts = body.get("status_check_contexts")
    if not isinstance(raw_contexts, list) or any(not isinstance(item, str) for item in raw_contexts):
        return None
    return enable_status_check, list(dict.fromkeys(raw_contexts))


class GiteaConnector(ConnectorBase):
    """Read/write Gitea via the REST API v1.

    Gitea is a self-hosted Git service. The ``base_url`` must point to the
    Gitea instance root (e.g. ``https://gitea.example.com``). The API is
    at ``/api/v1`` relative to the base URL.

    Supported query resources:
      "repos"   — list repositories accessible to the token
      "file"    — read a file; filters: {"repo": "owner/repo", "path": "...", "ref": "main"}
      "pulls"   — list pull requests; filters: {"repo": "owner/repo", "state": "open"}
      "issues"  — list issues; filters: {"repo": "owner/repo", "state": "open"}
      "branch_protection" — read a branch's protection and report whether the Farna required
                 check context is in its required status checks; filters: {"repo": ...,
                 "branch": ...} and optional "context" (default REQUIRED_CHECK_CONTEXT).
                 Returns ONE record: {context, branch, protected, status_checks_required,
                 enforced, state, required_contexts, required_checks, reason}. A branch
                 with no protection rule returns protected=False / enforced=False
                 (state="advisory", reason="branch_not_protected"), not an error; a
                 protection response whose fields cannot be read returns state="unknown"
                 (reason "protection_unreadable") so a caller can fail closed.

    Supported write resources:
      "file"    — create/update a file; data: {"repo": ..., "path": ..., "content": ...,
                 "message": ..., "sha": <required for update>}
      "pull"    — create a pull request; data: {"repo": ..., "title": ...,
                 "head": ..., "base": ..., "body": ...}
      "issue"   — create an issue; data: {"repo": ..., "title": ..., "body": ...,
                 "assignees": ..., "labels": ...}
      "commit_status" — publish a Farna Control delivery verdict as a commit status;
                 data: {"repo": ..., "sha": ..., "state": "success"|"failure", optional
                 "context" (default REQUIRED_CHECK_CONTEXT), "description", "target_url",
                 "branch"}. Returns {"check": {...}}. When "branch" is supplied the
                 result also carries "enforcement" (the branch_protection read for that
                 branch and context). The read happens BEFORE the status is published, so
                 a protection-read failure leaves no status behind.
    """

    #: Label used in validation / unsupported-resource errors; ForgejoConnector
    #: overrides it while inheriting every resource.
    _forge_label: ClassVar[str] = "Gitea"

    def __init__(self, token: str, base_url: str = "https://codeberg.org") -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")

    def _credential_values(self) -> Sequence[str]:
        return (self._token,)

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.GITEA

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"token {self._token}",
            "Accept": "application/json",
        }

    def _client(self) -> httpx.AsyncClient:
        # PINNED TRANSPORT (FAR-520): validate + resolve the base_url's host
        # synchronously and pin the validated IP onto the transport, so the
        # connection never re-resolves the host at connect time (closes the
        # DNS-rebinding window). ``trust_env=False`` stops a proxy from
        # re-resolving the destination server-side and defeating the pin. The
        # validated host is ``self._base_url``; the API client base_url is the
        # same host with an ``/api/v1`` path suffix.
        return pinned_async_client_sync(
            self._base_url,
            base_url=f"{self._base_url}/api/v1",
            headers=self._headers(),
            timeout=30,
            verify=egress_ssl_context(self),
        )

    async def _get_missing_scopes(self) -> frozenset[str]:
        """Check the token's scopes against required scopes.

        Gitea's /api/v1/user endpoint doesn't return scope info in headers,
        so we infer missing scopes by testing specific endpoints.
        """
        try:
            async with self._client() as client:
                r = await client.get("/repos", params={"limit": 1})

            if r.status_code == 401:
                return REQUIRED_SCOPES

            if r.status_code == 403:
                return REQUIRED_SCOPES - {"read:repository"}

            return frozenset()
        except httpx.HTTPStatusError:
            return REQUIRED_SCOPES
        except (httpx.TimeoutException, httpx.ConnectError):
            return REQUIRED_SCOPES

    async def health_check(self) -> HealthResult:
        """Check API access by fetching the authenticated user."""
        try:
            async with self._client() as client:
                r = await client.get("/user")

            if r.status_code != 200:
                return HealthResult(ok=False, detail=self._redacted_detail(f"HTTP {r.status_code}: {r.text}")[:200])

            user_info = r.json()
            username = user_info.get("login", "")
        except httpx.HTTPStatusError as exc:
            return HealthResult(
                ok=False,
                detail=self._redacted_detail(f"Gitea API HTTP {exc.response.status_code}: {exc.response.text}")[:200],
            )
        except httpx.TimeoutException:
            return HealthResult(ok=False, detail="Gitea API timeout")
        except httpx.ConnectError:
            return HealthResult(ok=False, detail="Gitea API connection error")
        except ValueError as exc:
            return health_check_failure(exc, self._redacted_detail)

        missing = await self._get_missing_scopes()
        if missing:
            return HealthResult(
                ok=False,
                detail=f"Missing scopes: {', '.join(sorted(missing))}. Required: {', '.join(sorted(REQUIRED_SCOPES))}",
            )

        return HealthResult(ok=True, detail=username)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        async with self._client() as client:
            match q.resource:
                case "repos":
                    return await self._query_repos(client, q)
                case "repo":
                    return await self._query_repo(client, q)
                case "ref" | "branch":
                    return await self._query_ref(client, q)
                case "branches":
                    return await self._query_branches(client, q)
                case "tree":
                    return await self._query_tree(client, q)
                case "pull":
                    return await self._query_pull(client, q)
                case "file":
                    return await self._query_file(client, q)
                case "pulls":
                    return await self._query_pulls(client, q)
                case "issues":
                    return await self._query_issues(client, q)
                case "branch_protection":
                    return await self._query_branch_protection(client, q)
                case _:
                    raise ValueError(f"Unsupported {self._forge_label} resource: {q.resource!r}")

    @staticmethod
    def _encoded_repo(filters: dict[str, Any]) -> str:
        return quote(validate_code_source_segment(filters["repo"], "repo", allow_slash=True), safe="/")

    @staticmethod
    async def _paged_result(
        client: httpx.AsyncClient,
        path: str,
        q: ConnectorQuery,
        page: int,
        extra_params: dict[str, Any] | None = None,
    ) -> ConnectorResult:
        params: dict[str, Any] = {"limit": q.limit, **(extra_params or {})}
        if page > 1:
            params["page"] = page
        r = await client.get(path, params=params)
        r.raise_for_status()
        data = _safe_records_list(r.json())
        return ConnectorResult(records=data, total=len(data), next_cursor=_next_page_cursor(page, len(data), q.limit))

    async def _query_repos(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        return await self._paged_result(client, "/user/repos", q, _page_from_cursor(q.cursor))

    async def _query_repo(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        r = await client.get(f"/repos/{self._encoded_repo(q.filters)}")
        r.raise_for_status()
        return ConnectorResult(records=[r.json()])

    async def _query_ref(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        ref = validate_code_source_ref(q.filters.get("ref") or q.filters.get("name") or "")
        r = await client.get(f"/repos/{self._encoded_repo(q.filters)}/branches/{quote(ref, safe='')}")
        r.raise_for_status()
        return ConnectorResult(records=[r.json()])

    async def _query_branches(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        path = f"/repos/{self._encoded_repo(q.filters)}/branches"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor))

    async def _query_tree(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        ref = validate_code_source_ref(q.filters.get("ref", "main"))
        params = {"ref": ref}
        if q.filters.get("recursive"):
            params["recursive"] = "true"
        r = await client.get(f"/repos/{self._encoded_repo(q.filters)}/git/trees/{quote(ref, safe='')}", params=params)
        r.raise_for_status()
        body = r.json()
        entries = _safe_records_list(body.get("tree", []) if isinstance(body, dict) else [])
        path = q.filters.get("path")
        if path:
            prefix = str(path).rstrip("/") + "/"
            entries = [entry for entry in entries if (entry.get("path") or "").startswith(prefix)]
        page, next_cursor = bounded_page(entries, q.cursor, q.limit)
        return ConnectorResult(records=page, total=len(entries), next_cursor=next_cursor)

    async def _query_pull(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        r = await client.get(f"/repos/{self._encoded_repo(q.filters)}/pulls/{number}")
        r.raise_for_status()
        return ConnectorResult(records=[r.json()])

    async def _query_file(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        r = await client.get(
            f"/repos/{q.filters['repo']}/contents/{q.filters['path']}",
            params={"ref": q.filters.get("ref", "main")},
        )
        r.raise_for_status()
        info: dict[str, Any] = r.json()
        if "content" in info and info.get("encoding") == "base64":
            info["content"] = base64.b64decode(info["content"]).decode("utf-8")
        return ConnectorResult(records=[info])

    async def _query_pulls(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        path = f"/repos/{q.filters['repo']}/pulls"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor), {"state": q.filters.get("state", "open")})

    async def _query_issues(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        path = f"/repos/{q.filters['repo']}/issues"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor), {"state": q.filters.get("state", "open")})

    def _require_filter(self, filters: dict[str, Any], key: str, resource: str) -> str:
        """Get a required query filter or raise a descriptive ValueError."""
        if key not in filters:
            raise ValueError(f"{self._forge_label} {resource} query requires '{key}' filter")
        value = filters[key]
        if not isinstance(value, str):
            raise ValueError(f"{self._forge_label} {resource} query filter '{key}' must be a string")
        return value

    def _require_write_field(self, data: dict[str, Any], key: str, resource: str) -> str:
        """Get a required write field or raise a descriptive ValueError."""
        if key not in data:
            raise ValueError(f"{self._forge_label} {resource} write requires '{key}' in data")
        value = data[key]
        if not isinstance(value, str):
            raise ValueError(f"{self._forge_label} {resource} write field '{key}' must be a string")
        return value

    async def _query_branch_protection(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        """Read a branch's protection; report whether our check is required.

        The result record is the structured enforced-versus-advisory dict built
        by :func:`farna.connectors.required_check.build_enforcement_record`. A
        branch GET 404 propagates (a missing repo/branch is an error, not
        advisory); an unprotected branch is a legitimate advisory answer; a
        protection config that cannot be interpreted is reported as
        ``protection_unreadable`` so a caller fails closed.
        """
        label = self._forge_label
        owner_repo = validate_owner_repo(
            self._require_filter(q.filters, "repo", "branch_protection"),
            forge=label,
            resource="branch_protection",
        )
        raw_branch = self._require_filter(q.filters, "branch", "branch_protection")
        branch = raw_branch.strip()
        if not branch:
            raise ValueError(f"{label} branch_protection query requires a non-empty 'branch' filter")
        branch = validate_code_source_ref(branch)
        context = q.filters.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError(f"{label} branch_protection query filter 'context' must be a non-empty string")
        record = await self._read_required_check_enforcement(client, owner_repo, branch, context)
        return ConnectorResult(records=[record], total=1)

    async def _read_protection_rule(
        self,
        client: httpx.AsyncClient,
        owner_repo: str,
        branch_body: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Resolve the effective protection object for a protected branch.

        When the branch names an effective protection rule, fetch it from
        ``/branch_protections/{name}``; otherwise the branch object itself
        carries the status-check fields. Returns ``None`` when the rule could
        not be read (404, non-object/invalid JSON, or an unreadable name) so the
        caller reports ``protection_unreadable`` — fail closed, never advisory.
        """
        name = branch_body.get("effective_branch_protection_name")
        if name is None or name == "":
            return branch_body
        if not isinstance(name, str):
            return None
        stripped_name = name.strip()
        if not stripped_name:
            return branch_body
        try:
            response = await client.get(f"/repos/{owner_repo}/branch_protections/{quote(stripped_name, safe='')}")
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return _json_object(response)

    async def _read_required_check_enforcement(
        self,
        client: httpx.AsyncClient,
        owner_repo: str,
        branch: str,
        context: str,
    ) -> dict[str, Any]:
        """Read branch protection for one branch/context; never advisory on error."""
        encoded_branch = quote(branch, safe="")
        response = await client.get(f"/repos/{owner_repo}/branches/{encoded_branch}")
        response.raise_for_status()
        branch_body = _json_object(response)
        if branch_body is None:
            return unreadable_protection_record(context, branch)
        protected = branch_body.get("protected")
        if not isinstance(protected, bool):
            return unreadable_protection_record(context, branch)
        if not protected:
            return build_enforcement_record(
                context=context,
                branch=branch,
                protected=False,
                status_checks_required=False,
                required_contexts=[],
                required_checks=[],
            )
        protection_body = await self._read_protection_rule(client, owner_repo, branch_body)
        if protection_body is None:
            return unreadable_protection_record(context, branch)
        parsed = _parse_status_check_config(protection_body)
        if parsed is None:
            return unreadable_protection_record(context, branch)
        enable_status_check, contexts = parsed
        if not enable_status_check:
            return build_enforcement_record(
                context=context,
                branch=branch,
                protected=True,
                status_checks_required=False,
                required_contexts=[],
                required_checks=[],
            )
        return build_enforcement_record(
            context=context,
            branch=branch,
            protected=True,
            status_checks_required=True,
            required_contexts=contexts,
        )

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        async with self._client() as client:
            match payload.resource:
                case "file":
                    return await self._write_file(client, payload)
                case "pull":
                    return await self._write_pull(client, payload)
                case "issue":
                    return await self._write_issue(client, payload)
                case "branch":
                    return await self._write_branch(client, payload)
                case "review":
                    return await self._write_review(client, payload)
                case "commit_status":
                    return await self._write_commit_status(client, payload)
                case _:
                    raise ValueError(f"Unsupported {self._forge_label} write resource: {payload.resource!r}")

    async def _write_file(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = payload.data["repo"]
        path = payload.data["path"]
        body: dict[str, Any] = {
            "content": payload.data["content"],
            "message": payload.data.get("message", "Update via Farna Control"),
        }
        if payload.data.get("branch"):
            body["branch"] = payload.data["branch"]
        if payload.data.get("sha"):
            body["sha"] = payload.data["sha"]
        r = await client.put(f"/repos/{owner_repo}/contents/{path}", json=body)
        r.raise_for_status()
        result: dict[str, Any] = r.json()
        return result

    async def _write_pull(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = payload.data["repo"]
        body = {
            "title": payload.data["title"],
            "head": payload.data["head"],
            "base": payload.data.get("base", "main"),
        }
        if "body" in payload.data:
            body["body"] = payload.data["body"]
        r = await client.post(f"/repos/{owner_repo}/pulls", json=body)
        r.raise_for_status()
        pr: dict[str, Any] = r.json()
        return pr

    async def _write_issue(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = payload.data["repo"]
        body: dict[str, Any] = {"title": payload.data["title"]}
        if "body" in payload.data:
            body["body"] = payload.data["body"]
        if "assignees" in payload.data:
            body["assignees"] = payload.data["assignees"]
        if "labels" in payload.data:
            body["labels"] = payload.data["labels"]
        r = await client.post(f"/repos/{owner_repo}/issues", json=body)
        r.raise_for_status()
        issue: dict[str, Any] = r.json()
        return issue

    async def _write_branch(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = quote(validate_code_source_segment(payload.data["repo"], "repo", allow_slash=True), safe="/")
        body = {
            "new_branch_name": validate_code_source_ref(payload.data["branch"]),
            "old_branch_name": validate_code_source_ref(payload.data.get("from_ref", payload.data.get("ref", "main"))),
        }
        r = await client.post(f"/repos/{owner_repo}/branches", json=body)
        r.raise_for_status()
        result = r.json()
        return result if isinstance(result, dict) else {"result": result}

    async def _write_review(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        owner_repo = quote(validate_code_source_segment(payload.data["repo"], "repo", allow_slash=True), safe="/")
        number = validate_code_source_number(payload.data.get("pull_number") or payload.data.get("index"))
        body = {
            "event": payload.data["event"],
            "body": payload.data.get("body", ""),
        }
        r = await client.post(f"/repos/{owner_repo}/pulls/{number}/reviews", json=body)
        r.raise_for_status()
        review = r.json()
        return review if isinstance(review, dict) else {"result": review}

    async def _write_commit_status(self, client: httpx.AsyncClient, payload: ConnectorPayload) -> dict[str, Any]:
        """Publish a Farna Control verdict as a commit status.

        Every input is validated BEFORE any network call, so a malformed payload
        never reaches the forge. When ``branch`` is supplied the branch-protection
        read runs BEFORE the status is posted, so a token that may write statuses
        but not read protection fails before a real side effect.
        """
        label = self._forge_label
        data = payload.data
        owner_repo = validate_owner_repo(
            self._require_write_field(data, "repo", "commit_status"),
            forge=label,
            resource="commit_status",
        )
        sha = validate_commit_sha(
            self._require_write_field(data, "sha", "commit_status"),
            forge=label,
            resource="commit_status",
        )
        state = self._require_write_field(data, "state", "commit_status")
        if state not in VERDICT_STATES:
            raise ValueError(f"{label} commit_status 'state' must be one of {sorted(VERDICT_STATES)}; got {state!r}")
        context = data.get("context", REQUIRED_CHECK_CONTEXT)
        if not isinstance(context, str) or not context:
            raise ValueError(f"{label} commit_status 'context' must be a non-empty string")
        branch = data.get("branch")
        if branch is not None:
            if not isinstance(branch, str) or not branch:
                raise ValueError(f"{label} commit_status 'branch' must be a non-empty string when supplied")
            branch = validate_code_source_ref(branch)
        body: dict[str, Any] = {"state": state, "context": context}
        if "description" in data:
            if not isinstance(data["description"], str):
                raise ValueError(f"{label} commit_status 'description' must be a string")
            body["description"] = data["description"]
        if "target_url" in data:
            if not isinstance(data["target_url"], str):
                raise ValueError(f"{label} commit_status 'target_url' must be a string")
            body["target_url"] = data["target_url"]
        enforcement: dict[str, Any] | None = None
        if branch is not None:
            enforcement = await self._read_required_check_enforcement(client, owner_repo, branch, context)
        r = await client.post(f"/repos/{owner_repo}/statuses/{sha}", json=body)
        r.raise_for_status()
        published = r.json()
        if not isinstance(published, dict):
            published = {}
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
