"""AzureReposConnector — async Azure Repos (Azure DevOps) API connector."""

import base64
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

import httpx

from farna.connectors._egress import egress_ssl_context
from farna.connectors._safe_page import bounded_page
from farna.connectors._safe_page import safe_paging_total as _safe_paging_total
from farna.connectors._safe_page import safe_records as _safe_records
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
from farna.connectors.security import basic_auth_wire_secrets
from farna.core.ssrf import pinned_async_client_sync


def _entry_path(entry: dict[str, Any]) -> str:
    path = (entry.get("item") or {}).get("path") or ""
    return str(path).lstrip("/")


def _azure_pr_refs(q: ConnectorQuery) -> tuple[str, str, str, str]:
    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
    number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
    return project, repo, number, f"/{project}/_apis/git/repositories/{repo}/pullrequests/{number}"


async def _azure_pr_change_entries(client: httpx.AsyncClient, q: ConnectorQuery) -> list[dict[str, Any]]:
    _, _, _, base = _azure_pr_refs(q)
    iterations_r = await client.get(f"{base}/iterations", params={"api-version": "7.0"})
    iterations_r.raise_for_status()
    iterations = _safe_records(iterations_r.json(), "value") or [{"id": 1}]
    iteration_id = iterations[-1].get("id", 1)
    changes_r = await client.get(f"{base}/iterations/{iteration_id}/changes", params={"api-version": "7.0"})
    changes_r.raise_for_status()
    return _safe_records(changes_r.json(), "changeEntries")


async def _azure_pr_threads(client: httpx.AsyncClient, q: ConnectorQuery) -> list[dict[str, Any]]:
    _, _, _, base = _azure_pr_refs(q)
    r = await client.get(f"{base}/threads", params={"api-version": "7.0"})
    r.raise_for_status()
    return _safe_records(r.json(), "value")


class AzureReposConnector(ConnectorBase):
    """Read/write Azure Repos via the Azure DevOps REST API v7.0.

    Authentication uses a Personal Access Token (PAT) via HTTP Basic Auth
    with an empty username (":" + PAT encoded as Base64).

    The *organization* is the Azure DevOps organization name (e.g. "myorg"
    for ``https://dev.azure.com/myorg``).

    Supported query resources:
      "repos"    — list Git repositories; filters: {"project": "..."}
      "file"     — read a file; filters: {"project": "...", "repo": "...",
                   "path": "...", "ref": "main"}
      "pulls"    — list pull requests; filters: {"project": "...", "repo": "...",
                   "state": "active"}
      "commits"  — list commits; filters: {"project": "...", "repo": "...",
                   "branch": "main"}
      "pr_files" — list changed files of a pull request
      "pr_diff"  — list changed paths of a pull request
      "pull_reviews" — list pull request threads
      "checks"   — list commit statuses for a commit SHA

    Supported write resources:
      "file"    — create/update a file via a commit; data: {"project": ...,
                  "repo": ..., "path": ..., "content": ..., "message": ...,
                  "branch": "main"}
      "pull"    — create a pull request; data: {"project": ..., "repo": ...,
                  "title": ..., "source_branch": ..., "target_branch": "main",
                  "description": "..."}
    """

    def __init__(self, token: str, organization: str) -> None:
        self._token = token
        self._organization = organization
        self._base_url = f"https://dev.azure.com/{organization}"

    def _credential_values(self) -> Sequence[str]:
        # FAR-1651Fix1: include the basic-auth wire forms (raw ``:<token>``
        # pair, base64 blob, full ``Basic <b64>`` header value) — the reflected
        # ``Authorization: Basic <b64>`` header does NOT contain the raw token,
        # so value-based redaction of ``self._token`` alone misses it.
        # Mirrors the rest-connector precedent
        # (``RestConnector._collect_basic_secrets``). This connector
        # authenticates with an EMPTY username (``":<token>"`` raw pair).
        return (self._token, *basic_auth_wire_secrets("", self._token))

    @property
    def connector_type(self) -> ConnectorType:
        return ConnectorType.AZURE_REPOS

    def _headers(self) -> dict[str, str]:
        encoded = base64.b64encode(f":{self._token}".encode()).decode()
        return {
            "Authorization": f"Basic {encoded}",
            "Accept": "application/json",
        }

    def _client(self) -> httpx.AsyncClient:
        # PINNED TRANSPORT (FAR-520): validate + resolve the base_url's host
        # synchronously and pin the validated IP onto the transport, so the
        # connection never re-resolves the host at connect time (closes the
        # DNS-rebinding window). ``trust_env=False`` stops a proxy from
        # re-resolving the destination server-side and defeating the pin.
        return pinned_async_client_sync(
            self._base_url,
            base_url=self._base_url,
            headers=self._headers(),
            timeout=30,
            verify=egress_ssl_context(self),
        )

    async def health_check(self) -> HealthResult:
        """Verify API access by fetching the authenticated user's profile."""
        try:
            # PINNED TRANSPORT (FAR-520): the profile endpoint lives on the
            # Microsoft host app.vssps.visualstudio.com, not the repo base_url
            # (dev.azure.com/<org>). Validate + pin THAT host and drop the stale
            # validate_outbound_url(self._base_url) that guarded a host this
            # connection never used. A blocked host is REPORTED as unhealthy by
            # the ValueError handler below, never raised out of a health check.
            async with pinned_async_client_sync(
                "https://app.vssps.visualstudio.com",
                headers=self._headers(),
                timeout=30,
                verify=egress_ssl_context(self),
            ) as client:
                r = await client.get(
                    "https://app.vssps.visualstudio.com/_apis/profile/profiles/me",
                    params={"api-version": "7.0"},
                )

            if r.status_code != 200:
                return HealthResult(ok=False, detail=self._redacted_detail(f"HTTP {r.status_code}: {r.text}")[:200])

            profile = r.json()
            if not isinstance(profile, dict):
                return HealthResult(ok=True, detail="")
            display_name = profile.get("displayName", "")
            return HealthResult(ok=True, detail=display_name)
        except httpx.HTTPStatusError as exc:
            return HealthResult(
                ok=False,
                detail=self._redacted_detail(f"Azure Repos API HTTP {exc.response.status_code}: {exc.response.text}")[:200],
            )
        except httpx.TimeoutException:
            return HealthResult(ok=False, detail="Azure Repos API timeout")
        except httpx.ConnectError:
            return HealthResult(ok=False, detail="Azure Repos API connection error")
        except ValueError as exc:
            return health_check_failure(exc, self._redacted_detail)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        async with self._client() as client:
            match q.resource:
                case "repos":
                    project = q.filters.get("project", "")
                    r = await client.get(
                        f"/{project}/_apis/git/repositories",
                        params={"api-version": "7.0"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    all_records = _safe_records(body, "value")
                    page_records, next_cursor = bounded_page(all_records, q.cursor, q.limit)
                    return ConnectorResult(
                        records=page_records,
                        total=_safe_paging_total(body, "count"),
                        next_cursor=next_cursor,
                    )
                case "repo":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}",
                        params={"api-version": "7.0"},
                    )
                    r.raise_for_status()
                    return ConnectorResult(records=[r.json()])
                case "ref":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    ref = validate_code_source_ref(q.filters.get("ref", "main"))
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/refs",
                        params={"filter": f"heads/{ref}", "api-version": "7.0"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    exact_name = f"refs/heads/{ref}"
                    refs = [item for item in _safe_records(body, "value") if item.get("name") == exact_name]
                    return ConnectorResult(records=refs)
                case "branches":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/refs",
                        params={"filter": "heads/", "api-version": "7.0"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    page_records, next_cursor = bounded_page(_safe_records(body, "value"), q.cursor, q.limit)
                    return ConnectorResult(records=page_records, next_cursor=next_cursor)
                case "tree":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    ref = validate_code_source_ref(q.filters.get("ref", "main"))
                    tree_params: dict[str, Any] = {
                        "recursionLevel": "full",
                        "versionDescriptor.version": ref,
                        "api-version": "7.0",
                    }
                    if q.filters.get("path") and q.filters["path"] != ".":
                        tree_params["scopePath"] = q.filters["path"]
                    r = await client.get(f"/{project}/_apis/git/repositories/{repo}/items", params=tree_params)
                    r.raise_for_status()
                    body = r.json()
                    entries = _safe_records(body, "value")
                    page_records, next_cursor = bounded_page(entries, q.cursor, q.limit)
                    return ConnectorResult(records=page_records, total=len(entries), next_cursor=next_cursor)
                case "pull":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    number = validate_code_source_number(q.filters.get("pull_number") or q.filters.get("number"))
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/pullrequests/{number}",
                        params={"api-version": "7.0"},
                    )
                    r.raise_for_status()
                    return ConnectorResult(records=[r.json()])
                case "file":
                    project = q.filters["project"]
                    repo = q.filters["repo"]
                    path = q.filters["path"]
                    ref = q.filters.get("ref", "main")
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/items",
                        params={
                            "path": path,
                            "versionDescriptor.version": ref,
                            "api-version": "7.0",
                        },
                    )
                    r.raise_for_status()
                    return ConnectorResult(records=[{"content": r.text, "path": path, "ref": ref}])
                case "pulls":
                    project = q.filters["project"]
                    repo = q.filters["repo"]
                    state = q.filters.get("state", "active")
                    params: dict[str, Any] = {
                        "searchCriteria.status": state,
                        "api-version": "7.0",
                    }
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/pullrequests",
                        params=params,
                    )
                    r.raise_for_status()
                    body = r.json()
                    page_records, next_cursor = bounded_page(_safe_records(body, "value"), q.cursor, q.limit)
                    return ConnectorResult(
                        records=page_records,
                        total=_safe_paging_total(body, "count"),
                        next_cursor=next_cursor,
                    )
                case "commits":
                    project = q.filters["project"]
                    repo = q.filters["repo"]
                    branch = q.filters.get("branch", "main")
                    params = {
                        "searchCriteria.itemVersion.version": branch,
                        "api-version": "7.0",
                    }
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/commits",
                        params=params,
                    )
                    r.raise_for_status()
                    body = r.json()
                    return ConnectorResult(
                        records=_safe_records(body, "value"),
                        total=_safe_paging_total(body, "count"),
                    )
                case "pr_files":
                    entries = await _azure_pr_change_entries(client, q)
                    records = [{"path": _entry_path(entry), "status": entry.get("changeType")} for entry in entries]
                    return ConnectorResult(records=records[: q.limit], total=len(records))
                case "pr_diff":
                    entries = await _azure_pr_change_entries(client, q)
                    lines = [f"diff --git a/{_entry_path(entry)} b/{_entry_path(entry)}" for entry in entries]
                    return ConnectorResult(records=[{"diff": "\n".join(lines)}], total=1)
                case "pull_reviews":
                    threads = await _azure_pr_threads(client, q)
                    return ConnectorResult(records=threads, total=len(threads))
                case "checks":
                    project = quote(validate_code_source_segment(q.filters["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(q.filters["repo"], "repo"), safe="")
                    ref = validate_code_source_ref(q.filters.get("sha") or q.filters.get("ref") or "")
                    r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/commits/{quote(ref, safe='')}/statuses",
                        params={"api-version": "7.0"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    records = _safe_records(body, "value")
                    return ConnectorResult(records=records[: q.limit], total=len(records))
                case _:
                    raise ValueError(f"Unsupported Azure Repos resource: {q.resource!r}")

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        async with self._client() as client:
            match payload.resource:
                case "branch":
                    project = quote(validate_code_source_segment(payload.data["project"], "project"), safe="")
                    repo = quote(validate_code_source_segment(payload.data["repo"], "repo"), safe="")
                    source_ref = validate_code_source_ref(payload.data.get("from_ref", payload.data.get("ref", "main")))
                    branch_name = validate_code_source_ref(payload.data["branch"])
                    refs_r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/refs",
                        params={"filter": f"heads/{source_ref}", "api-version": "7.0"},
                    )
                    refs_r.raise_for_status()
                    exact_name = f"refs/heads/{source_ref}"
                    refs = [item for item in _safe_records(refs_r.json(), "value") if item.get("name") == exact_name]
                    if not refs:
                        raise ValueError("Azure Repos source ref not found")
                    source_sha = refs[0].get("objectId", "")
                    target_ref = "refs/heads/" + branch_name
                    ref_body = [{"name": target_ref, "oldObjectId": "0" * 40, "newObjectId": source_sha}]
                    r = await client.post(
                        f"/{project}/_apis/git/repositories/{repo}/refs",
                        params={"api-version": "7.0"},
                        json=ref_body,
                    )
                    r.raise_for_status()
                    branch_result = r.json()
                    if isinstance(branch_result, dict):
                        return {str(key): value for key, value in branch_result.items()}
                    return {"value": branch_result}
                case "file":
                    project = payload.data["project"]
                    repo = payload.data["repo"]
                    path = payload.data["path"]
                    content = payload.data["content"]
                    message = payload.data.get("message", "Update via Farna Control")
                    branch = payload.data.get("branch", "main")

                    # Get the current commit ID for the branch
                    refs_r = await client.get(
                        f"/{project}/_apis/git/repositories/{repo}/refs",
                        params={"filter": f"heads/{branch}", "api-version": "7.0"},
                    )
                    refs_r.raise_for_status()
                    refs_body = refs_r.json()
                    refs = _safe_records(refs_body, "value")
                    if not refs:
                        raise ValueError(f"Branch {branch!r} not found in repo {repo!r}")
                    old_object_id = refs[0].get("objectId", "0000000000000000000000000000000000000000")

                    body: dict[str, Any] = {
                        "refUpdates": [
                            {
                                "name": f"refs/heads/{branch}",
                                "oldObjectId": old_object_id,
                            },
                        ],
                        "commits": [
                            {
                                "comment": message,
                                "changes": [
                                    {
                                        "changeType": "edit",
                                        "item": {"path": path},
                                        "newContent": {
                                            "content": content,
                                            "contentType": "rawtext",
                                        },
                                    },
                                ],
                            },
                        ],
                    }
                    r = await client.post(
                        f"/{project}/_apis/git/repositories/{repo}/pushes",
                        params={"api-version": "7.0"},
                        json=body,
                    )
                    r.raise_for_status()
                    result: dict[str, Any] = r.json()
                    return result
                case "pull":
                    project = payload.data["project"]
                    repo = payload.data["repo"]
                    body = {
                        "sourceRefName": f"refs/heads/{payload.data['source_branch']}",
                        "targetRefName": f"refs/heads/{payload.data.get('target_branch', 'main')}",
                        "title": payload.data["title"],
                    }
                    if "description" in payload.data:
                        body["description"] = payload.data["description"]
                    r = await client.post(
                        f"/{project}/_apis/git/repositories/{repo}/pullrequests",
                        params={"api-version": "7.0"},
                        json=body,
                    )
                    r.raise_for_status()
                    pr: dict[str, Any] = r.json()
                    return pr
                case _:
                    raise ValueError(f"Unsupported Azure Repos write resource: {payload.resource!r}")
