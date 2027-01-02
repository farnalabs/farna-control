from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import jwt

from farna.connectors.credential_issuance import (
    GITHUB_APP_ID_CONFIG_KEY,
    GITHUB_APP_PRIVATE_KEY_CREDENTIAL,
    GITHUB_INSTALLATION_ID_CONFIG_KEY,
    ConnectorCredentialScopeError,
)

GITHUB_APP_JWT_IAT_SKEW_SECONDS = 60
GITHUB_APP_JWT_TTL_SECONDS = 540
GITHUB_APP_TOKEN_TTL_SECONDS = 3600

GITHUB_ALLOWED_REPOSITORIES_KEY = "allowed_repositories"
GITHUB_ALLOWED_PERMISSIONS_KEY = "allowed_github_permissions"

_PERMISSION_LEVELS = frozenset({"read", "write"})
_PERMISSION_LEVEL_RANK = {"read": 1, "write": 2}
_REPOSITORY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PERMISSION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_GITHUB_QUERY_PERMISSIONS: dict[str, dict[str, str]] = {
    "repo": {"metadata": "read"},
    "ref": {"contents": "read"},
    "branches": {"contents": "read"},
    "file": {"contents": "read"},
    "tree": {"contents": "read"},
    "commit_files": {"contents": "read"},
    "compare_files": {"contents": "read"},
    "pulls": {"pull_requests": "read"},
    "pull": {"pull_requests": "read"},
    "pr_commits": {"pull_requests": "read"},
    "pr_files": {"pull_requests": "read"},
    "pr_diff": {"pull_requests": "read"},
    "pull_reviews": {"pull_requests": "read"},
    "checks": {"checks": "read"},
    "issues": {"issues": "read"},
    "issue": {"issues": "read"},
    "labels": {"issues": "read"},
    "milestones": {"issues": "read"},
    "issue_comments": {"issues": "read"},
    "issue_events": {"issues": "read"},
    "assignees": {"issues": "read"},
    "timeline": {"issues": "read"},
    "search_issues": {"issues": "read"},
    "rate_limit": {"metadata": "read"},
    "branch_protection": {"administration": "read"},
}

_GITHUB_WRITE_PERMISSIONS: dict[str, dict[str, str]] = {
    "commit": {"contents": "write"},
    "files": {"contents": "write"},
    "file": {"contents": "write"},
    "branch": {"contents": "write"},
    "issue": {"issues": "write"},
    "issue_update": {"issues": "write"},
    "issue_comment": {"issues": "write"},
    "issue_label": {"issues": "write"},
    "issue_reaction": {"issues": "write"},
    "issue_assign": {"issues": "write"},
    "label": {"issues": "write"},
    "milestone": {"issues": "write"},
    "pr": {"pull_requests": "write"},
    "pr_review": {"pull_requests": "write"},
    "pr_comment": {"pull_requests": "write"},
    "pr_update": {"pull_requests": "write"},
    "pr_merge": {"contents": "write", "pull_requests": "write"},
    "pr_review_request": {"pull_requests": "write"},
    "pr_label": {"pull_requests": "write"},
    "commit_status": {"statuses": "write"},
}


@dataclass(frozen=True)
class GitHubAppCredentials:
    app_id: str
    installation_id: str
    private_key: str = field(repr=False)

    def __post_init__(self) -> None:
        app_id = str(self.app_id).strip()
        installation_id = str(self.installation_id).strip()
        private_key = str(self.private_key)
        if not app_id:
            raise ValueError("GitHub App credentials require a non-empty app_id")
        if not installation_id:
            raise ValueError("GitHub App credentials require a non-empty installation_id")
        if not installation_id.isdigit():
            raise ValueError("GitHub App credentials require a numeric installation_id")
        if not private_key.strip():
            raise ValueError("GitHub App credentials require a non-empty private_key")
        object.__setattr__(self, "app_id", app_id)
        object.__setattr__(self, "installation_id", installation_id)
        object.__setattr__(self, "private_key", private_key)

    def app_jwt(self, *, now: datetime | None = None) -> str:
        issued_at = int((now or datetime.now(UTC)).timestamp())
        payload = {
            "iat": issued_at - GITHUB_APP_JWT_IAT_SKEW_SECONDS,
            "exp": issued_at + GITHUB_APP_JWT_TTL_SECONDS,
            "iss": self.app_id,
        }
        return jwt.encode(payload, self.private_key, algorithm="RS256")


def github_app_credentials_from_config(
    config: Mapping[str, Any] | None,
    credentials: Mapping[str, Any] | None,
) -> GitHubAppCredentials | None:
    cfg = config if isinstance(config, Mapping) else {}
    creds = credentials if isinstance(credentials, Mapping) else {}
    app_id = cfg.get(GITHUB_APP_ID_CONFIG_KEY)
    installation_id = cfg.get(GITHUB_INSTALLATION_ID_CONFIG_KEY)
    private_key = creds.get(GITHUB_APP_PRIVATE_KEY_CREDENTIAL)
    app_id_present = app_id is not None and bool(str(app_id).strip())
    installation_id_present = installation_id is not None and bool(str(installation_id).strip())
    if not app_id_present and not installation_id_present and private_key is None:
        return None
    if private_key is not None and not isinstance(private_key, str):
        raise ValueError("GitHub App credential 'app_private_key' must be a PEM string")
    if not app_id_present or not installation_id_present:
        raise ValueError("GitHub App configuration is incomplete: requires github_app_id and github_installation_id in config_json")
    if not isinstance(private_key, str) or not private_key.strip():
        raise ValueError("GitHub App configuration is incomplete: requires credential app_private_key")
    return GitHubAppCredentials(
        app_id=str(app_id),
        installation_id=str(installation_id),
        private_key=private_key,
    )


@dataclass(frozen=True)
class GitHubInstallationScope:
    repositories: tuple[str, ...]
    permissions: Mapping[str, str]

    def request_body(self) -> dict[str, Any]:
        return {
            "repositories": list(self.repositories),
            "permissions": dict(self.permissions),
        }

    def to_dict(self) -> dict[str, Any]:
        return self.request_body()


def _scope_failure(code: str, detail: str) -> ConnectorCredentialScopeError:
    return ConnectorCredentialScopeError(code, detail)


def _normalize_scope(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _scope_failure(
            "github_scope_invalid",
            "capability_scope must be a mapping to derive a GitHub installation token scope",
        )
    return dict(raw)


def _repository_name_from_value(raw: Any, *, source: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _scope_failure(
            "github_scope_unresolvable",
            f"node scope names no repository for {source}",
        )
    value = raw.strip()
    segments = value.split("/")
    if len(segments) not in (1, 2) or any(segment in (".", "..") for segment in segments) or any(_REPOSITORY_SEGMENT_RE.fullmatch(segment) is None for segment in segments):
        raise _scope_failure(
            "github_scope_unresolvable",
            f"repository {value!r} cannot be expressed as a GitHub installation token scope",
        )
    return segments[-1]


def _effective_repositories(
    capability_scope: Mapping[str, Any],
    filters: Mapping[str, Any],
    data: Mapping[str, Any],
) -> tuple[str, ...]:
    effective_raw = filters.get("repo")
    if effective_raw is None:
        effective_raw = data.get("repo")
    effective_name = _repository_name_from_value(effective_raw, source="the node's repo filter or input") if effective_raw is not None else None
    if GITHUB_ALLOWED_REPOSITORIES_KEY not in capability_scope:
        if effective_name is None:
            raise _scope_failure(
                "github_scope_unresolvable",
                "capability_scope names no repositories and the node has no repo input",
            )
        return (effective_name,)
    hinted = capability_scope.get(GITHUB_ALLOWED_REPOSITORIES_KEY)
    if not isinstance(hinted, Sequence) or isinstance(hinted, (str, bytes, bytearray)) or not hinted:
        raise _scope_failure(
            "github_scope_invalid",
            "capability_scope.allowed_repositories must be a non-empty list of repository names",
        )
    names: list[str] = []
    for entry in hinted:
        name = _repository_name_from_value(entry, source="capability_scope.allowed_repositories")
        if name not in names:
            names.append(name)
    if effective_name is not None and effective_name not in names:
        raise _scope_failure(
            "github_scope_outside_allowed",
            f"repo {effective_name!r} is outside capability_scope.allowed_repositories",
        )
    return tuple(names)


def _normalize_permissions_hint(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping) or not raw:
        raise _scope_failure(
            "github_scope_invalid",
            "capability_scope.allowed_github_permissions must be a non-empty mapping",
        )
    permissions: dict[str, str] = {}
    for name, level in raw.items():
        if not isinstance(name, str) or _PERMISSION_NAME_RE.fullmatch(name) is None:
            raise _scope_failure(
                "github_scope_invalid",
                f"invalid GitHub permission name {name!r}",
            )
        if not isinstance(level, str) or level not in _PERMISSION_LEVELS:
            raise _scope_failure(
                "github_scope_invalid",
                f"invalid permission level {level!r} for {name!r}",
            )
        permissions[name] = level
    return dict(sorted(permissions.items()))


def _merge_permission(target: dict[str, str], name: str, level: str) -> None:
    current = target.get(name)
    if current is None or _PERMISSION_LEVEL_RANK[level] > _PERMISSION_LEVEL_RANK[current]:
        target[name] = level


def _derive_permissions(operation: str, resources: Sequence[str]) -> dict[str, str]:
    if operation == "query":
        table = _GITHUB_QUERY_PERMISSIONS
    elif operation == "write":
        table = _GITHUB_WRITE_PERMISSIONS
    else:
        raise _scope_failure(
            "github_scope_unresolvable",
            f"operation {operation!r} cannot be expressed as a GitHub installation token scope",
        )
    named = [resource for resource in resources if resource]
    if not named:
        raise _scope_failure(
            "github_scope_unresolvable",
            "node names no connector resource to derive GitHub token permissions from",
        )
    permissions: dict[str, str] = {}
    for resource in named:
        mapped = table.get(resource)
        if mapped is None:
            raise _scope_failure(
                "github_scope_unresolvable",
                f"resource {resource!r} has no GitHub installation token permission mapping",
            )
        for name, level in mapped.items():
            _merge_permission(permissions, name, level)
    return dict(sorted(permissions.items()))


def derive_github_installation_scope(
    *,
    capability_scope: Mapping[str, Any] | None,
    operation: str,
    resources: Sequence[str],
    filters: Mapping[str, Any] | None = None,
    data: Mapping[str, Any] | None = None,
) -> GitHubInstallationScope:
    scope = _normalize_scope(capability_scope)
    filters_map = filters if isinstance(filters, Mapping) else {}
    data_map = data if isinstance(data, Mapping) else {}
    repositories = _effective_repositories(scope, filters_map, data_map)
    permissions = _normalize_permissions_hint(scope.get(GITHUB_ALLOWED_PERMISSIONS_KEY)) if GITHUB_ALLOWED_PERMISSIONS_KEY in scope else _derive_permissions(operation, resources)
    return GitHubInstallationScope(repositories=repositories, permissions=permissions)


def parse_installation_token_response(body: Any) -> tuple[str, datetime]:
    if not isinstance(body, Mapping):
        raise _scope_failure("github_token_malformed", "installation token response must be a JSON object")
    token = body.get("token")
    expires_at_raw = body.get("expires_at")
    if not isinstance(token, str) or not token:
        raise _scope_failure("github_token_malformed", "installation token response carried no token")
    if not isinstance(expires_at_raw, str) or not expires_at_raw:
        raise _scope_failure("github_token_malformed", "installation token response carried no expires_at")
    try:
        expires_at = datetime.fromisoformat(expires_at_raw)
    except ValueError as exc:
        raise _scope_failure(
            "github_token_malformed",
            "installation token response carried an unparseable expires_at",
        ) from exc
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return token, expires_at
