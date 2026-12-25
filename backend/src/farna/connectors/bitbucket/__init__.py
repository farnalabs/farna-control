"""BitbucketConnector — async Bitbucket Cloud API connector."""

from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlparse

import httpx

from farna.connectors._egress import egress_ssl_context
from farna.connectors._safe_cursor import safe_cursor as _safe_cursor
from farna.connectors._safe_page import bounded_page
from farna.connectors._safe_page import safe_paging_total as _safe_paging_total
from farna.connectors._safe_page import safe_records as _safe_records
from farna.connectors.base import (
    ConnectorBase,
    ConnectorPartialWriteError,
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
from farna.connectors.security import basic_auth_wire_secrets
from farna.core.ssrf import pinned_async_client_sync

_BITBUCKET_API = "https://api.bitbucket.org/2.0"


def _page_params(cursor: str | None, limit: int) -> dict[str, Any]:
    params: dict[str, Any] = {"pagelen": limit}
    if not cursor:
        return params
    page: int | None = None
    if cursor.isdigit():
        page = int(cursor)
    else:
        values = parse_qs(urlparse(cursor).query).get("page")
        if values and values[0].isdigit():
            page = int(values[0])
    if page is not None:
        params["page"] = page
    return params


def _next_cursor(body: Any) -> str | None:
    if isinstance(body, dict):
        return _safe_cursor(body.get("next"))
    return None


class BitbucketConnector(ConnectorBase):
    """Read/write Bitbucket Cloud via the REST API v2.0.

    Supports two authentication modes:
      - OAuth 2.0: pass ``token`` (Bearer token)
      - App password: pass ``username`` and ``app_password`` (HTTP Basic)

    Supported query resources:
      "repos"   — list repositories for a workspace; filters: {"workspace": "myteam"}
      "file"    — read a file; filters: {"workspace": "myteam", "repo": "slug",
                 "path": "...", "ref": "main"}
      "pulls"   — list pull requests; filters: {"workspace": "myteam", "repo": "slug",
                 "state": "OPEN"}
      "pr_diff" — get raw diff of a pull request
      "pr_files" — list changed files of a pull request (diffstat)
      "pull_reviews" — list pull request comments
      "checks"  — list commit statuses for a commit SHA
      "issues"  — list issues; filters: {"workspace": "myteam", "repo": "slug",
                 "state": "new"}

    Supported write resources:
      "file"    — create/update a file; data: {"workspace": ..., "repo": ..., "path": ...,
                 "content": ..., "message": ...}
      "pull"    — create a pull request; data: {"workspace": ..., "repo": ...,
                 "title": ..., "source_branch": ..., "target_branch": ...,
                 "description": ...}
    """

    def __init__(
        self,
        token: str | None = None,
        username: str | None = None,
        app_password: str | None = None,
    ) -> None:
        if token:
            self._auth_header = {"Authorization": f"Bearer {token}"}
            # Captured for credential redaction of echoed upstream detail
            # (``ConnectorBase._credential_values``); empty for the Bearer mode.
            self._credential: str = token
            self._basic_secrets: tuple[str, ...] = ()
        elif username and app_password:
            # FAR-1651Fix1: the reflected ``Authorization: Basic <b64>`` header
            # (and its decoded ``user:password`` form) do NOT contain the raw
            # app password, so both wire forms must be redactable too. Mirrors
            # the rest-connector precedent (``RestConnector._collect_basic_secrets``).
            raw, encoded, header = basic_auth_wire_secrets(username, app_password)
            self._auth_header = {"Authorization": header}
            self._credential = app_password
            self._basic_secrets = (raw, encoded, header)
        else:
            raise ValueError("Provide either token (OAuth 2.0) or username+app_password")

    def _credential_values(self) -> Sequence[str]:
        return (self._credential, *self._basic_secrets)

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.BITBUCKET

    def _headers(self) -> dict[str, str]:
        return {
            **self._auth_header,
            "Accept": "application/json",
        }

    def _client(self) -> httpx.AsyncClient:
        return pinned_async_client_sync(
            _BITBUCKET_API,
            base_url=_BITBUCKET_API,
            headers=self._headers(),
            timeout=30,
            verify=egress_ssl_context(self),
        )

    async def health_check(self) -> HealthResult:
        """Verify API access by fetching the authenticated user."""
        try:
            async with self._client() as client:
                r = await client.get("/user")

            if r.status_code != 200:
                return HealthResult(ok=False, detail=self._redacted_detail(f"HTTP {r.status_code}: {r.text}")[:200])

            user_info = r.json()
            if not isinstance(user_info, dict):
                return HealthResult(ok=True, detail="")
            username = user_info.get("username", "") or user_info.get("display_name", "")
            return HealthResult(ok=True, detail=username)
        except httpx.HTTPStatusError as exc:
            return HealthResult(
                ok=False,
                detail=self._redacted_detail(f"Bitbucket API HTTP {exc.response.status_code}: {exc.response.text}")[:200],
            )
        except httpx.TimeoutException:
            return HealthResult(ok=False, detail="Bitbucket API timeout")
        except httpx.ConnectError:
            return HealthResult(ok=False, detail="Bitbucket API connection error")
        except ValueError as exc:
            return health_check_failure(exc, self._redacted_detail)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        async with self._client() as client:
            match q.resource:
                case "repos":
                    return await self._query_repos(client, q)
                case "repo":
                    workspace = quote(validate_code_source_segment(self._require_filter(q.filters, "workspace", "repo"), "workspace"), safe="")
                    repo = quote(validate_code_source_segment(self._require_filter(q.filters, "repo", "repo"), "repo"), safe="")
                    r = await client.get(f"/repositories/{workspace}/{repo}")
                    r.raise_for_status()
                    return ConnectorResult(records=[r.json()])
                case "ref":
                    workspace = quote(validate_code_source_segment(self._require_filter(q.filters, "workspace", "ref"), "workspace"), safe="")
                    repo = quote(validate_code_source_segment(self._require_filter(q.filters, "repo", "ref"), "repo"), safe="")
                    ref = validate_code_source_ref(self._require_filter(q.filters, "ref", "ref"))
                    r = await client.get(f"/repositories/{workspace}/{repo}/refs/branches/{quote(ref, safe='')}")
                    r.raise_for_status()
                    return ConnectorResult(records=[r.json()])
                case "branches":
                    workspace = quote(validate_code_source_segment(self._require_filter(q.filters, "workspace", "branches"), "workspace"), safe="")
                    repo = quote(validate_code_source_segment(self._require_filter(q.filters, "repo", "branches"), "repo"), safe="")
                    r = await client.get(f"/repositories/{workspace}/{repo}/refs/branches", params=_page_params(q.cursor, q.limit))
                    r.raise_for_status()
                    body = r.json()
                    return ConnectorResult(records=_safe_records(body, "values"), total=_safe_paging_total(body, "size"), next_cursor=_next_cursor(body))
                case "tree":
                    workspace = quote(validate_code_source_segment(self._require_filter(q.filters, "workspace", "tree"), "workspace"), safe="")
                    repo = quote(validate_code_source_segment(self._require_filter(q.filters, "repo", "tree"), "repo"), safe="")
                    ref = validate_code_source_ref(q.filters.get("ref", "main"))
                    path = q.filters.get("path", "")
                    r = await client.get(
                        f"/repositories/{workspace}/{repo}/src/{quote(ref, safe='')}/{quote(path, safe='/')}",
                        headers={**self._headers(), "Accept": "application/json"},
                    )
                    r.raise_for_status()
                    try:
                        body = r.json()
                    except ValueError:
                        return ConnectorResult(records=[{"path": path, "content": r.text, "ref": ref}])
                    if not isinstance(body, dict) or not isinstance(body.get("values"), list):
                        return ConnectorResult(records=[{"path": path, "content": r.text, "ref": ref}])
                    entries = [{"path": item} if isinstance(item, str) else item for item in body["values"]]
                    page, next_cursor = bounded_page(entries, q.cursor, q.limit)
                    return ConnectorResult(records=page, total=len(entries), next_cursor=next_cursor)
                case "pull":
                    workspace = quote(validate_code_source_segment(self._require_filter(q.filters, "workspace", "pull"), "workspace"), safe="")
                    repo = quote(validate_code_source_segment(self._require_filter(q.filters, "repo", "pull"), "repo"), safe="")
                    number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
                    r = await client.get(f"/repositories/{workspace}/{repo}/pullrequests/{number}")
                    r.raise_for_status()
                    return ConnectorResult(records=[r.json()])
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
                    raise ValueError(f"Unsupported Bitbucket resource: {q.resource!r}")

    @staticmethod
    def _require_filter(q: ConnectorQuery | dict[str, Any], key: str, resource: str) -> str:
        filters = q.filters if isinstance(q, ConnectorQuery) else q
        value = filters.get(key)
        if not value:
            raise ValueError(f"Bitbucket {resource} query requires '{key}' filter")
        return cast(str, value)

    async def _query_repos(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = q.filters.get("workspace", "")
        r = await client.get(
            f"/repositories/{workspace}",
            params=_page_params(q.cursor, q.limit),
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def _query_file(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = self._require_filter(q, "workspace", "file")
        repo = self._require_filter(q, "repo", "file")
        path = self._require_filter(q, "path", "file")
        ref = q.filters.get("ref", "main")
        r = await client.get(
            f"/repositories/{workspace}/{repo}/src/{quote(ref, safe='')}/{quote(path, safe='/')}",
            headers={**self._headers(), "Accept": "*/*"},
        )
        r.raise_for_status()
        return ConnectorResult(records=[{"content": r.text, "path": path, "ref": ref}])

    async def _query_pulls(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = self._require_filter(q, "workspace", "pulls")
        repo = self._require_filter(q, "repo", "pulls")
        state = q.filters.get("state", "OPEN")
        params = _page_params(q.cursor, q.limit)
        params["state"] = state
        r = await client.get(
            f"/repositories/{workspace}/{repo}/pullrequests",
            params=params,
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def _query_issues(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = self._require_filter(q, "workspace", "issues")
        repo = self._require_filter(q, "repo", "issues")
        params = _page_params(q.cursor, q.limit)
        if "state" in q.filters:
            params["state"] = q.filters["state"]
        r = await client.get(
            f"/repositories/{workspace}/{repo}/issues",
            params=params,
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def _query_pr_diff(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = quote(validate_code_source_segment(self._require_filter(q, "workspace", "pr_diff"), "workspace"), safe="")
        repo = quote(validate_code_source_segment(self._require_filter(q, "repo", "pr_diff"), "repo"), safe="")
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        r = await client.get(f"/repositories/{workspace}/{repo}/pullrequests/{number}/diff")
        r.raise_for_status()
        return ConnectorResult(records=[{"diff": r.text}], total=1)

    async def _query_pr_files(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = quote(validate_code_source_segment(self._require_filter(q, "workspace", "pr_files"), "workspace"), safe="")
        repo = quote(validate_code_source_segment(self._require_filter(q, "repo", "pr_files"), "repo"), safe="")
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        r = await client.get(
            f"/repositories/{workspace}/{repo}/pullrequests/{number}/diffstat",
            params=_page_params(q.cursor, q.limit),
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def _query_pr_reviews(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = quote(validate_code_source_segment(self._require_filter(q, "workspace", "pull_reviews"), "workspace"), safe="")
        repo = quote(validate_code_source_segment(self._require_filter(q, "repo", "pull_reviews"), "repo"), safe="")
        number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
        r = await client.get(
            f"/repositories/{workspace}/{repo}/pullrequests/{number}/comments",
            params=_page_params(q.cursor, q.limit),
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def _query_checks(self, client: httpx.AsyncClient, q: ConnectorQuery) -> ConnectorResult:
        workspace = quote(validate_code_source_segment(self._require_filter(q, "workspace", "checks"), "workspace"), safe="")
        repo = quote(validate_code_source_segment(self._require_filter(q, "repo", "checks"), "repo"), safe="")
        ref = validate_code_source_ref(self._require_filter(q, "sha", "checks"))
        r = await client.get(
            f"/repositories/{workspace}/{repo}/commit/{quote(ref, safe='')}/statuses",
            params=_page_params(q.cursor, q.limit),
        )
        r.raise_for_status()
        body = r.json()
        return ConnectorResult(
            records=_safe_records(body, "values"),
            total=_safe_paging_total(body, "size"),
            next_cursor=_next_cursor(body),
        )

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        async with self._client() as client:
            match payload.resource:
                case "branch":
                    workspace = quote(validate_code_source_segment(payload.data["workspace"], "workspace"), safe="")
                    repo = quote(validate_code_source_segment(payload.data["repo"], "repo"), safe="")
                    source_ref = validate_code_source_ref(payload.data.get("from_ref", payload.data.get("ref", "main")))
                    source_r = await client.get(f"/repositories/{workspace}/{repo}/refs/branches/{quote(source_ref, safe='')}")
                    source_r.raise_for_status()
                    source_body = source_r.json()
                    target_hash = source_body.get("target", {}).get("hash", "")
                    r = await client.post(
                        f"/repositories/{workspace}/{repo}/refs/branches",
                        json={"name": validate_code_source_ref(payload.data["branch"]), "target": {"hash": target_hash}},
                    )
                    r.raise_for_status()
                    created_branch: dict[str, Any] = r.json()
                    return created_branch
                case "pull_review":
                    workspace = quote(validate_code_source_segment(payload.data["workspace"], "workspace"), safe="")
                    repo = quote(validate_code_source_segment(payload.data["repo"], "repo"), safe="")
                    number = validate_code_source_number(payload.data["pull_number"])
                    decision = payload.data.get("decision")
                    if decision in {"approve", "request_changes"}:
                        action = "approve" if decision == "approve" else "request-changes"
                        r = await client.post(f"/repositories/{workspace}/{repo}/pullrequests/{number}/{action}")
                        r.raise_for_status()
                        action_body = r.json()
                        review_result: dict[str, Any] = action_body if isinstance(action_body, dict) else {"result": action_body}
                        review_body = str(payload.data.get("body") or "")
                        if review_body.strip():
                            try:
                                comment_r = await client.post(
                                    f"/repositories/{workspace}/{repo}/pullrequests/{number}/comments",
                                    json={"content": {"raw": review_body}},
                                )
                                comment_r.raise_for_status()
                                parsed_comment = comment_r.json()
                                if not isinstance(parsed_comment, dict):
                                    raise ValueError("Bitbucket comment response is not an object")
                            except (httpx.HTTPError, ValueError) as exc:
                                posted_id = str(review_result.get("id") or "") or None
                                raise ConnectorPartialWriteError(
                                    f"Bitbucket review decision succeeded but the review body comment failed: {exc}",
                                    posted_id=posted_id,
                                ) from exc
                            comment: dict[str, Any] = parsed_comment
                            review_result["comment"] = comment
                            if comment.get("id") is not None:
                                review_result["id"] = comment["id"]
                        return review_result
                    if decision == "comment":
                        r = await client.post(
                            f"/repositories/{workspace}/{repo}/pullrequests/{number}/comments",
                            json={"content": {"raw": payload.data.get("body", "")}},
                        )
                        r.raise_for_status()
                        comment_body = r.json()
                        return comment_body if isinstance(comment_body, dict) else {"result": comment_body}
                    raise ValueError("Bitbucket review decision must be one of approve, request_changes, comment")
                case "file":
                    workspace = payload.data["workspace"]
                    repo = payload.data["repo"]
                    path = payload.data["path"]
                    body: dict[str, Any] = {
                        "message": payload.data.get("message", "Update via Farna Control"),
                        "branch": payload.data.get("branch", "main"),
                        path: payload.data["content"],
                    }
                    r = await client.post(
                        f"/repositories/{workspace}/{repo}/src",
                        data=body,
                    )
                    r.raise_for_status()
                    result: dict[str, Any] = r.json()
                    return result
                case "pull":
                    workspace = payload.data["workspace"]
                    repo = payload.data["repo"]
                    body = {
                        "title": payload.data["title"],
                        "source": {"branch": {"name": payload.data["source_branch"]}},
                        "destination": {"branch": {"name": payload.data.get("target_branch", "main")}},
                    }
                    if "description" in payload.data:
                        body["description"] = payload.data["description"]
                    r = await client.post(
                        f"/repositories/{workspace}/{repo}/pullrequests",
                        json=body,
                    )
                    r.raise_for_status()
                    pr: dict[str, Any] = r.json()
                    return pr
                case _:
                    raise ValueError(f"Unsupported Bitbucket write resource: {payload.resource!r}")
