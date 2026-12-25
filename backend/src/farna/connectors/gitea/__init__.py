"""GiteaConnector — async Gitea API connector for self-hosted Gitea instances."""

import base64
from collections.abc import Sequence
from typing import Any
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
from farna.core.ssrf import pinned_async_client_sync

REQUIRED_SCOPES = frozenset({"read:user", "read:repository", "write:repository"})


def _page_from_cursor(cursor: str | None) -> int:
    if cursor and cursor.isdigit():
        return int(cursor)
    return 1


def _next_page_cursor(page: int, count: int, limit: int) -> str | None:
    if count >= limit:
        return str(page + 1)
    return None


class GiteaConnector(ConnectorBase):
    """Read/write Gitea via the REST API v1.

    Gitea is a self-hosted Git service. The ``base_url`` must point to the
    Gitea instance root (e.g. ``https://gitea.example.com``). The API is
    at ``/api/v1`` relative to the base URL.

    Supported query resources:
      "repos"   — list repositories accessible to the token
      "file"    — read a file; filters: {"repo": "owner/repo", "path": "...", "ref": "main"}
      "pulls"   — list pull requests; filters: {"repo": "owner/repo", "state": "open"}
      "pr_diff" — get raw diff of a pull request
      "pr_files" — list changed files of a pull request
      "pull_reviews" — list reviews on a pull request
      "checks"  — list commit statuses for a commit ref
      "issues"  — list issues; filters: {"repo": "owner/repo", "state": "open"}

    Supported write resources:
      "file"    — create/update a file; data: {"repo": ..., "path": ..., "content": ...,
                 "message": ..., "sha": <required for update>}
      "pull"    — create a pull request; data: {"repo": ..., "title": ...,
                 "head": ..., "base": ..., "body": ...}
      "issue"   — create an issue; data: {"repo": ..., "title": ..., "body": ...,
                 "assignees": ..., "labels": ...}
    """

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
                case "pr_diff":
                    return await self._query_pr_diff(client, q)
                case "pr_files":
                    return await self._query_pr_files(client, q)
                case "pull_reviews":
                    return await self._query_pr_reviews(client, q)
                case "checks":
                    return await self._query_checks(client, q)
                case "issues":
                    return await self._query_issues(client, q)
                case _:
                    raise ValueError(f"Unsupported Gitea resource: {q.resource!r}")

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

    async def _query_pr_diff(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        r = await client.get(f"/repos/{self._encoded_repo(q.filters)}/pulls/{number}.diff")
        r.raise_for_status()
        return ConnectorResult(records=[{"diff": r.text}], total=1)

    async def _query_pr_files(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        path = f"/repos/{self._encoded_repo(q.filters)}/pulls/{number}/files"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor))

    async def _query_pr_reviews(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        path = f"/repos/{self._encoded_repo(q.filters)}/pulls/{number}/reviews"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor))

    async def _query_checks(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        ref = validate_code_source_ref(q.filters.get("sha") or q.filters.get("ref") or "")
        path = f"/repos/{self._encoded_repo(q.filters)}/commits/{quote(ref, safe='')}/statuses"
        return await self._paged_result(client, path, q, _page_from_cursor(q.cursor))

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
                case _:
                    raise ValueError(f"Unsupported Gitea write resource: {payload.resource!r}")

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
