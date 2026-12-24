#!/usr/bin/env python3
"""Python-SCIM conformance gate (FAR-3553).

Runs two pinned python-scim checks against a SCIM 2.0 endpoint:

1. ``scim2-tester==0.6.6`` discovery checks (must all pass), then the
   CRUD/PATCH tags with request pacing and Retry-After handling. Known,
   already-ticketed gaps are expected per-ticket failures (see
   ``gate_core.KNOWN_FAILURE_MARKERS``); every other ERROR/DEVIATION fails the
   gate.
2. A ``scim2-client==0.14.1`` synthetic IdP full cycle (discovery, create,
   filters, PATCH profile/active, reactivation, group member add/remove,
   delete, SCIM error envelopes and media types) that must pass cleanly.

Modes
-----
``--compose`` (CI and supported local run)
    Boots the existing shipped-front-door SCIM e2e compose stack from
    ``backend/tests/e2e/scim_frontdoor/`` (Postgres, Redis, a backend image, the
    migration/seed service and the shipped nginx front door), generates an
    ephemeral strong SCIM token, runs both checks through the published front
    door and always tears the stack down (containers, volumes, network and the
    unique backend image).

``--base-url URL`` (live install)
    Runs the same checks against an already-running install. The bearer token
    comes from ``--token`` or the environment variable named by ``--token-env``
    (default ``FARNA_CONTROL_SCIM_TOKEN``). Never commit a token.

The runner never prints or writes the bearer token. Exit codes: 0 pass,
1 conformance failure, 2 usage error, 3 environment/stack failure.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from scim2_client.engines.httpx2 import SyncSCIMClient
from scim2_models import (
    Email,
    EnterpriseUser,
    Group,
    GroupMember,
    PatchOp,
    PatchOperation,
    SearchRequest,
    User,
)
from scim2_tester import get_all_available_tags, iter_check_server

try:
    from .gate_core import (
        KNOWN_FAILURE_MARKERS,
        KNOWN_TICKETS,
        SCIM_MEDIA_TYPE,
        CheckOutcome,
        ClassifiedSuite,
        Pacing,
        ResponseRecord,
        capability_support,
        classify_outcomes,
        format_suite_report,
        is_reference_display_only_mismatch,
        media_type_problems,
        send_with_retry,
        supported_capabilities_declared_unsupported,
        unsupported_capability_tags,
        validate_list_response,
        validate_scim_error_response,
    )
except ImportError:
    from gate_core import (
        KNOWN_FAILURE_MARKERS,
        KNOWN_TICKETS,
        SCIM_MEDIA_TYPE,
        CheckOutcome,
        ClassifiedSuite,
        Pacing,
        ResponseRecord,
        capability_support,
        classify_outcomes,
        format_suite_report,
        is_reference_display_only_mismatch,
        media_type_problems,
        send_with_retry,
        supported_capabilities_declared_unsupported,
        unsupported_capability_tags,
        validate_list_response,
        validate_scim_error_response,
    )

DEFAULT_SEED = 20261222
DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_MAX_ATTEMPTS = 8
DEFAULT_WINDOW_SECONDS = 60.0
COMPOSE_MIN_INTERVAL = 0.05
COMPOSE_MAX_IN_WINDOW = 800
COMPOSE_RATE_LIMIT_REQUESTS = "5000"
LIVE_MIN_INTERVAL = 1.0
LIVE_MAX_IN_WINDOW = 55
REQUIRED_DISCOVERY_CHECKS = (
    "service_provider_config_endpoint",
    "service_provider_config_endpoint_methods",
    "query_all_resource_types",
    "query_all_schemas",
)
REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
SCIM_USERS_PATH = "/Users"
SCIM_GROUPS_PATH = "/Groups"


def _emit(message: str) -> None:
    print(message, flush=True)


class PoliteSCIMClient(SyncSCIMClient):
    """SyncSCIMClient with pacing, 429 Retry-After handling and response records."""

    def __init__(self, client: httpx2.Client, *, pacer: Pacing, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> None:
        super().__init__(client)
        self.pacer = pacer
        self.max_attempts = max_attempts
        self.total_requests = 0
        self.rate_limit_retries = 0
        self.responses: list[ResponseRecord] = []

    def request(self, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        parent_request = super().request

        def send(method_: str, url_: str, **kwargs_: Any) -> httpx2.Response:
            return parent_request(method_, url_, **kwargs_)

        def on_response(response: httpx2.Response, _attempt: int) -> None:
            self.total_requests += 1
            if response.status_code == 429:
                self.rate_limit_retries += 1
            self.responses.append(
                ResponseRecord(
                    method=method,
                    url=str(url),
                    status=int(response.status_code),
                    content_type=response.headers.get("content-type"),
                )
            )

        return send_with_retry(
            send,
            self.pacer,
            method,
            url,
            max_attempts=self.max_attempts,
            on_response=on_response,
            **kwargs,
        )


@dataclass
class SyntheticResult:
    """Evidence and verdict for the scim2-client synthetic IdP cycle."""

    prefix: str
    steps: list[dict[str, str]] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)
    cleanup: list[str] = field(default_factory=list)
    cleanup_errors: list[str] = field(default_factory=list)
    requests: int = 0
    rate_limit_retries: int = 0
    media_problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures and not self.cleanup_errors and not self.media_problems

    @property
    def passed_steps(self) -> int:
        return sum(1 for step in self.steps if step.get("status") == "PASS")


@dataclass
class GateOutcome:
    """Everything the gate observed for one target."""

    discovery: ClassifiedSuite
    crudpatch: ClassifiedSuite
    synthetic: SyntheticResult
    capabilities: dict[str, bool]
    capability_problems: list[str]
    excluded_tags: list[str]
    tester_requests: int
    tester_rate_limit_retries: int
    cleanup_ok: bool = True
    cleanup_detail: str = "not required"

    @property
    def ok(self) -> bool:
        return self.discovery.ok and self.crudpatch.ok and self.synthetic.ok and not self.capability_problems and self.cleanup_ok


def _outcome_from_result(result: Any) -> CheckOutcome:
    status = result.status.name if hasattr(result.status, "name") else str(result.status)
    reason = result.reason or ""
    if status in {"ERROR", "CRITICAL"} and is_reference_display_only_mismatch(result.title, getattr(result, "data", None)):
        status = "SUCCESS"
        reason = f"Accepted server-filled read-only reference displayName for '{result.attribute}' (RFC 7643 section 2.4)"
    return CheckOutcome(
        title=result.title or "",
        status=status,
        resource_type=result.resource_type,
        attribute=result.attribute,
        reason=reason,
    )


def _run_tester(
    client: PoliteSCIMClient,
    *,
    include_tags: set[str],
    exclude_tags: set[str],
    seed: int,
    label: str,
) -> list[CheckOutcome]:
    outcomes: list[CheckOutcome] = []
    for result in iter_check_server(
        client,
        include_tags=include_tags,
        exclude_tags=exclude_tags or None,
        seed=seed,
    ):
        outcomes.append(_outcome_from_result(result))
        if len(outcomes) % 10 == 0:
            _emit(f"PROGRESS tester={label} results={len(outcomes)} requests={client.total_requests} rate_limit_429_retries={client.rate_limit_retries}")
    return outcomes


def _capability_checks(config: Any) -> tuple[list[str], dict[str, bool], set[str]]:
    support = capability_support(config)
    flags = dict(support)
    for name in ("patch", "filter"):
        capability = getattr(config, name, None)
        flags[name] = bool(getattr(capability, "supported", False)) if capability is not None else False
    problems: list[str] = []
    declared = supported_capabilities_declared_unsupported(support)
    if declared:
        problems.append(f"ServiceProviderConfig declares unsupported capabilities as supported: {', '.join(declared)}")
    problems.extend(f"ServiceProviderConfig {name}.supported must be true" for name in ("patch", "filter") if not flags.get(name, False))
    excluded = unsupported_capability_tags(support, get_all_available_tags())
    return problems, flags, excluded


def _missing_discovery_checks(outcomes: Iterable[CheckOutcome]) -> list[str]:
    successful = {outcome.title for outcome in outcomes if outcome.passed}
    return [f"discovery check {title} did not pass" for title in REQUIRED_DISCOVERY_CHECKS if title not in successful]


def _short(value: Any, limit: int = 300) -> str:
    text = str(value)
    return text[:limit]


def _patch(scim: PoliteSCIMClient, model: Any, resource_id: str, operations: list[dict[str, Any]]) -> Any:
    operation_models = [PatchOperation(**operation) for operation in operations]
    patch_op = PatchOp[model](operations=operation_models)
    return scim.modify(model, resource_id, patch_op)


def _find_one(scim: PoliteSCIMClient, model: Any, filter_text: str) -> Any:
    response = scim.query(model, query_parameters=SearchRequest(filter=filter_text))
    resources = response.resources or []
    if len(resources) != 1:
        raise AssertionError(f"expected one result for {filter_text!r}, got {len(resources)}")
    return resources[0]


def _assert_scim_error(
    response: httpx2.Response,
    expected_status: int,
    *,
    expected_scim_type: str | None = None,
    require_www_authenticate: bool = False,
) -> dict[str, Any]:
    problems: list[str] = []
    if response.status_code != expected_status:
        problems.append(f"HTTP status is {response.status_code}, expected {expected_status}")
    body: Any
    try:
        body = response.json()
    except ValueError as exc:
        problems.append(f"response body is not JSON: {exc}")
        body = None
    problems.extend(
        validate_scim_error_response(
            response.status_code,
            response.headers.get("content-type"),
            body,
            expected_scim_type=expected_scim_type,
            www_authenticate=response.headers.get("www-authenticate"),
            require_www_authenticate=require_www_authenticate,
        )
    )
    if problems:
        raise AssertionError("; ".join(problems))
    return body if isinstance(body, dict) else {}


def _assert_list_response(response: httpx2.Response) -> dict[str, Any]:
    if response.status_code != 200:
        raise AssertionError(f"HTTP status is {response.status_code}, expected 200: {response.text[:200]}")
    try:
        body = response.json()
    except ValueError as exc:
        raise AssertionError(f"list response body is not JSON: {exc}") from exc
    problems = validate_list_response(response.headers.get("content-type"), body)
    if problems:
        raise AssertionError("; ".join(problems))
    return body if isinstance(body, dict) else {}


def _delete_resource(scim: PoliteSCIMClient, model: Any, resource_id: str) -> str:
    scim.delete(model, resource_id)
    return "deleted"


def run_synthetic_cycle(  # NOSONAR python:S3776: this ordered conformance scenario is intentionally kept as one auditable cycle
    *,
    base_url: str,
    token: str,
    pacer: Pacing,
    max_attempts: int,
    request_timeout: float,
) -> SyntheticResult:
    """Run the hard-pass scim2-client synthetic IdP full cycle."""
    scim_base = base_url.rstrip("/") + "/scim/v2"
    prefix = f"scim-conformance-gate-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    result = SyntheticResult(prefix=prefix)
    user_enterprise = User[EnterpriseUser]

    http = httpx2.Client(
        base_url=scim_base,
        headers={"Authorization": f"Bearer {token}", "Accept": SCIM_MEDIA_TYPE},
        timeout=request_timeout,
    )
    anon_http = httpx2.Client(base_url=scim_base, timeout=request_timeout)
    scim = PoliteSCIMClient(http, pacer=pacer, max_attempts=max_attempts)

    created_ids: dict[str, str | None] = {"user1": None, "user2": None, "group": None}

    def raw(client: httpx2.Client, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        return send_with_retry(client.request, pacer, method, path, max_attempts=max_attempts, **kwargs)

    def step(name: str, fn: Callable[[], Any]) -> Any:
        try:
            value = fn()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            result.steps.append({"name": name, "status": "FAIL", "detail": error[:500]})
            result.failures.append({"name": name, "error": error[:1000]})
            _emit(f"FAIL {name}: {error[:500]}")
            raise
        result.steps.append({"name": name, "status": "PASS", "detail": _short(value)})
        _emit(f"PASS {name}: {_short(value, 200)}")
        return value

    user1: Any = None
    user2: Any = None
    group: Any = None
    try:

        def discover() -> dict[str, Any]:
            scim.discover()
            models = [str(model.__schema__) for model in scim.provider.models]
            if "urn:ietf:params:scim:schemas:core:2.0:User" not in models:
                raise AssertionError(f"User schema missing from discovery: {models}")
            if "urn:ietf:params:scim:schemas:core:2.0:Group" not in models:
                raise AssertionError(f"Group schema missing from discovery: {models}")
            config = scim.provider.config
            patch = bool(config.patch and config.patch.supported)
            filter_supported = bool(config.filter and config.filter.supported)
            if not patch:
                raise AssertionError("ServiceProviderConfig does not declare patch supported")
            if not filter_supported:
                raise AssertionError("ServiceProviderConfig does not declare filter supported")
            for capability in ("bulk", "sort", "etag", "change_password"):
                cap = getattr(config, capability, None)
                if cap is not None and getattr(cap, "supported", False):
                    raise AssertionError(f"ServiceProviderConfig unexpectedly declares {capability} supported")
            return {
                "patch": patch,
                "filter": filter_supported,
                "bulk": False,
                "sort": False,
                "etag": False,
                "change_password": False,
            }

        step("client_discover", discover)

        user1 = step(
            "create_user_1",
            lambda: scim.create(
                user_enterprise(
                    user_name=f"{prefix}-one@example.com",
                    external_id=f"{prefix}-external-one",
                    display_name=f"{prefix} One",
                    name={"givenName": "One", "middleName": "Middle", "familyName": "Conformance"},
                    emails=[
                        Email(value=f"{prefix}-one@example.com", type="work", primary=True),
                        Email(value=f"{prefix}-one+alt@example.com", type="home", primary=False),
                    ],
                    EnterpriseUser=EnterpriseUser(
                        department="Quality",
                        division="Conformance",
                        organization="Farna Labs",
                        employee_number=f"{prefix}-E1",
                    ),
                )
            ),
        )
        created_ids["user1"] = user1.id
        user2 = step(
            "create_user_2",
            lambda: scim.create(
                user_enterprise(
                    user_name=f"{prefix}-two@example.com",
                    external_id=f"{prefix}-external-two",
                    display_name=f"{prefix} Two",
                    name={"givenName": "Two", "familyName": "Conformance"},
                    emails=[Email(value=f"{prefix}-two@example.com", type="work", primary=True)],
                    EnterpriseUser=EnterpriseUser(department="Quality"),
                )
            ),
        )
        created_ids["user2"] = user2.id

        def assert_user1_fields() -> dict[str, Any]:
            if user1.user_name != f"{prefix}-one@example.com":
                raise AssertionError(f"userName round trip failed: {user1.user_name!r}")
            if user1.external_id != f"{prefix}-external-one":
                raise AssertionError(f"externalId round trip failed: {user1.external_id!r}")
            if user1.display_name != f"{prefix} One":
                raise AssertionError(f"displayName round trip failed: {user1.display_name!r}")
            if user1.name is None or user1.name.given_name != "One" or user1.name.middle_name != "Middle":
                raise AssertionError(f"name round trip failed: {user1.name!r}")
            if user1.name.family_name != "Conformance":
                raise AssertionError(f"familyName round trip failed: {user1.name!r}")
            emails = user1.emails or []
            if len(emails) != 2:
                raise AssertionError(f"emails count round trip failed: {len(emails)}")
            if not any(email.value == f"{prefix}-one@example.com" and email.primary for email in emails):
                raise AssertionError("primary email round trip failed")
            enterprise = user1.EnterpriseUser
            if enterprise is None:
                raise AssertionError("enterprise extension missing from create response")
            if enterprise.department != "Quality" or enterprise.division != "Conformance":
                raise AssertionError(f"enterprise extension round trip failed: {enterprise!r}")
            if enterprise.organization != "Farna Labs" or enterprise.employee_number != f"{prefix}-E1":
                raise AssertionError(f"enterprise extension round trip failed: {enterprise!r}")
            return {"emails": len(emails), "department": enterprise.department}

        step("user_1_fields_round_trip", assert_user1_fields)

        def assert_filter(filter_text: str, expected_id: str) -> dict[str, str]:
            found = _find_one(scim, user_enterprise, filter_text)
            if found.id != expected_id:
                raise AssertionError(f"{filter_text!r} returned {found.id!r}, expected {expected_id!r}")
            return {"id": str(found.id)}

        step("filter_userName_eq", lambda: assert_filter(f'userName eq "{prefix}-one@example.com"', user1.id))
        step("filter_externalId_eq", lambda: assert_filter(f'externalId eq "{prefix}-external-one"', user1.id))
        step("filter_id_eq", lambda: assert_filter(f'id eq "{user1.id}"', user1.id))

        patched_display = step(
            "patch_display_name",
            lambda: _patch(
                scim,
                user_enterprise,
                user1.id,
                [{"op": "replace", "path": "displayName", "value": f"{prefix} One Updated"}],
            ),
        )

        def assert_display_name() -> dict[str, str]:
            if patched_display.display_name != f"{prefix} One Updated":
                raise AssertionError(f"PATCH response displayName is {patched_display.display_name!r}")
            fetched = scim.query(user_enterprise, user1.id)
            if fetched.display_name != f"{prefix} One Updated":
                raise AssertionError(f"GET after PATCH displayName is {fetched.display_name!r}")
            return {"displayName": str(fetched.display_name)}

        step("display_name_persisted", assert_display_name)

        def deactivate() -> dict[str, Any]:
            updated = _patch(scim, user_enterprise, user1.id, [{"op": "replace", "path": "active", "value": False}])
            if updated.active is not False:
                raise AssertionError(f"PATCH active=false returned active={updated.active!r}")
            return {"active": updated.active}

        step("patch_active_false", deactivate)

        def reactivate() -> dict[str, Any]:
            updated = _patch(scim, user_enterprise, user1.id, [{"op": "replace", "path": "active", "value": True}])
            if updated.active is not True:
                raise AssertionError(f"PATCH active=true returned active={updated.active!r}")
            return {"active": updated.active}

        step("patch_active_true_reactivates", reactivate)

        def revived_get_active() -> dict[str, Any]:
            fetched = scim.query(user_enterprise, user1.id)
            if fetched.active is not True:
                raise AssertionError(f"GET after reactivation returned active={fetched.active!r}")
            return {"active": fetched.active}

        step("revived_get_active", revived_get_active)

        group = step(
            "create_group_with_user_1",
            lambda: scim.create(
                Group(
                    display_name=f"{prefix} Group",
                    external_id=f"{prefix}-group-external",
                    members=[GroupMember(value=user1.id, type="User")],
                )
            ),
        )
        created_ids["group"] = group.id

        def assert_members(expected_ids: list[str]) -> dict[str, list[str]]:
            fetched = scim.query(Group, group.id)
            member_ids = [member.value for member in (fetched.members or [])]
            if sorted(member_ids) != sorted(expected_ids):
                raise AssertionError(f"group members are {member_ids!r}, expected {expected_ids!r}")
            return {"members": member_ids}

        step("group_member_initial", lambda: assert_members([user1.id]))

        step(
            "group_patch_add_user_2",
            lambda: _patch(
                scim,
                Group,
                group.id,
                [{"op": "add", "path": "members", "value": [{"value": user2.id, "type": "User"}]}],
            ),
        )
        step("group_member_added", lambda: assert_members([user1.id, user2.id]))

        step(
            "group_patch_remove_user_2",
            lambda: _patch(
                scim,
                Group,
                group.id,
                [{"op": "remove", "path": f'members[value eq "{user2.id}"]'}],
            ),
        )
        step("group_member_removed", lambda: assert_members([user1.id]))

        def assert_group_filter() -> dict[str, str]:
            found = _find_one(scim, Group, f'externalId eq "{prefix}-group-external"')
            if found.id != group.id:
                raise AssertionError(f"group externalId filter returned {found.id!r}")
            return {"id": str(found.id)}

        step("group_filter_externalId_eq", assert_group_filter)

        group_id = group.id
        user1_id = user1.id
        user2_id = user2.id

        step("delete_group", lambda: _delete_resource(scim, Group, group_id))
        created_ids["group"] = None

        def assert_deleted(resource_path: str, resource_id: str) -> dict[str, Any]:
            response = raw(http, "GET", f"{resource_path}/{resource_id}")
            body = _assert_scim_error(response, 404, expected_scim_type="noTarget")
            return {"status": body.get("status"), "scimType": body.get("scimType")}

        step("deleted_group_is_404", lambda: assert_deleted(SCIM_GROUPS_PATH, group_id))
        step("delete_user_1", lambda: _delete_resource(scim, user_enterprise, user1_id))
        created_ids["user1"] = None
        step("deleted_user_1_is_404", lambda: assert_deleted(SCIM_USERS_PATH, user1_id))
        step("delete_user_2", lambda: _delete_resource(scim, user_enterprise, user2_id))
        created_ids["user2"] = None
        step("deleted_user_2_is_404", lambda: assert_deleted(SCIM_USERS_PATH, user2_id))

        def deleted_excluded_from_list(ids: dict[str, str]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for label, resource_id in ids.items():
                response = scim.query(
                    user_enterprise if label.startswith("user") else Group,
                    query_parameters=SearchRequest(filter=f'id eq "{resource_id}"'),
                )
                counts[label] = int(response.total_results)
                if counts[label] != 0:
                    raise AssertionError(f"deleted {label} still listed: totalResults={counts[label]}")
            return counts

        step(
            "deleted_resources_excluded_from_list",
            lambda: deleted_excluded_from_list({"user1": user1_id, "user2": user2_id, "group": group_id}),
        )

        def unknown_user_error() -> dict[str, Any]:
            missing_id = str(uuid.uuid4())
            response = raw(http, "GET", f"/Users/{missing_id}")
            body = _assert_scim_error(response, 404, expected_scim_type="noTarget")
            return {"status": body.get("status"), "scimType": body.get("scimType")}

        step("scim_error_unknown_user_404", unknown_user_error)

        def missing_required_error() -> dict[str, Any]:
            payload = {
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                "displayName": f"{prefix} No UserName",
            }
            response = raw(
                http,
                "POST",
                SCIM_USERS_PATH,
                content=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": SCIM_MEDIA_TYPE},
            )
            body = _assert_scim_error(response, 400, expected_scim_type="invalidValue")
            return {"status": body.get("status"), "scimType": body.get("scimType")}

        step("scim_error_missing_required_400", missing_required_error)

        def unauthenticated_error() -> dict[str, Any]:
            response = raw(anon_http, "GET", SCIM_USERS_PATH)
            body = _assert_scim_error(response, 401, require_www_authenticate=True)
            return {"status": body.get("status")}

        step("unauthenticated_scim_401", unauthenticated_error)

        def successful_list_envelope() -> dict[str, Any]:
            response = raw(http, "GET", SCIM_USERS_PATH)
            body = _assert_list_response(response)
            return {"totalResults": body.get("totalResults")}

        step("successful_list_is_scim_list_response", successful_list_envelope)

    except Exception as exc:
        if not result.failures:
            error = f"{type(exc).__name__}: {exc}"
            result.failures.append({"name": "synthetic_cycle", "error": error[:1000]})
            _emit(f"FAIL synthetic_cycle: {error[:500]}")
    finally:
        cleanup_targets = (
            ("cleanup_group", Group, created_ids.get("group")),
            ("cleanup_user_1", user_enterprise, created_ids.get("user1")),
            ("cleanup_user_2", user_enterprise, created_ids.get("user2")),
        )
        for label, model, resource_id in cleanup_targets:
            if resource_id is None:
                continue
            try:
                scim.delete(model, resource_id)
                result.cleanup.append(f"{label}=deleted")
            except Exception as exc:
                if type(exc).__name__ in {"NoTargetException", "NotFoundException"}:
                    result.cleanup.append(f"{label}=already-gone")
                else:
                    detail = f"{label}: {type(exc).__name__}: {exc}"
                    result.cleanup.append(f"{label}=error")
                    result.cleanup_errors.append(detail[:500])

        result.requests = scim.total_requests
        result.rate_limit_retries = scim.rate_limit_retries
        result.media_problems = media_type_problems(scim.responses)
        http.close()
        anon_http.close()

    return result


def run_target(
    *,
    base_url: str,
    token: str,
    seed: int,
    min_interval: float,
    window_seconds: float,
    max_in_window: int,
    max_attempts: int,
    request_timeout: float,
) -> GateOutcome:
    """Run discovery, CRUD/PATCH tester checks and the synthetic cycle."""
    scim_base = base_url.rstrip("/") + "/scim/v2"
    pacer = Pacing(
        min_interval=min_interval,
        window_seconds=window_seconds,
        max_in_window=max_in_window,
    )
    http = httpx2.Client(
        base_url=scim_base,
        headers={"Authorization": f"Bearer {token}", "Accept": SCIM_MEDIA_TYPE},
        timeout=request_timeout,
    )
    client = PoliteSCIMClient(http, pacer=pacer, max_attempts=max_attempts)
    try:
        _emit("=== scim2-tester discovery ===")
        discovery_outcomes = _run_tester(
            client,
            include_tags={"discovery"},
            exclude_tags=set(),
            seed=seed,
            label="discovery",
        )
        config = getattr(client.provider, "config", None)
        if config is None:
            capability_problems = ["ServiceProviderConfig discovery produced no provider configuration"]
            capabilities: dict[str, bool] = {}
            excluded_tags: set[str] = set()
        else:
            capability_problems, capabilities, excluded_tags = _capability_checks(config)
        capability_problems.extend(_missing_discovery_checks(discovery_outcomes))

        _emit("=== scim2-tester crud/patch ===")
        crudpatch_outcomes = _run_tester(
            client,
            include_tags={"crud", "patch", "misc"},
            exclude_tags=excluded_tags,
            seed=seed,
            label="crudpatch",
        )
        discovery_report = classify_outcomes("discovery", discovery_outcomes, markers=())
        crudpatch_report = classify_outcomes("crudpatch", crudpatch_outcomes, markers=KNOWN_FAILURE_MARKERS)

        _emit("=== scim2-client synthetic IdP cycle ===")
        synthetic = run_synthetic_cycle(
            base_url=base_url,
            token=token,
            pacer=pacer,
            max_attempts=max_attempts,
            request_timeout=request_timeout,
        )
        return GateOutcome(
            discovery=discovery_report,
            crudpatch=crudpatch_report,
            synthetic=synthetic,
            capabilities=capabilities,
            capability_problems=capability_problems,
            excluded_tags=sorted(excluded_tags),
            tester_requests=client.total_requests,
            tester_rate_limit_retries=client.rate_limit_retries,
        )
    finally:
        http.close()


def _outcome_to_dict(outcome: CheckOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "title": outcome.title,
        "resource_type": outcome.resource_type,
        "attribute": outcome.attribute,
        "reason": outcome.reason[:1000],
    }


def _suite_to_dict(report: ClassifiedSuite) -> dict[str, Any]:
    return {
        "suite": report.suite,
        "total": report.total,
        "passed": report.passed,
        "expected_by_ticket": dict(sorted(report.expected_by_ticket.items())),
        "skipped": report.skipped,
        "unexpected": [_outcome_to_dict(outcome) for outcome in report.unexpected],
    }


def _synthetic_to_dict(synthetic: SyntheticResult) -> dict[str, Any]:
    return {
        "prefix": synthetic.prefix,
        "ok": synthetic.ok,
        "passed_steps": synthetic.passed_steps,
        "total_steps": len(synthetic.steps),
        "steps": synthetic.steps,
        "failures": synthetic.failures,
        "cleanup": synthetic.cleanup,
        "cleanup_errors": synthetic.cleanup_errors,
        "requests": synthetic.requests,
        "rate_limit_429_retries": synthetic.rate_limit_retries,
        "media_type_problems": synthetic.media_problems,
    }


def _render_outcome(outcome: GateOutcome) -> str:
    lines = [format_suite_report(outcome.discovery), format_suite_report(outcome.crudpatch)]
    synthetic = outcome.synthetic
    lines.extend(
        [
            "=== scim2-client synthetic IdP cycle ===",
            f"prefix={synthetic.prefix}",
            f"steps={len(synthetic.steps)} passed={synthetic.passed_steps} failed={len(synthetic.failures)} requests={synthetic.requests} rate_limit_429_retries={synthetic.rate_limit_retries}",
        ]
    )
    lines.extend(f"SYNTHETIC FAILURE {failure['name']}: {failure['error']}" for failure in synthetic.failures)
    lines.extend(f"MEDIA TYPE PROBLEM {problem}" for problem in synthetic.media_problems)
    if synthetic.cleanup:
        lines.append(f"synthetic cleanup: {', '.join(synthetic.cleanup)}")
    lines.extend(f"SYNTHETIC CLEANUP ERROR {error}" for error in synthetic.cleanup_errors)
    if outcome.capabilities:
        flags = " ".join(f"{name}={value}" for name, value in outcome.capabilities.items())
        lines.append(f"ServiceProviderConfig capabilities: {flags}")
    if outcome.excluded_tags:
        lines.append(f"excluded tester tags (declared unsupported): {', '.join(outcome.excluded_tags)}")
    lines.extend(f"CAPABILITY PROBLEM {problem}" for problem in outcome.capability_problems)
    expected_tickets = sorted(set(outcome.discovery.expected_by_ticket) | set(outcome.crudpatch.expected_by_ticket))
    lines.extend(f"known ticket marker {ticket}: {KNOWN_TICKETS.get(ticket, 'unknown ticket')}" for ticket in expected_tickets)
    lines.extend(
        [
            f"tester requests={outcome.tester_requests} rate_limit_429_retries={outcome.tester_rate_limit_retries}",
            f"cleanup: {outcome.cleanup_detail}",
            f"=== VERDICT: {'PASS' if outcome.ok else 'FAIL'} ===",
        ]
    )
    return "\n".join(lines)


def _report_payload(outcome: GateOutcome, *, mode: str, base_url: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "base_url": base_url.rstrip("/"),
        "discovery": _suite_to_dict(outcome.discovery),
        "crudpatch": _suite_to_dict(outcome.crudpatch),
        "synthetic": _synthetic_to_dict(outcome.synthetic),
        "capabilities": outcome.capabilities,
        "excluded_tags": outcome.excluded_tags,
        "capability_problems": outcome.capability_problems,
        "tester_requests": outcome.tester_requests,
        "tester_rate_limit_429_retries": outcome.tester_rate_limit_retries,
        "cleanup": {"ok": outcome.cleanup_ok, "detail": outcome.cleanup_detail},
        "ok": outcome.ok,
    }


def _allowed_report_roots() -> tuple[Path, ...]:
    roots = [REPO_ROOT.resolve(), Path(tempfile.gettempdir()).resolve()]
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        roots.append(Path(runner_temp).resolve())
    return tuple(roots)


def _is_within(root: Path, resolved: Path) -> bool:
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_report_path(raw: str | Path) -> Path:
    resolved = Path(raw).expanduser().resolve()
    if not any(_is_within(root, resolved) for root in _allowed_report_roots()):
        raise ValueError(f"report path {str(raw)!r} resolves outside the permitted report roots")
    return resolved


def _write_report(path_text: str | None, payload: Mapping[str, Any]) -> int:
    if not path_text:
        return 0
    try:
        path = _safe_report_path(path_text)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    except (OSError, ValueError) as exc:
        _emit(f"error: cannot write report {path_text}: {exc}")
        return 2
    _emit(f"report written to {path_text}")
    return 0


def _pacing_values(args: argparse.Namespace, *, mode: str) -> tuple[float, int]:
    default_min_interval, default_max_in_window = (COMPOSE_MIN_INTERVAL, COMPOSE_MAX_IN_WINDOW) if mode == "compose" else (LIVE_MIN_INTERVAL, LIVE_MAX_IN_WINDOW)
    min_interval = args.min_interval if args.min_interval is not None else default_min_interval
    max_in_window = args.max_in_window if args.max_in_window is not None else default_max_in_window
    return float(min_interval), int(max_in_window)


def _load_frontdoor_harness() -> Any:
    if str(BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(BACKEND_ROOT))
    import importlib

    return importlib.import_module("tests.e2e.scim_frontdoor.test_scim_frontdoor_e2e")


def _run_compose(args: argparse.Namespace) -> int:
    harness = _load_frontdoor_harness()
    docker_problem = harness._docker_daemon_problem()
    if docker_problem is not None:
        _emit(f"error: Docker is required for --compose mode: {docker_problem}")
        return 3

    project, image_tag, env = harness._build_stack_env()
    token = secrets.token_hex(24)
    env["SCIM_E2E_SCIM_TOKEN"] = token
    env["SCIM_E2E_RATE_LIMIT_REQUESTS"] = str(args.rate_limit_requests)

    min_interval, max_in_window = _pacing_values(args, mode="compose")
    outcome: GateOutcome | None = None
    stack_error: Exception | None = None
    target_error: Exception | None = None
    cleanup_ok = True
    cleanup_detail = "not attempted"
    base_url = ""

    with tempfile.TemporaryDirectory(prefix="farna-scim-conformance-") as temp_dir:
        port_reset_path = Path(temp_dir) / "ports-reset.yml"
        port_reset_path.write_text(harness._PORT_RESET_OVERRIDE, encoding="utf-8")
        compose_files = (str(harness._ROOT_COMPOSE), str(harness._OVERLAY_COMPOSE), str(port_reset_path))
        try:
            _emit(f"STACK: building/starting compose stack project={project} (unique image tag)")
            try:
                stack = harness._start_stack(project, image_tag, env, compose_files)
            except Exception as exc:
                stack_error = exc
                traceback.print_exc()
            else:
                base_url = stack.base_url
                _emit(f"STACK: ready base_url={base_url}")
                try:
                    outcome = run_target(
                        base_url=base_url,
                        token=token,
                        seed=args.seed,
                        min_interval=min_interval,
                        window_seconds=args.window_seconds,
                        max_in_window=max_in_window,
                        max_attempts=args.max_attempts,
                        request_timeout=args.request_timeout,
                    )
                except Exception as exc:
                    target_error = exc
                    traceback.print_exc()
        finally:
            try:
                harness._teardown(project, env, image_tag, compose_files)
                cleanup_ok = True
                cleanup_detail = "docker compose down -v --remove-orphans ok; unique backend image removed"
            except Exception as exc:
                cleanup_ok = False
                cleanup_detail = f"FAILED: {type(exc).__name__}: {exc}"
            _emit(f"CLEANUP: {cleanup_detail}")

    if stack_error is not None:
        _emit(f"STACK ERROR: {type(stack_error).__name__}: {stack_error}")
        return 3
    if target_error is not None or outcome is None:
        _emit(f"TARGET ERROR: {type(target_error).__name__}: {target_error}")
        return 1
    outcome.cleanup_ok = cleanup_ok
    outcome.cleanup_detail = cleanup_detail
    _emit(_render_outcome(outcome))
    report_code = _write_report(args.report, _report_payload(outcome, mode="compose", base_url=base_url))
    if report_code != 0:
        return report_code
    return 0 if outcome.ok else 1


def _run_live(args: argparse.Namespace) -> int:
    token = args.token if args.token is not None else os.environ.get(args.token_env, "")
    if not token:
        _emit(f"error: no SCIM token supplied (use --token or set {args.token_env})")
        return 2
    min_interval, max_in_window = _pacing_values(args, mode="live")
    try:
        outcome = run_target(
            base_url=args.base_url,
            token=token,
            seed=args.seed,
            min_interval=min_interval,
            window_seconds=args.window_seconds,
            max_in_window=max_in_window,
            max_attempts=args.max_attempts,
            request_timeout=args.request_timeout,
        )
    except Exception as exc:
        traceback.print_exc()
        _emit(f"TARGET ERROR: {type(exc).__name__}: {exc}")
        return 1
    _emit(_render_outcome(outcome))
    report_code = _write_report(args.report, _report_payload(outcome, mode="live", base_url=args.base_url))
    if report_code != 0:
        return report_code
    return 0 if outcome.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scim-conformance-gate",
        description="Run the pinned python-scim conformance gate against a SCIM 2.0 endpoint.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--compose",
        action="store_true",
        help="boot the shipped-front-door SCIM e2e compose stack and run the gate against it",
    )
    target.add_argument("--base-url", help="install root URL of an already-running install (SCIM is at /scim/v2)")
    parser.add_argument("--token", help="SCIM bearer token (prefer --token-env)")
    parser.add_argument("--token-env", default="FARNA_CONTROL_SCIM_TOKEN", help="environment variable holding the SCIM bearer token")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"scim2-tester deterministic seed (default {DEFAULT_SEED})")
    parser.add_argument("--min-interval", type=float, default=None, help="minimum seconds between SCIM requests")
    parser.add_argument("--window-seconds", type=float, default=DEFAULT_WINDOW_SECONDS, help="pacing window in seconds")
    parser.add_argument("--max-in-window", type=int, default=None, help="maximum requests per pacing window")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="maximum attempts per request on 429")
    parser.add_argument("--request-timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT, help="per-request timeout in seconds")
    parser.add_argument(
        "--rate-limit-requests",
        type=int,
        default=int(COMPOSE_RATE_LIMIT_REQUESTS),
        help="compose mode only: SCIM rate-limit request ceiling for the test stack",
    )
    parser.add_argument("--report", help="optional path for a JSON gate report (never contains the token)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_attempts < 1:
        parser.error("--max-attempts must be >= 1")
    if args.window_seconds <= 0:
        parser.error("--window-seconds must be > 0")
    if args.compose:
        return _run_compose(args)
    return _run_live(args)


if __name__ == "__main__":
    sys.exit(main())
