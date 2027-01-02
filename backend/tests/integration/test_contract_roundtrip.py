"""Contract round-trip: live response vs OpenAPI schema vs generated frontend type (FAR-2702).

A test that fakes the transport can only prove our own assumption. This module
closes one narrow, high-value loop: for a small, explicitly listed sample of
routes (GET reads plus the POST materialisers a changed handler must cover) it
calls the REAL endpoint through the ASGI app against Postgres and checks the
LIVE response against two independent statements of the contract:

1. the app's own OpenAPI schema (the same document ``/openapi.json`` serves and
   ``frontend/src/lib/api/schema.ts`` is generated from), and
2. the generated frontend type in ``frontend/src/lib/api/schema.ts`` — the file
   the SPA compiles against.

The sample is deliberately tiny and deterministic. It is not an attempt to
cover every route: a broad sweep belongs to the schema-freshness gate; this is
the executable proof that a wire key and its declared type agree end-to-end.
A sample entry may be a WRITE route. What its live call needs is derived from
the contract - a ``request_json`` when the operation declares a ``requestBody``
- plus optional ``request_path``/``expected_status``, or ``seed_template`` when
the contract declares no body and the row the path names must be materialised;
its live case runs against a fresh org so the row it creates never perturbs the
shared test org.

Because a fixed sample would never touch the route a PR actually changed, the
sample is paired with a RATCHET. The inventory is every operation in the app's
OpenAPI document, each mapped to the module AND function that defines its
handler. The ratchet is derived from the DIFF: the changed line ranges of each
``backend/src/farna/api/`` file this PR touched are resolved to the handler
functions they fall inside (or added), and a route whose handler changed or is
new must have a round-trip case. ``tests/architecture/contract_roundtrip_baseline.json``
lists the routes that predate the mechanism and are unchanged; it can never
excuse a changed handler.

Module-level granularity was the original design and it was inert: the baseline
listed 682 of the 685 routes, so "a route in a changed module needs a case"
either demanded a case for every route in a large module or was vacuous. Handler
granularity makes the control precise - a one-line edit to the handler behind a
baselined route is a failure, while an untouched sibling route in the same file
is not.

A negative case proves the checker actually catches the defect class it exists
for: a camelCase key where the contract declares snake_case (and vice versa) is
reported, never silently accepted. Further pure tests prove the diff parser, the
handler resolver and the ratchet predicate itself fail on a changed handler with
no case.

The limitation is real and documented in ``docs/testing/transport-policy.md``:
this catches OUR drift. It cannot see a provider changing its payload — that is
FAR-2703.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import sqlalchemy
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from farna.auth.jwt import create_access_token, decode_principal
from farna.capture.activity import AGENT_ACTIVITY_SCOPE_NOTE
from farna.core.evidence_pack import EvidenceSigningError
from farna.detection_only import DETECTION_ONLY_DISCLOSURE, find_prevention_claims
from farna.settings import get_settings
from tests.integration._workspace import default_workspace_id

# The live case calls the REAL app through ``integration_client`` (an httpx
# ``AsyncClient`` on ``ASGITransport``) rather than respx, so the strict
# transport sentinel's ``assert_all_mocked`` router would reject the ASGI
# request before it reaches the app. Opt this module out of that sentinel, as
# ``tests/connectors/test_rest_contract.py`` does for its real transport.
pytestmark = [pytest.mark.integration, pytest.mark.transport_allow_live_http]

_VALID_32 = "a" * 32
_SAMPLE_MODEL_BACKEND_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


def _write_org_backend_id(org_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"contract-write-org-backend/{org_id}")


#: Sentinel returned by ``_ts_operation_response_type`` when a route's success
#: response is emitted inline (``{ [key: string]: unknown; }``) rather than as a
#: named ``components["schemas"]`` type - e.g. a handler annotated ``dict[str, Any]``.
INLINE_RESPONSE_TYPE = "__inline_response__"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCHEMA_TS = _REPO_ROOT / "frontend" / "src" / "lib" / "api" / "schema.ts"
_ROUNDTRIP_BASELINE = Path(__file__).resolve().parents[1] / "architecture" / "contract_roundtrip_baseline.json"

#: CI sets this to the newline-separated repo paths of the API files this PR
#: changed (``backend/src/farna/api/...``). When it is unset no module is
#: considered changed, so the ratchet is a no-op locally - the pure predicate
#: tests below still prove the rule.
CHANGED_API_FILES_ENV = "FARNA_CONTRACT_CHANGED_API_FILES"

#: CI sets this to the same base revision it diffed for the file list above.
#: The changed line ranges (and therefore the changed HANDLERS) are derived from
#: ``git diff --unified=0 <base> HEAD``. Without it the ratchet cannot know which
#: handler changed and fails closed rather than falling back to module
#: granularity (which the baseline made inert).
BASE_REF_ENV = "FARNA_CONTRACT_BASE_REF"

#: Only the API package owns route handlers; a change anywhere else cannot
#: introduce an uncovered route, and CI diffs exactly this prefix.
API_SOURCE_PREFIX = "backend/src/farna/api/"

#: The OpenAPI path-item keys that name an operation.
_OPENAPI_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})

#: The single ``manual`` node of the pipeline the run-start samples execute. A
#: manual node needs no agent, so the pipeline snapshots and starts as it is.
_RUN_START_NODE_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

#: The sample. Every entry must keep a response model AND a generated
#: frontend type; ``test_sampled_routes_have_a_generated_frontend_type``
#: enforces that, so a route that loses either drops out loudly.
#:
#: The GET entries are also called live against Postgres (see
#: ``test_live_response_matches_openapi_and_generated_type``). A write entry
#: carries a ``request_path`` (path parameters materialised), a
#: ``request_json`` body and an ``expected_status`` so it can be called live
#: against its own freshly seeded org (``write_org``), while its response
#: schema and generated frontend type are also checked deterministically
#: against ``SAMPLE_PAYLOADS``. An entry may also carry ``params`` for a route
#: that requires a query argument (the evidence pack is scoped to one run and
#: 422s without ``run_id``).
_SIMPLEST_WORKFLOW_ID = "00000000-0000-0000-0000-000000000071"

#: The rerun route carries a path parameter resolved to a real, freshly seeded
#: source run by the ``rerun_source_run`` fixture; its request body is empty by
#: design (the rerun copies the source payload server-side).
_RERUN_ROUTE_PATH = "/api/v1/runs/{run_id}/rerun"

#: The HMAC secret the live webhook sample stores on its trigger (plaintext
#: legacy value, accepted by the shared resolver's dated shim) and signs with.
_WEBHOOK_HMAC_SECRET = "contract-hmac-secret"

#: The password the refresh sample sets on the ``write_org`` account so it can
#: log in through the real API and obtain a genuine refresh cookie.
_REFRESH_SESSION_PASSWORD = "contract-roundtrip-refresh-123"

#: A single flat ``manual`` node (no agent_id) - enough for
#: ``create_snapshot_from_live_graph`` and the input validation on rerun.
_MINIMAL_GRAPH_NODES = [
    {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "node_type": "manual",
        "position": {"x": 0, "y": 0},
    }
]

SAMPLED_ROUTES: tuple[dict[str, Any], ...] = (
    {"path": "/api/v1/me", "method": "get", "operation_id": "me_api_v1_me_get"},
    {"path": "/api/v1/auth/me", "method": "get", "operation_id": "me_api_v1_auth_me_get"},
    {
        # FAR-3135 added the deferred-admission population to ``deployment_info``.
        # The endpoint is public and answers 200 on a fresh deployment.
        "path": "/api/v1/deployment",
        "method": "get",
        "operation_id": "deployment_info_api_v1_deployment_get",
    },
    {"path": "/api/v1/me/settings", "method": "get", "operation_id": "get_user_settings_api_v1_me_settings_get"},
    {
        # The caller's own sidebar feature-visibility preferences: a fresh
        # account has none, so the live read is the empty map.
        "path": "/api/v1/me/feature-visibility",
        "method": "get",
        "operation_id": "get_feature_visibility_api_v1_me_feature_visibility_get",
    },
    {
        # The write sample sets one preference on the fresh write_org account
        # and echoes the stored map.
        "path": "/api/v1/me/feature-visibility/{flag_name}",
        "request_path": "/api/v1/me/feature-visibility/webhook_notification_log",
        "method": "put",
        "operation_id": "update_feature_visibility_api_v1_me_feature_visibility__flag_name__put",
        "request_json": {"value": "hide"},
        "expected_status": 200,
    },
    {
        # FAR-3283 added ``get_first_run_readiness``. A fresh org answers 200
        # with an honest not-ready readiness body, so the live case needs no
        # seeding beyond the shared admin principal.
        "path": "/api/v1/onboarding/first-run",
        "method": "get",
        "operation_id": "get_first_run_readiness_api_v1_onboarding_first_run_get",
    },
    {
        "path": "/api/v1/onboarding/reference-stack",
        "method": "get",
        "operation_id": "get_reference_stack_preflight_api_v1_onboarding_reference_stack_get",
    },
    {
        # FAR-3284 made dismissal a per-account record. The write sample's
        # fresh org takes the dismissal and returns ``dismissed: true``.
        "path": "/api/v1/onboarding/dismiss",
        "method": "post",
        "operation_id": "dismiss_onboarding_api_v1_onboarding_dismiss_post",
        "no_request_body": True,
    },
    {
        "path": "/api/v1/onboarding/repository-probe",
        "method": "post",
        "operation_id": "probe_repository_endpoint_api_v1_onboarding_repository_probe_post",
        "request_json": {
            "stack_id": "python-uv-pytest",
            "repository_path": "/nonexistent-repository-probe-path-00000000",
        },
        "expected_status": 200,
    },
    {
        "path": "/api/v1/admin/audit/evidence-pack",
        "method": "get",
        "operation_id": "evidence_pack_endpoint_api_v1_admin_audit_evidence_pack_get",
        # The pack is scoped to one run. The sample seeds a REAL run (below) and
        # injects its id into params["run_id"]; the placeholder only documents
        # the shape.
        "params": {"run_id": "00000000-0000-0000-0000-0000000000b3"},
        "seed_params_run": True,
    },
    {
        "path": "/api/v1/admin/audit/verification-key",
        "method": "get",
        "operation_id": "verification_key_endpoint_api_v1_admin_audit_verification_key_get",
    },
    {
        "path": "/api/v1/admin/audit/verify",
        "method": "get",
        "operation_id": "verify_chain_endpoint_api_v1_admin_audit_verify_get",
    },
    {
        "path": "/api/v1/admin/orgs",
        "method": "get",
        "operation_id": "admin_list_orgs_api_v1_admin_orgs_get",
        "system_admin": True,
    },
    {
        "path": "/api/v1/agents/catalogue",
        "method": "get",
        "operation_id": "list_agent_catalogue_bundles_endpoint_api_v1_agents_catalogue_get",
    },
    {
        "path": "/api/v1/agents",
        "method": "get",
        "operation_id": "list_agents_endpoint_api_v1_agents_get",
        "params": {"catalogue_only": "true"},
    },
    {
        "path": "/api/v1/agents/catalogue/{identifier}/copy",
        "request_path": "/api/v1/agents/catalogue/persona-pull-request-reviewer/copy",
        "method": "post",
        "operation_id": "copy_agent_catalogue_bundle_endpoint_api_v1_agents_catalogue__identifier__copy_post",
        "expected_status": 201,
        "no_request_body": True,
    },
    {
        # FLOOR-03: the detection-only outputs read returns reported provenance
        # labels and detection-only wording; the seed records one hook output so
        # the live response carries a real item.
        "path": "/api/v1/runs/{run_id}/detection-only-outputs",
        "method": "get",
        "operation_id": "list_detection_only_outputs_endpoint_api_v1_runs__run_id__detection_only_outputs_get",
        "seed": "detection_only_run",
    },
    {
        # RULES-01/02/03: the read-only Workspace rules surface answers 200 with
        # reported provenance and detection-only wording (source_missing on a
        # fresh org).
        "path": "/api/v1/workspace-rules",
        "method": "get",
        "operation_id": "get_workspace_rules_api_v1_workspace_rules_get",
    },
    {
        "path": "/api/v1/libraries/{primitive_id}/create-pipeline",
        "request_path": f"/api/v1/libraries/{_SIMPLEST_WORKFLOW_ID}/create-pipeline",
        "method": "post",
        "operation_id": "create_pipeline_from_template_endpoint_api_v1_libraries__primitive_id__create_pipeline_post",
        "request_json": {"name": "Contract Roundtrip Pipeline", "description": "Created from the library template"},
        "expected_status": 201,
    },
    {
        "path": "/api/v1/libraries/{primitive_id}/onboarding-pipeline",
        "request_path": f"/api/v1/libraries/{_SIMPLEST_WORKFLOW_ID}/onboarding-pipeline",
        "method": "post",
        "operation_id": "onboarding_pipeline_endpoint_api_v1_libraries__primitive_id__onboarding_pipeline_post",
        "request_json": {
            "name": "Contract Roundtrip Pipeline",
            "description": "Created from the library template",
            "model_backend_id": str(_SAMPLE_MODEL_BACKEND_ID),
        },
        "expected_status": 201,
    },
    {
        "path": _RERUN_ROUTE_PATH,
        "request_path": _RERUN_ROUTE_PATH,
        "method": "post",
        "operation_id": "trigger_rerun_api_v1_runs__run_id__rerun_post",
        "expected_status": 202,
        "no_request_body": True,
    },
    {
        "path": "/api/v1/pipelines/from-template/{template_id}",
        "method": "post",
        "operation_id": "create_pipeline_from_template_endpoint_api_v1_pipelines_from_template__template_id__post",
        "expected_status": 201,
        "seed_template": True,
    },
    {
        "path": "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/tier-backend-mapping",
        "method": "patch",
        "operation_id": "set_install_tier_backend_mapping_endpoint_api_v1_libraries_collections__primitive_id__installs__install_id__tier_backend_mapping_patch",
        "request_json": {"tier_backend_mapping": {"light": "backend-light", "standard": "backend-standard", "deep": "backend-deep"}},
        "expected_status": 200,
        "seed": "tier_backend_mapping",
    },
    {
        # FAR-2919 changed ``create_profile`` (the owner-team gate).
        "path": "/api/v1/environment-profiles",
        "method": "post",
        "operation_id": "create_profile_api_v1_environment_profiles_post",
        "expected_status": 201,
        "request_json": {"name": "Contract Roundtrip Profile", "provider_type": "local_docker"},
    },
    {
        # FAR-2919 changed ``update_profile``. The path names an existing row, so
        # the live case seeds one through the same real API before the PUT.
        "path": "/api/v1/environment-profiles/{profile_id}",
        "method": "put",
        "operation_id": "update_profile_api_v1_environment_profiles__profile_id__put",
        "request_json": {"description": "Updated by the contract round-trip"},
    },
    {
        # FAR-1784 changed ``list_profiles`` (the air-gap provider-type filter).
        "path": "/api/v1/environment-profiles",
        "method": "get",
        "operation_id": "list_profiles_api_v1_environment_profiles_get",
    },
    {
        # FAR-1784 changed ``list_connector_types`` (the shared air-gap filter).
        "path": "/api/v1/connectors/types",
        "method": "get",
        "operation_id": "list_connector_types_api_v1_connectors_types_get",
    },
    {
        # FAR-1784 changed ``list_model_backend_presets_endpoint`` (the air-gap
        # preset filter).
        "path": "/api/v1/model-backends/presets",
        "method": "get",
        "operation_id": "list_model_backend_presets_endpoint_api_v1_model_backends_presets_get",
    },
    {
        # FAR-1784 changed ``get_runners_status`` (the shared provider-type filter).
        "path": "/api/v1/runners/status",
        "method": "get",
        "operation_id": "get_runners_status_api_v1_runners_status_get",
    },
    {
        # FAR-1784 added the air-gap readiness route.
        "path": "/api/v1/admin/air-gap/readiness",
        "method": "get",
        "operation_id": "get_air_gap_readiness_api_v1_admin_air_gap_readiness_get",
    },
    {
        "path": "/api/v1/runs/{run_id}",
        "method": "get",
        "operation_id": "get_run_status_api_v1_runs__run_id__get",
        "seed": "run",
    },
    {
        # FAR-3057 canonicalises the attempt's stored error_code at the read
        # boundary. Seed a real run with one attempt carrying a legacy raw
        # spelling so the live response proves the canonicalisation.
        "path": "/api/v1/runs/{run_id}/attempts",
        "method": "get",
        "operation_id": "list_run_attempts_api_v1_runs__run_id__attempts_get",
        "seed": "run_attempt",
    },
    {
        # FAR-1397 exposes the run-frozen authored parameter values a check can
        # read, sourced only from the run's immutable snapshot.
        "path": "/api/v1/runs/{run_id}/authored-values",
        "method": "get",
        "operation_id": "get_run_authored_values_endpoint_api_v1_runs__run_id__authored_values_get",
        "seed": "run",
    },
    {
        "path": "/api/v1/runs/{run_id}/agent-activity",
        "method": "get",
        "operation_id": "get_run_agent_activity_endpoint_api_v1_runs__run_id__agent_activity_get",
        "seed": "agent_activity_run",
    },
    # FAR-2910 changed these five run-starting handlers (the new-run team check).
    # Each path names existing rows; ``seed`` says what ``_seed_run_start`` must
    # create in the fresh org before the call.
    {
        "path": "/api/v1/runs/{run_id}/nodes/{node_id}/recover",
        "method": "post",
        "operation_id": "recover_run_node_api_v1_runs__run_id__nodes__node_id__recover_post",
        "seed": "failed_run",
        "request_json": {"input_data": {"result": "recovered by the contract round-trip"}},
    },
    {
        "path": "/api/v1/runs/{run_id}/feedback",
        "method": "post",
        "operation_id": "create_feedback_api_v1_runs__run_id__feedback_post",
        "expected_status": 201,
        "seed": "run",
        "request_json": {
            "review_id": "contract-roundtrip",
            "rejection_reason": "Recorded by the contract round-trip",
            "producing_node_id": _RUN_START_NODE_ID,
            "feedback_handler_type": "human",
        },
    },
    {
        "path": "/api/v1/variant-groups/{group_id}/run",
        "method": "post",
        "operation_id": "run_variant_api_v1_variant_groups__group_id__run_post",
        "seed": "variant_group",
        "request_json": {"input_payload": {"topic": "contract round-trip"}},
    },
    {
        "path": "/api/v1/variant-groups/{group_id}/batch-run",
        "method": "post",
        "operation_id": "run_batch_api_v1_variant_groups__group_id__batch_run_post",
        "seed": "variant_group",
        "request_json": {"input_payload": {"topic": "contract round-trip"}},
    },
    {
        "path": "/api/v1/variant-batches/{batch_id}/re-fire",
        "method": "post",
        "operation_id": "re_fire_batch_api_v1_variant_batches__batch_id__re_fire_post",
        "seed": "variant_batch",
        "no_request_body": True,
    },
    {
        "path": "/api/v1/variant-groups/{group_id}/restore",
        "method": "post",
        "operation_id": "restore_group_api_v1_variant_groups__group_id__restore_post",
        "seed": "deleted_variant_group",
        "no_request_body": True,
    },
    {
        # FAR-2934 changed ``receive_webhook`` (push_mode validation + audit).
        # The route declares no requestBody (it parses ``Request`` manually) and
        # an inline 202 response, so this live case seeds a real webhook trigger
        # and posts a signed delivery, then checks the live body against both
        # contracts. ``no_request_body`` keeps the generic write-body guard out;
        # ``sign_webhook`` makes the call send the HMAC headers and raw bytes.
        "path": "/api/v1/triggers/{trigger_id}/webhook",
        "method": "post",
        "operation_id": "receive_webhook_api_v1_triggers__trigger_id__webhook_post",
        "request_json": {"event": "contract-roundtrip", "push_mode": "same_branch"},
        "expected_status": 202,
        "seed": "webhook_trigger",
        "sign_webhook": True,
        "no_request_body": True,
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/triggers",
        "method": "post",
        "operation_id": "create_trigger_api_v1_pipelines__pipeline_id__triggers_post",
        "seed": "observability_alert_create",
        "request_json": {
            "name": "contract-observability-alert",
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": "00000000-0000-0000-0000-0000000000c1"},
        },
        "expected_status": 201,
    },
    {
        # FAR-2924 added the scheduled activity-report export. It is a live
        # write against the fresh ``write_org`` (like the environment-profile
        # create sample) and returns ``ActivityReportScheduleResponse``.
        "path": "/api/v1/activity-reports/schedules",
        "method": "post",
        "operation_id": "create_activity_report_schedule_api_v1_activity_reports_schedules_post",
        "request_json": {
            "name": "Contract Roundtrip Activity Report",
            "cron_expression": "0 9 * * 1",
            "recipients": ["ops@example.com"],
        },
        "expected_status": 201,
    },
    {
        # FAR-3496 changed ``login`` to apply the durable per-account lockout
        # before password verification. Seed the fresh write-org account with a
        # real password hash, then call the actual pre-auth route with its
        # email/password JSON body. The route declares an inline ``unknown``
        # success body, so the token shape is asserted semantically below.
        "path": "/api/v1/auth/login",
        "method": "post",
        "operation_id": "login_api_v1_auth_login_post",
        "seed": "login_session",
        "request_json": {"email": "placeholder@example.com", "password": _REFRESH_SESSION_PASSWORD},
        "expected_status": 200,
    },
    {
        # FAR-3094 changed ``refresh`` (the rotated access token now carries the
        # LIVE ``is_system_admin`` flag re-read on rotation). Its only credential
        # is the httpOnly refresh cookie a real password login mints,
        # so ``seed`` logs in through the same API first; the route declares an
        # inline ``unknown`` success body, so the access-token shape is asserted
        # semantically in the live test below.
        "path": "/api/v1/auth/refresh",
        "method": "post",
        "operation_id": "refresh_api_v1_auth_refresh_post",
        "seed": "refresh_session",
        "no_request_body": True,
        "expected_status": 200,
    },
    {
        # FAR-3323: the admin feature-flag writers. The toggle writes only the
        # fresh write_org's feature_overrides; the instance-availability write
        # updates the shared catalog row (available=true is the seeded state, so
        # the live sample leaves no install-wide kill behind). Both require a
        # system-admin token, which the sample opts into with ``system_admin``.
        "path": "/api/v1/admin/feature-flags/{flag_name}",
        "request_path": "/api/v1/admin/feature-flags/webhook_trigger",
        "method": "put",
        "operation_id": "toggle_feature_flag_api_v1_admin_feature_flags__flag_name__put",
        "request_json": {"enabled": True},
        "expected_status": 200,
        "system_admin": True,
    },
    {
        "path": "/api/v1/admin/feature-flags/{flag_name}/instance-availability",
        "request_path": "/api/v1/admin/feature-flags/eval_system/instance-availability",
        "method": "put",
        "operation_id": "set_feature_flag_instance_availability_api_v1_admin_feature_flags__flag_name__instance_availability_put",
        "request_json": {"available": True},
        "expected_status": 200,
        "system_admin": True,
        "seed_catalog": True,
    },
    {
        # FAR-3325 added the read-only invite-token probe. An unusable token makes
        # the live call deterministic with no seeding: the terminal ``not_found``
        # verdict the accept page renders IS the live body, checked against both
        # the OpenAPI schema and the generated frontend type. The ``valid`` wire
        # shape (which carries identity) is asserted live, against a real seeded
        # invitation, by ``test_live_valid_invite_token_reports_the_invited_identity``.
        "path": "/api/v1/auth/accept-invite/validate",
        "method": "post",
        "operation_id": "accept_invite_validate_api_v1_auth_accept_invite_validate_post",
        "request_json": {"token": "contract-roundtrip-unusable-invite-token"},
        "expected_status": 200,
    },
    {
        # FAR-3546 added the runner workspace allowlist management API. The
        # path-free capability read and the admin-gated list are live against
        # the shared org; their responses are validated against both contracts.
        "path": "/api/v1/runners/workspaces",
        "method": "get",
        "operation_id": "list_runner_workspace_folders_route_api_v1_runners_workspaces_get",
    },
    {
        "path": "/api/v1/runners/workspaces/capability",
        "method": "get",
        "operation_id": "get_runner_workspace_capability_api_v1_runners_workspaces_capability_get",
    },
    {
        # The add route runs against the fresh write_org; the canonical host
        # directory exists on the runner and is only recorded in the throwaway
        # org's allowlist (no file is written or deleted).
        "path": "/api/v1/runners/workspaces",
        "method": "post",
        "operation_id": "add_runner_workspace_folder_route_api_v1_runners_workspaces_post",
        "request_json": {"path": str(_REPO_ROOT), "name": "Contract Roundtrip Workspace", "read_only": False},
        "expected_status": 201,
    },
    {
        # The remove route needs a real allowlisted folder id in the fresh
        # write_org; the live harness seeds one through the real add route
        # (and removes only that entry, never the folder).
        "path": "/api/v1/runners/workspaces/{folder_id}",
        "method": "delete",
        "operation_id": "remove_runner_workspace_folder_route_api_v1_runners_workspaces__folder_id__delete",
    },
    {
        "path": "/api/v1/triggers/{trigger_id}/polling",
        "method": "patch",
        "operation_id": "update_polling_config_api_v1_triggers__trigger_id__polling_patch",
        "seed": "polling_trigger",
        "request_json": {"poll_interval_seconds": 120},
    },
    {
        "path": "/api/v1/triggers/{trigger_id}/ongoing",
        "method": "patch",
        "operation_id": "update_ongoing_config_api_v1_triggers__trigger_id__ongoing_patch",
        "seed": "ongoing_trigger",
        "request_json": {"scan_interval_seconds": 120},
    },
    {
        "path": "/api/v1/pipelines",
        "method": "get",
        "operation_id": "list_pipelines_endpoint_api_v1_pipelines_get",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/clone",
        "method": "post",
        "operation_id": "clone_pipeline_endpoint_api_v1_pipelines__pipeline_id__clone_post",
        "seed": "clone_pipeline",
        "request_json": {"name": "Contract Roundtrip Clone"},
        "expected_status": 201,
    },
    {
        "path": "/api/v1/workspaces",
        "method": "get",
        "operation_id": "list_workspaces_endpoint_api_v1_workspaces_get",
    },
    {
        "path": "/api/v1/workspaces",
        "method": "post",
        "operation_id": "create_workspace_endpoint_api_v1_workspaces_post",
        "request_json": {"name": "Contract Roundtrip Workspace"},
        "expected_status": 201,
    },
    {
        "path": "/api/v1/workspaces/{workspace_id}",
        "method": "get",
        "operation_id": "get_workspace_endpoint_api_v1_workspaces__workspace_id__get",
    },
    {
        "path": "/api/v1/workspaces/{workspace_id}",
        "method": "patch",
        "operation_id": "update_workspace_endpoint_api_v1_workspaces__workspace_id__patch",
        "request_json": {"description": "Updated by the contract round-trip"},
        "expected_status": 200,
    },
)

#: CONTRACT-ONLY samples: routes covered by the deterministic OpenAPI +
#: generated-frontend-type checks (against ``SAMPLE_PAYLOADS``) and NOT called
#: live. A live call would need seeded state (a collection + install, a lifecycle
#: map + journey) just to reach a 2xx, which a fixed-sample harness cannot do
#: without per-route fixtures. The ratchet still demands a case for a changed
#: handler, so these declare the route + a representative response payload; a
#: wire-shape drift still fails the deterministic checks below, which is the
#: defect class the ratchet exists for. An entry here is a round-trip CASE for
#: the ratchet and is NOT live coverage, so it declares no live-call key (see
#: ``test_the_two_sample_sets_are_not_conflated``).
CONTRACT_SAMPLED_ROUTES: tuple[dict[str, str], ...] = (
    {
        # FAR-3527 made ``get_agent_endpoint`` return the current-version
        # metadata (version no/status/digest/parent/harness and used_by_count).
        # The read needs an existing agent row, which the fixed-sample harness
        # cannot seed without a per-route fixture, so the wire shape is pinned
        # deterministically against ``AgentResponse``.
        "path": "/api/v1/agents/{agent_id}",
        "method": "get",
        "operation_id": "get_agent_endpoint_api_v1_agents__agent_id__get",
    },
    {
        "path": "/api/v1/onboarding/runner-preflight",
        "method": "post",
        "operation_id": "runner_preflight_api_v1_onboarding_runner_preflight_post",
    },
    {
        # FAR-3671 changed ``accept_invite``. A live call needs a freshly seeded
        # invitation and consumes it, so the wire shape is pinned
        # deterministically against ``AcceptInviteResponse``.
        "path": "/api/v1/auth/accept-invite",
        "method": "post",
        "operation_id": "accept_invite_api_v1_auth_accept_invite_post",
    },
    {
        # FAR-3671 swapped a permission literal for its constant in this
        # handler signature; system-admin only, pinned deterministically.
        "path": "/api/v1/admin/telemetry",
        "method": "get",
        "operation_id": "get_telemetry_status_api_v1_admin_telemetry_get",
    },
    {
        # FAR-3661 made ``get_runtime_config`` hydrate durable overrides from
        # the database. The route is system-admin only and the live harness
        # does not seed a system-admin principal, so pin the response shape
        # deterministically (item list + drift flag).
        "path": "/api/v1/admin/runtime-config",
        "method": "get",
        "operation_id": "get_runtime_config_api_v1_admin_runtime_config_get",
    },
    {
        # FAR-3661 made ``set_runtime_config_overrides`` persist durable
        # overrides before applying them in memory. System-admin only, pinned
        # deterministically alongside the read route.
        "path": "/api/v1/admin/runtime-config",
        "method": "put",
        "operation_id": "set_runtime_config_overrides_api_v1_admin_runtime_config_put",
    },
    {
        "path": "/api/v1/admin/telemetry",
        "method": "put",
        "operation_id": "set_telemetry_status_api_v1_admin_telemetry_put",
    },
    {
        "path": "/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock",
        "method": "get",
        "operation_id": "get_pipeline_snapshot_lock_api_v1_admin_pipelines__pipeline_id__snapshot_lock_get",
    },
    {
        "path": "/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock/release",
        "method": "post",
        "operation_id": "release_pipeline_snapshot_lock_api_v1_admin_pipelines__pipeline_id__snapshot_lock_release_post",
    },
    {
        "path": "/api/v1/onboarding/starter-pipeline",
        "method": "post",
        "operation_id": "create_starter_pipeline_api_v1_onboarding_starter_pipeline_post",
    },
    {
        "path": "/api/v1/onboarding/reference-stack/run",
        "method": "post",
        "operation_id": "run_reference_stack_endpoint_api_v1_onboarding_reference_stack_run_post",
    },
    {
        # FAR-3497 added ``pipeline_count`` to the model backend read responses.
        # The list route is only live-callable against an org with a seeded
        # backend and the detail route needs a real backend id, so pin both
        # wire shapes deterministically against ``ModelBackendResponse``.
        "path": "/api/v1/model-backends",
        "method": "get",
        "operation_id": "list_model_backends_endpoint_api_v1_model_backends_get",
    },
    {
        "path": "/api/v1/model-backends/{backend_id}",
        "method": "get",
        "operation_id": "get_model_backend_endpoint_api_v1_model_backends__backend_id__get",
    },
    {
        "path": "/api/v1/model-backends/{backend_id}/health-check",
        "method": "post",
        "operation_id": "recheck_model_backend_health_endpoint_api_v1_model_backends__backend_id__health_check_post",
    },
    {
        # FAR-3483 changed ``readiness`` (single-flight coalescing); FAR-3028
        # added its first-readiness boot-timing emit. A live call needs a
        # healthy Redis/worker/cron environment and answers 503 when any of them
        # is unavailable, which a DB-only fixed-sample harness cannot guarantee,
        # so the wire shape is pinned deterministically against
        # ``ReadinessResponse``.
        "path": "/healthz/ready",
        "method": "get",
        "operation_id": "readiness_healthz_ready_get",
    },
    {
        # FAR-3288 changed ``seed_examples`` (the legacy progress update was
        # retired). A live call needs a configured model backend, which the
        # fixed-sample harness does not seed, so the wire shape is pinned
        # deterministically against ``SeedExamplesResponse``.
        "path": "/api/v1/onboarding/seed-examples",
        "method": "post",
        "operation_id": "seed_examples_api_v1_onboarding_seed_examples_post",
    },
    {
        # FAR-3072 changed ``issue_license`` (the email now carries the derived
        # public key and renewal wording). A live call needs a system-admin
        # principal and a matching signing keypair, so the wire shape is pinned
        # deterministically against ``LicenseIssueResponse``.
        "path": "/api/v1/admin/license/issue",
        "method": "post",
        "operation_id": "issue_license_api_v1_admin_license_issue_post",
    },
    {
        "path": "/api/v1/api-keys/{key_id}",
        "method": "put",
        "operation_id": "update_api_key_endpoint_api_v1_api_keys__key_id__put",
    },
    {
        "path": "/api/v1/api-keys/{key_id}",
        "method": "delete",
        "operation_id": "revoke_api_key_endpoint_api_v1_api_keys__key_id__delete",
    },
    {
        # FAR-3418 added the privileged rotation permission to the status route.
        # A live call requires the system-admin permission setup, so pin its
        # response wire shape deterministically.
        "path": "/api/v1/admin/rotation/status",
        "method": "get",
        "operation_id": "rotation_status_api_v1_admin_rotation_status_get",
    },
    {
        "path": "/api/v1/lifecycle-maps/{lifecycle_map_id}/journeys/self-report",
        "method": "post",
        "operation_id": "self_report_journeys_endpoint_api_v1_lifecycle_maps__lifecycle_map_id__journeys_self_report_post",
    },
    {
        "path": "/api/v1/libraries/collections/{primitive_id}/install",
        "method": "post",
        "operation_id": "install_collection_endpoint_api_v1_libraries_collections__primitive_id__install_post",
    },
    {
        "path": "/api/v1/libraries/collections/{primitive_id}/uninstall",
        "method": "post",
        "operation_id": "uninstall_collection_endpoint_api_v1_libraries_collections__primitive_id__uninstall_post",
    },
    {
        "path": "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/upgrade",
        "method": "post",
        "operation_id": "upgrade_collection_endpoint_api_v1_libraries_collections__primitive_id__installs__install_id__upgrade_post",
    },
    {
        "path": "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/update",
        "method": "get",
        "operation_id": "get_collection_update_endpoint_api_v1_libraries_collections__primitive_id__installs__install_id__update_get",
    },
    {
        # FAR-2883 changed ``grant_collection_agents_endpoint`` (the install team
        # boundary) and ``install_collection_endpoint``'s 200/201 contract.
        "path": "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/grant",
        "method": "post",
        "operation_id": "grant_collection_agents_endpoint_api_v1_libraries_collections__primitive_id__installs__install_id__grant_post",
    },
    {
        # FAR-2883 added the N-bundle primitive; this is its production caller.
        "path": "/api/v1/libraries/collections/batch-install",
        "method": "post",
        "operation_id": "install_collection_batch_endpoint_api_v1_libraries_collections_batch_install_post",
    },
    {
        # FAR-2883 changed ``list_collection_installs_endpoint`` (the owner-team
        # visibility filter). The live case needs a seeded collection + install,
        # so the wire shape is pinned deterministically here.
        "path": "/api/v1/libraries/collections/{primitive_id}/installs",
        "method": "get",
        "operation_id": "list_collection_installs_endpoint_api_v1_libraries_collections__primitive_id__installs_get",
    },
    {
        # Same FAR-2883 filter on ``get_collection_install_endpoint`` (a 404 for
        # an out-of-team reader), same seeded-state limitation.
        "path": "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}",
        "method": "get",
        "operation_id": "get_collection_install_endpoint_api_v1_libraries_collections__primitive_id__installs__install_id__get",
    },
    # ``/api/v1/runs/{run_id}/rerun`` is a LIVE sample (``_RERUN_ROUTE_PATH`` in
    # ``SAMPLED_ROUTES``) after merging main, so it must not also appear here -
    # the two sample sets are disjoint
    # (``test_the_two_sample_sets_are_not_conflated``).
    {
        # FAR-3683 added the created_after time-window filter to the runs list.
        # The handler answers an inline mapping, so its list envelope wire shape
        # is pinned deterministically against the inline response type.
        "path": "/api/v1/runs",
        "method": "get",
        "operation_id": "list_runs_endpoint_api_v1_runs_get",
    },
    {
        "path": "/api/v1/runs",
        "method": "post",
        "operation_id": "trigger_run_api_v1_runs_post",
    },
    {
        "path": "/api/v1/triggers/{trigger_id}/test",
        "method": "post",
        "operation_id": "test_trigger_api_v1_triggers__trigger_id__test_post",
    },
    {
        "path": "/api/v1/triggers/{trigger_id}/slack",
        "method": "post",
        "operation_id": "receive_slack_event_api_v1_triggers__trigger_id__slack_post",
    },
    {
        "path": "/api/v1/triggers/{trigger_id}/webhook/replay/{event_id}",
        "method": "post",
        "operation_id": "replay_webhook_api_v1_triggers__trigger_id__webhook_replay__event_id__post",
    },
    {
        # FAR-2800 changed ``get_system_map_overview_endpoint`` (a 400 -> 422
        # on mutually exclusive revision_id/at). The live case needs a
        # published system map with a revision, which a fixed-sample harness
        # cannot seed without a per-route fixture, so its wire shape is pinned
        # deterministically here.
        "path": "/api/v1/system-maps/{map_id}/overview",
        "method": "get",
        "operation_id": "get_system_map_overview_endpoint_api_v1_system_maps__map_id__overview_get",
    },
    {
        "path": "/api/v1/pipelines",
        "method": "post",
        "operation_id": "create_pipeline_endpoint_api_v1_pipelines_post",
    },
    {
        # FAR-2888 added the shared terminal_verdict save gate that these node
        # conversions call. A live call needs a seeded pipeline + graph node, so
        # the wire shape is pinned deterministically against ``PipelineGraphResponse``.
        "path": "/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent",
        "method": "post",
        "operation_id": "convert_node_to_agent_endpoint_api_v1_pipelines__pipeline_id__nodes__node_id__convert_to_agent_post",
    },
    {
        # Same gate, same seeded-state limitation as ``convert-to-agent``.
        "path": "/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/revert-to-manual",
        "method": "post",
        "operation_id": "revert_node_to_manual_endpoint_api_v1_pipelines__pipeline_id__nodes__node_id__revert_to_manual_post",
    },
    {
        # ADR 070 §4 changed both evidence reads (the parent-run boundary).
        # Deterministic-only: the list is a seeded run's evidence and the GET
        # names a row id, so a fixed sample validates the wire shape without a
        # live per-route fixture.
        "path": "/api/v1/evidence",
        "method": "get",
        "operation_id": "list_evidence_endpoint_api_v1_evidence_get",
    },
    {
        "path": "/api/v1/evidence/{evidence_id}",
        "method": "get",
        "operation_id": "get_evidence_endpoint_api_v1_evidence__evidence_id__get",
    },
    # ``/api/v1/runs/{run_id}`` is a LIVE sample (``SAMPLED_ROUTES``) after
    # merging main, so it must not also appear here - the two sample sets are
    # disjoint (``test_the_two_sample_sets_are_not_conflated``). Its wire shape
    # (``capability_deltas`` + FAR-3413's ``binding_snapshot``) is pinned by the
    # shared ``SAMPLE_PAYLOADS`` entry, which is validated for both sample sets.
    {
        # ADR 070 §4 changed this route (the check results are a run child
        # reached by the run id).
        "path": "/api/v1/runs/{run_id}/checks",
        "method": "get",
        "operation_id": "list_run_checks_api_v1_runs__run_id__checks_get",
    },
    {
        # The credential-scrubbing fix changed ``get_run_logs`` (the retained
        # workspace tail is now masked at the response boundary). A live call
        # needs a seeded run plus a retained tail on its markers/telemetry, which
        # a fixed-sample harness cannot seed without a per-route fixture, so the
        # wire shape is pinned deterministically against ``RunLogsResponse``.
        "path": "/api/v1/runs/{run_id}/logs",
        "method": "get",
        "operation_id": "get_run_logs_api_v1_runs__run_id__logs_get",
    },
    {
        # FAR-3134 changed ``get_run_events`` to read the durable run-event log
        # (a run child reached by the run id) instead of an in-process ring
        # buffer. A live call needs a seeded run whose events survive in
        # ``run_events``, which a fixed-sample harness cannot seed without a
        # per-route fixture, so the wire shape is pinned deterministically
        # against ``RunEventsResponse``.
        "path": "/api/v1/runs/{run_id}/events",
        "method": "get",
        "operation_id": "get_run_events_api_v1_runs__run_id__events_get",
    },
    {
        # Workspace lifecycle events require a seeded run and audit-event rows,
        # so pin the response wire shape deterministically.
        "path": "/api/v1/runs/{run_id}/workspace-events",
        "method": "get",
        "operation_id": "get_run_workspace_events_api_v1_runs__run_id__workspace_events_get",
    },
    {
        "path": "/api/v1/libraries/{primitive_id}/adapt",
        "method": "post",
        "operation_id": "copy_to_adapt_endpoint_api_v1_libraries__primitive_id__adapt_post",
    },
    {
        "path": "/api/v1/registry/primitives/{slug}/download",
        "method": "post",
        "operation_id": "download_registry_primitive_endpoint_api_v1_registry_primitives__slug__download_post",
    },
    {
        # The payload-mismatch fix changed ``publish_primitive_v2`` to sign and
        # checksum the versioned canonical payload. A live call writes to the
        # process-global in-memory registry and needs a valid Ed25519 signature,
        # so pin its response wire shape deterministically against
        # ``PublishResponseV2``.
        "path": "/api/v1/registry/publish",
        "method": "post",
        "operation_id": "publish_primitive_v2_api_v1_registry_publish_post",
    },
    {
        # The same fix changed ``verify_registry_primitive_v2`` to rebuild the
        # versioned canonical payload for both the PEM and hex key paths. A live
        # call needs an authenticated principal (``registry.pull``), so pin the
        # response wire shape deterministically against ``VerifyResponseV2``.
        "path": "/api/v1/registry/verify/{slug}",
        "method": "get",
        "operation_id": "verify_registry_primitive_v2_api_v1_registry_verify__slug__get",
    },
    {
        # FAR-2960 added the tracker event intake route. A live call needs a
        # seeded trigger with a provider secret and a signed body, so the wire
        # shape is pinned deterministically against ``TrackerIntakeResponse``.
        "path": "/api/v1/triggers/{trigger_id}/tracker/{provider}",
        "method": "post",
        "operation_id": "receive_tracker_event_api_v1_triggers__trigger_id__tracker__provider__post",
        "status": "202",
    },
    {
        # The hostile-node-id fix changed ``upload_zip_and_analyse_endpoint``
        # (the decompressed-size cap now maps a bad archive to 400). A live call
        # needs a real multipart collection-archive upload plus seeded org state, so the
        # response wire shape is pinned deterministically against
        # ``ImportBundleResponse``.
        "path": "/api/v1/libraries/import/upload-zip",
        "method": "post",
        "operation_id": "upload_zip_and_analyse_endpoint_api_v1_libraries_import_upload_zip_post",
    },
    {
        # FAR-3531 changed ``confirm_import_endpoint`` (secret-use actor and
        # PermissionDenied arm). A live call needs a real bundle plus seeded
        # org state to confirm, so its response wire shape is pinned
        # deterministically here.
        "path": "/api/v1/libraries/import/confirm",
        "method": "post",
        "operation_id": "confirm_import_endpoint_api_v1_libraries_import_confirm_post",
    },
    {
        # FAR-2938 added the triage fallback-rate read. A live call needs a
        # seeded run carrying a terminal ``triage`` record, which a fixed-sample
        # harness cannot seed without a per-route fixture, so the response wire
        # shape is pinned deterministically against ``TriageFallbackRateResponse``.
        "path": "/api/v1/analytics/triage-fallback-rate",
        "method": "get",
        "operation_id": "analytics_triage_fallback_rate_api_v1_analytics_triage_fallback_rate_get",
    },
    {
        # FAR-366 changed ``update_policy_gate`` (the PUT extracted into small
        # helpers). A live call needs a seeded check plus its live gate and an
        # advisory-lock-capable session, which a fixed-sample harness cannot
        # seed without a per-route fixture, so the response wire shape is pinned
        # deterministically against ``PolicyGateResponse``.
        "path": "/api/v1/checks/{check_id}/policy-gate",
        "method": "put",
        "operation_id": "update_policy_gate_api_v1_checks__check_id__policy_gate_put",
    },
    {
        # FAR-2924 added the provenance-graded activity report read. Its handler
        # returns ``ActivityReportResponse`` (a named response model), so the
        # generated type is validated deterministically here. Its live
        # counterpart is the schedule POST below.
        "path": "/api/v1/activity-reports",
        "method": "get",
        "operation_id": "get_activity_report_api_v1_activity_reports_get",
    },
    {
        # The decrypt-failure fail-closed change (no unsigned webhook on a bad
        # secret) altered ``test_webhook``. A live call needs a seeded
        # notification endpoint, which a fixed-sample harness cannot seed
        # without a per-route fixture, so the response wire shape is pinned
        # deterministically against ``TestResult``.
        "path": "/api/v1/admin/notifications/{webhook_id}/test",
        "method": "post",
        "operation_id": "test_webhook_api_v1_admin_notifications__webhook_id__test_post",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/snapshots/by-version/{snapshot_version}",
        "method": "get",
        "operation_id": "get_snapshot_by_version_endpoint_api_v1_pipelines__pipeline_id__snapshots_by_version__snapshot_version__get",
    },
    {
        # FAR-3512 re-validated the environment-profile binding on pipeline and
        # composite writes. These routes need seeded rows, so their wire shapes
        # are pinned deterministically against the named response models.
        "path": "/api/v1/pipelines/{pipeline_id}",
        "method": "patch",
        "operation_id": "update_pipeline_endpoint_api_v1_pipelines__pipeline_id__patch",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/graph",
        "method": "put",
        "operation_id": "replace_pipeline_graph_endpoint_api_v1_pipelines__pipeline_id__graph_put",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/graph/nodes/{node_id}",
        "method": "patch",
        "operation_id": "patch_pipeline_graph_node_endpoint_api_v1_pipelines__pipeline_id__graph_nodes__node_id__patch",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/save-as-composite",
        "method": "post",
        "operation_id": "save_as_composite_endpoint_api_v1_pipelines__pipeline_id__save_as_composite_post",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/snapshots",
        "method": "post",
        "operation_id": "save_edit_snapshot_endpoint_api_v1_pipelines__pipeline_id__snapshots_post",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot_id}/rollback",
        "method": "post",
        "operation_id": "rollback_snapshot_endpoint_api_v1_pipelines__pipeline_id__snapshots__snapshot_id__rollback_post",
    },
    {
        "path": "/api/v1/composite-templates",
        "method": "post",
        "operation_id": "create_composite_template_endpoint_api_v1_composite_templates_post",
    },
    {
        "path": "/api/v1/composite-templates/{template_id}/editor",
        "method": "put",
        "operation_id": "save_composite_editor_endpoint_api_v1_composite_templates__template_id__editor_put",
    },
    {
        "path": "/api/v1/composite-templates/{template_id}/publish",
        "method": "post",
        "operation_id": "publish_composite_endpoint_api_v1_composite_templates__template_id__publish_post",
    },
    {
        "path": "/api/v1/composite-templates/{template_id}/restore",
        "method": "post",
        "operation_id": "restore_composite_template_endpoint_api_v1_composite_templates__template_id__restore_post",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/restore",
        "method": "post",
        "operation_id": "restore_pipeline_endpoint_api_v1_pipelines__pipeline_id__restore_post",
    },
    {
        # The reveal handler changed (the audit trail plus the ADR 070 §5 team
        # boundary). A live call needs a seeded connector with an encrypted
        # field and a working Redis, which a fixed-sample harness cannot seed
        # without a per-route fixture, so the response wire shape is pinned
        # deterministically against ``RevealResponse``.
        "path": "/api/v1/admin/sensitive/reveal",
        "method": "post",
        "operation_id": "reveal_sensitive_value_api_v1_admin_sensitive_reveal_post",
    },
    # FAR-3009 bounded ``offset`` on these seven list reads (the ``le=MAX_PAGE``
    # query guard). A live call needs seeded error/analytics rows and a matching
    # principal, which a fixed-sample harness cannot seed without a per-route
    # fixture, so each route's success wire shape is pinned deterministically
    # against its named response model.
    {
        "path": "/api/v1/admin/search",
        "method": "get",
        "operation_id": "global_search_api_v1_admin_search_get",
    },
    {
        "path": "/api/v1/analytics/export",
        "method": "get",
        "operation_id": "analytics_export_api_v1_analytics_export_get",
    },
    {
        "path": "/api/v1/errors",
        "method": "get",
        "operation_id": "list_error_groups_api_v1_errors_get",
    },
    {
        "path": "/api/v1/errors/instance",
        "method": "get",
        "operation_id": "list_instance_error_groups_api_v1_errors_instance_get",
    },
    {
        "path": "/api/v1/errors/instance/{error_id}",
        "method": "get",
        "operation_id": "get_instance_error_group_detail_api_v1_errors_instance__error_id__get",
    },
    {
        "path": "/api/v1/errors/instance/{error_id}/events",
        "method": "get",
        "operation_id": "list_instance_error_events_api_v1_errors_instance__error_id__events_get",
    },
    {
        "path": "/api/v1/errors/notification-rules",
        "method": "get",
        "operation_id": "list_notification_rules_api_v1_errors_notification_rules_get",
    },
    {
        "path": "/api/v1/errors/{error_id}/events",
        "method": "get",
        "operation_id": "list_error_events_api_v1_errors__error_id__events_get",
    },
    # FAR-3009 bounded the last caller-controlled ``offset`` on
    # ``GET /admin/run-retention/candidates``; the handler change demands a case.
    # A live call needs seeded run rows, so pin the success wire shape against
    # the named response model deterministically.
    {
        "path": "/api/v1/admin/run-retention/candidates",
        "method": "get",
        "operation_id": "candidates_api_v1_admin_run_retention_candidates_get",
    },
    # FAR-2993 gated the /me/assistant surface behind the assistant flag by
    # adding ``require_feature("assistant")`` to each handler, which changes them.
    # The routes still declare their success bodies (a plan that enables the
    # feature serves them), and a live call needs the per-user rows a fixed
    # sample cannot seed, so pin each success wire shape deterministically. The
    # 204 delete has no body and is a shaped ``empty`` sample instead.
    {
        "path": "/api/v1/me/assistant/skills",
        "method": "get",
        "operation_id": "list_user_skills_api_v1_me_assistant_skills_get",
    },
    {
        "path": "/api/v1/me/assistant/skills",
        "method": "post",
        "operation_id": "create_user_skill_api_v1_me_assistant_skills_post",
    },
    {
        "path": "/api/v1/me/assistant/skills/{skill_id}",
        "method": "put",
        "operation_id": "update_user_skill_api_v1_me_assistant_skills__skill_id__put",
    },
    {
        "path": "/api/v1/me/assistant/context-sources",
        "method": "get",
        "operation_id": "get_user_context_sources_api_v1_me_assistant_context_sources_get",
    },
    {
        "path": "/api/v1/me/assistant/context-sources",
        "method": "delete",
        "operation_id": "reset_user_context_sources_api_v1_me_assistant_context_sources_delete",
    },
    {
        "path": "/api/v1/me/assistant/context-sources/{source_key}",
        "method": "put",
        "operation_id": "set_user_context_source_api_v1_me_assistant_context_sources__source_key__put",
    },
    {
        # FAR-3443 added the system model backend binding to the assistant
        # configuration. A live call needs a system-admin principal and seeded
        # org config, so the success wire shape is pinned deterministically
        # against ``AssistantConfigResponse``.
        "path": "/api/v1/admin/assistant/config",
        "method": "get",
        "operation_id": "get_assistant_config_api_v1_admin_assistant_config_get",
    },
    {
        # Same FAR-3443 binding on the admin config write route.
        "path": "/api/v1/admin/assistant/config",
        "method": "put",
        "operation_id": "update_assistant_config_api_v1_admin_assistant_config_put",
    },
    {
        # FAR-3443 added the system-wide assistant capability tier policy.
        "path": "/api/v1/admin/feature-flags/assistant-capability",
        "method": "get",
        "operation_id": "get_assistant_capability_api_v1_admin_feature_flags_assistant_capability_get",
    },
    {
        # Same FAR-3443 policy on the write route.
        "path": "/api/v1/admin/feature-flags/assistant-capability",
        "method": "put",
        "operation_id": "set_assistant_capability_api_v1_admin_feature_flags_assistant_capability_put",
    },
    {
        # FAR-3443 added the client-facing effective capability read.
        "path": "/api/v1/me/assistant/capabilities",
        "method": "get",
        "operation_id": "get_assistant_capabilities_api_v1_me_assistant_capabilities_get",
    },
    {
        # FAR-3443 resolved the capability tier inside ``stream_chat`` and
        # FAR-3440 removed the UI navigation tooling and the
        # ``exclude_navigation_tools`` request flag. A live call needs a seeded
        # owned session and the fake stream model, so the response is pinned
        # deterministically here.
        "path": "/api/v1/assistant/sessions/{session_id}/stream",
        "method": "post",
        "operation_id": "stream_chat_api_v1_assistant_sessions__session_id__stream_post",
    },
    {
        # FAR-3038 added the first-run setup status read. It is DB-backed (the
        # answer depends on whether a human account exists), so a live call is
        # not deterministic in a shared integration database. Its success wire
        # shape is pinned deterministically here.
        "path": "/api/v1/setup/status",
        "method": "get",
        "operation_id": "setup_status_api_v1_setup_status_get",
    },
    {
        # FAR-3038 added first-admin creation. It is a one-shot route: a live
        # call would consume the install's setup slot, so it is deliberately
        # not called live. Its 201 response body is pinned deterministically
        # here. (This is not a REFUSAL sample: the route does declare a 201
        # success body, which that allowlist requires routes not to have.)
        "path": "/api/v1/setup/admin",
        "method": "post",
        "operation_id": "create_first_admin_api_v1_setup_admin_post",
    },
    {
        # The FERNET_KEY canonicalisation fix changed ``rotate_key`` (the key
        # shape is now validated synchronously and the canonical form forwarded
        # to the background rotation). A live call would start a real cross-org
        # re-encryption and needs the provisioning system role plus Redis, so
        # the response wire shape is pinned deterministically against
        # ``RotateKeyResponse``.
        "path": "/api/v1/admin/rotation/rotate-key",
        "method": "post",
        "operation_id": "rotate_key_api_v1_admin_rotation_rotate_key_post",
        "status": "202",
    },
    {
        # FAR-3073 changed ``admin_set_org_license`` (an org-mismatched key is now
        # refused with 422 ``org_mismatch`` instead of being stored silently). A
        # live call needs a real Ed25519-signed key and an existing org, so the
        # success wire shape is pinned deterministically against
        # ``OrgLicenseResponse``.
        "path": "/api/v1/admin/orgs/{org_id}/license",
        "method": "put",
        "operation_id": "admin_set_org_license_api_v1_admin_orgs__org_id__license_put",
    },
    {
        # FAR-3056 changed ``create_agent_endpoint`` (``template_id`` is now a
        # validated UUID FK instead of a silently-nulled string). A live call
        # needs seeded input/output schemas and a model backend, which a
        # fixed-sample harness cannot seed without a per-route fixture, so the
        # success (201) wire shape is pinned deterministically against
        # ``AgentResponse``.
        "path": "/api/v1/agents",
        "method": "post",
        "operation_id": "create_agent_endpoint_api_v1_agents_post",
        "status": "201",
    },
    {
        "path": "/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}",
        "method": "post",
        "operation_id": "add_catalogue_agent_to_pipeline_endpoint_api_v1_pipelines__pipeline_id__catalogue_agents__identifier__post",
        "status": "201",
    },
    {
        # FAR-3152 changed ``submit_manual_output`` (the run-scoped
        # ``hitl.gate_decided`` evidence). A live call needs a seeded run paused
        # at a claimed manual node plus a working resume executor, which a
        # fixed-sample harness cannot seed without a per-route fixture, so the
        # inline ``{status, run_id}`` success wire shape is pinned
        # deterministically here.
        "path": "/api/v1/runs/{run_id}/manual/{review_id}/submit",
        "method": "post",
        "operation_id": "submit_manual_output_api_v1_runs__run_id__manual__review_id__submit_post",
    },
    # FAR-3177 retired the inline admin/operator checks onto the central
    # ``assert_org_role`` comparator. That changed every admin.py route
    # handler, so the ratchet requires a deterministic round-trip case for
    # each (wire shapes are unchanged; these pin the existing contract).
    {
        "path": "/api/v1/admin/billing/overview",
        "method": "get",
        "operation_id": "admin_billing_overview_api_v1_admin_billing_overview_get",
    },
    {
        "path": "/api/v1/admin/dashboard/summary",
        "method": "get",
        "operation_id": "admin_dashboard_summary_api_v1_admin_dashboard_summary_get",
    },
    {
        "path": "/api/v1/admin/checks/dashboard",
        "method": "get",
        "operation_id": "check_dashboard_api_v1_admin_checks_dashboard_get",
    },
    {
        "path": "/api/v1/admin/checks/okr-progress/{suite_id}",
        "method": "get",
        "operation_id": "okr_progress_api_v1_admin_checks_okr_progress__suite_id__get",
    },
    {
        "path": "/api/v1/admin/checks/regressions",
        "method": "get",
        "operation_id": "check_regressions_api_v1_admin_checks_regressions_get",
    },
    {
        "path": "/api/v1/admin/hitl/overdue",
        "method": "get",
        "operation_id": "admin_overdue_hitl_claims_api_v1_admin_hitl_overdue_get",
    },
    {
        "path": "/api/v1/admin/org",
        "method": "get",
        "operation_id": "admin_get_org_api_v1_admin_org_get",
    },
    {
        "path": "/api/v1/admin/publishers",
        "method": "get",
        "operation_id": "admin_list_publishers_api_v1_admin_publishers_get",
    },
    {
        "path": "/api/v1/admin/runs/retention",
        "method": "get",
        "operation_id": "admin_get_retention_api_v1_admin_runs_retention_get",
    },
    {
        "path": "/api/v1/admin/runs/storage",
        "method": "get",
        "operation_id": "admin_get_storage_api_v1_admin_runs_storage_get",
    },
    {
        "path": "/api/v1/admin/teams",
        "method": "get",
        "operation_id": "admin_list_teams_api_v1_admin_teams_get",
    },
    {
        "path": "/api/v1/admin/users",
        "method": "get",
        "operation_id": "admin_list_users_api_v1_admin_users_get",
    },
    {
        "path": "/api/v1/admin/users/invitations",
        "method": "get",
        "operation_id": "admin_list_invitations_api_v1_admin_users_invitations_get",
    },
    {
        "path": "/api/v1/admin/org/regenerate-api-key",
        "method": "post",
        "operation_id": "admin_regenerate_api_key_api_v1_admin_org_regenerate_api_key_post",
    },
    {
        "path": "/api/v1/admin/publishers",
        "method": "post",
        "operation_id": "admin_create_publisher_api_v1_admin_publishers_post",
    },
    {
        "path": "/api/v1/admin/purge",
        "method": "post",
        "operation_id": "admin_manual_purge_api_v1_admin_purge_post",
    },
    {
        "path": "/api/v1/admin/purge/runs",
        "method": "post",
        "operation_id": "admin_retention_purge_runs_api_v1_admin_purge_runs_post",
    },
    {
        "path": "/api/v1/admin/runs/purge",
        "method": "post",
        "operation_id": "admin_purge_stale_runs_api_v1_admin_runs_purge_post",
    },
    {
        "path": "/api/v1/admin/teams",
        "method": "post",
        "operation_id": "admin_create_team_api_v1_admin_teams_post",
    },
    {
        "path": "/api/v1/admin/teams/{team_id}/reassign-all",
        "method": "post",
        "operation_id": "admin_reassign_all_team_resources_api_v1_admin_teams__team_id__reassign_all_post",
    },
    {
        "path": "/api/v1/admin/users",
        "method": "post",
        "operation_id": "admin_create_user_api_v1_admin_users_post",
    },
    {
        "path": "/api/v1/admin/users/invite",
        "method": "post",
        "operation_id": "admin_invite_user_api_v1_admin_users_invite_post",
    },
    {
        "path": "/api/v1/admin/users/{user_id}/deactivate",
        "method": "post",
        "operation_id": "admin_deactivate_user_api_v1_admin_users__user_id__deactivate_post",
    },
    {
        "path": "/api/v1/admin/users/{user_id}/reactivate",
        "method": "post",
        "operation_id": "admin_reactivate_user_api_v1_admin_users__user_id__reactivate_post",
    },
    {
        "path": "/api/v1/admin/users/{user_id}/reset-password",
        "method": "post",
        "operation_id": "admin_reset_password_api_v1_admin_users__user_id__reset_password_post",
    },
    {
        "path": "/api/v1/admin/org",
        "method": "put",
        "operation_id": "admin_update_org_api_v1_admin_org_put",
    },
    {
        "path": "/api/v1/admin/publishers/{publisher_id}",
        "method": "put",
        "operation_id": "admin_update_publisher_api_v1_admin_publishers__publisher_id__put",
    },
    {
        "path": "/api/v1/admin/runs/retention",
        "method": "put",
        "operation_id": "admin_update_retention_api_v1_admin_runs_retention_put",
    },
    {
        "path": "/api/v1/admin/teams/{team_id}",
        "method": "put",
        "operation_id": "admin_update_team_api_v1_admin_teams__team_id__put",
    },
    {
        "path": "/api/v1/admin/users/{user_id}",
        "method": "put",
        "operation_id": "admin_update_user_api_v1_admin_users__user_id__put",
    },
    {
        "path": "/api/v1/admin/users/{user_id}/system-admin",
        "method": "put",
        "operation_id": "admin_update_system_admin_api_v1_admin_users__user_id__system_admin_put",
    },
    {
        # FAR-3137 added the opt-in version-notification admin surface. Every
        # route is system-admin gated and reads/writes persisted ``system_config``
        # plus optionally fetches/verifies a signed manifest over the network, so
        # a live call needs seeded config and a running service. The wire shape
        # of the shared ``UpdateCheckStatusPayload`` is pinned deterministically
        # against ``SAMPLE_PAYLOADS`` instead.
        "path": "/api/v1/admin/update-check",
        "method": "get",
        "operation_id": "get_update_check_status_api_v1_admin_update_check_get",
    },
    {
        # Same FAR-3137 surface; PUT config writes then reads the status payload.
        "path": "/api/v1/admin/update-check/config",
        "method": "put",
        "operation_id": "set_update_check_config_api_v1_admin_update_check_config_put",
    },
    {
        # Same FAR-3137 surface; POST run fetches+verifies a feed (network) and
        # returns the status payload.
        "path": "/api/v1/admin/update-check/run",
        "method": "post",
        "operation_id": "run_update_check_api_v1_admin_update_check_run_post",
    },
    {
        # Same FAR-3137 surface; POST import verifies a multipart manifest+signature
        # upload and returns the status payload.
        "path": "/api/v1/admin/update-check/import",
        "method": "post",
        "operation_id": "import_update_check_manifest_api_v1_admin_update_check_import_post",
    },
    {
        # FAR-3149 changed ``set_deployment_drain`` (a drain RELEASE now nudges
        # the dispatcher reconcile after the write commits). A live call needs
        # the deploy-drain bearer token env var and a real system-config write
        # plus Redis, which a fixed-sample harness cannot provide, so the inline
        # ``{active}`` success wire shape is pinned deterministically here.
        "path": "/api/v1/deployment/drain",
        "method": "post",
        "operation_id": "set_deployment_drain_api_v1_deployment_drain_post",
    },
    # FAR-3177 retired the last grandfathered inline admin gate
    # (service_accounts.py) onto the central ``assert_org_role`` comparator. That
    # changed every service-account lifecycle handler, so the ratchet requires a
    # round-trip case for each. These routes are admin-only and need a seeded
    # service principal (and its revoked keys for decommission), which a
    # fixed-sample harness cannot seed without a per-route fixture, so each
    # success wire shape is pinned deterministically against its named model.
    {
        "path": "/api/v1/service-accounts",
        "method": "get",
        "operation_id": "list_service_accounts_endpoint_api_v1_service_accounts_get",
    },
    {
        "path": "/api/v1/service-accounts/{service_account_id}",
        "method": "get",
        "operation_id": "get_service_account_endpoint_api_v1_service_accounts__service_account_id__get",
    },
    {
        "path": "/api/v1/service-accounts/{service_account_id}",
        "method": "patch",
        "operation_id": "update_service_account_endpoint_api_v1_service_accounts__service_account_id__patch",
    },
    {
        "path": "/api/v1/service-accounts",
        "method": "post",
        "operation_id": "create_service_account_endpoint_api_v1_service_accounts_post",
    },
    {
        "path": "/api/v1/service-accounts/{service_account_id}/decommission",
        "method": "post",
        "operation_id": "decommission_service_account_endpoint_api_v1_service_accounts__service_account_id__decommission_post",
    },
    {
        "path": "/api/v1/service-accounts/{service_account_id}/keys",
        "method": "post",
        "operation_id": "create_service_account_key_endpoint_api_v1_service_accounts__service_account_id__keys_post",
    },
    # FAR-3311/FAR-3312 routed the org feature-flag governance surface, the
    # system-admin feature-flag readers and the ``/api/v1/plan`` bootstrap
    # through the ONE shared flag resolver, so the effective state (and its
    # ``source``) is composed once instead of per caller. A live call needs a
    # seeded admin principal plus a persisted org ``feature_overrides`` map (and
    # an instance system override to prove the composition, plus the caller's
    # resolved plan context for ``/plan``), which a fixed-sample harness cannot
    # seed without a per-route fixture, so each success wire shape is pinned
    # deterministically here against its named model.
    {
        "path": "/api/v1/admin/org/feature-flags",
        "method": "get",
        "operation_id": "list_org_feature_flags_api_v1_admin_org_feature_flags_get",
    },
    {
        "path": "/api/v1/admin/org/feature-flags/{flag_name}",
        "method": "put",
        "operation_id": "set_org_feature_flag_api_v1_admin_org_feature_flags__flag_name__put",
    },
    {
        "path": "/api/v1/admin/org/feature-flags/{flag_name}",
        "method": "delete",
        "operation_id": "clear_org_feature_flag_api_v1_admin_org_feature_flags__flag_name__delete",
    },
    {
        "path": "/api/v1/admin/feature-flags",
        "method": "get",
        "operation_id": "list_feature_flags_api_v1_admin_feature_flags_get",
    },
    {
        "path": "/api/v1/admin/feature-flags/{flag_name}",
        "method": "get",
        "operation_id": "get_feature_flag_api_v1_admin_feature_flags__flag_name__get",
    },
    {
        # FAR-3345 changed both org-override handlers (three-position write and
        # the canonical position read). They serve an inline ``dict[str, Any]``
        # body, so pin the wire shape purely deterministically here.
        "path": "/api/v1/admin/feature-flags/{flag_name}/org-override",
        "method": "get",
        "operation_id": "get_org_flag_override_api_v1_admin_feature_flags__flag_name__org_override_get",
    },
    {
        "path": "/api/v1/admin/feature-flags/{flag_name}/org-override",
        "method": "put",
        "operation_id": "set_org_flag_override_api_v1_admin_feature_flags__flag_name__org_override_put",
    },
    {
        # FAR-3341 changed ``get_org_mcp_authority`` to compose the flag through
        # the single resolver. Its response shape is deterministic
        # (``McpAuthorityResponse``), so pin it here against the named model.
        "path": "/api/v1/admin/org/mcp-human-linked-hitl-authority",
        "method": "get",
        "operation_id": "get_org_mcp_authority_api_v1_admin_org_mcp_human_linked_hitl_authority_get",
    },
    {
        # FAR-3341 changed ``set_org_mcp_authority`` to resolve the PUT response
        # through the single resolver. Its response shape is deterministic
        # (``McpAuthorityResponse``), so pin it here against the named model.
        "path": "/api/v1/admin/org/mcp-human-linked-hitl-authority",
        "method": "put",
        "operation_id": "set_org_mcp_authority_api_v1_admin_org_mcp_human_linked_hitl_authority_put",
    },
    {
        "path": "/api/v1/plan",
        "method": "get",
        "operation_id": "plan_bootstrap_api_v1_plan_get",
    },
    # The check rename sweep (FAR-3306/FAR-3307) changed these handlers
    # (renamed modules, identifiers and route paths), so the ratchet requires a
    # deterministic round-trip case for each. They are contract-only samples:
    # the wire shapes are pinned against ``SAMPLE_PAYLOADS`` and the generated
    # frontend type.
    {"path": "/api/v1/agents/{agent_id}/prompts", "method": "get", "operation_id": "list_prompt_versions_api_v1_agents__agent_id__prompts_get"},
    {"path": "/api/v1/agents/{agent_id}/prompts/{version}", "method": "get", "operation_id": "get_prompt_version_endpoint_api_v1_agents__agent_id__prompts__version__get"},
    {"path": "/api/v1/check-coverage-gap", "method": "get", "operation_id": "check_coverage_gap_api_v1_check_coverage_gap_get"},
    {"path": "/api/v1/check-datasets", "method": "get", "operation_id": "list_check_datasets_api_v1_check_datasets_get"},
    {"path": "/api/v1/check-datasets/{dataset_id}", "method": "get", "operation_id": "get_check_dataset_api_v1_check_datasets__dataset_id__get"},
    {"path": "/api/v1/check-suites", "method": "get", "operation_id": "list_check_suites_api_v1_check_suites_get"},
    {"path": "/api/v1/check-suites/{suite_id}", "method": "get", "operation_id": "get_check_suite_api_v1_check_suites__suite_id__get"},
    {"path": "/api/v1/checks", "method": "get", "operation_id": "list_check_definitions_api_v1_checks_get"},
    {"path": "/api/v1/checks/coverage", "method": "get", "operation_id": "check_coverage_api_v1_checks_coverage_get"},
    {"path": "/api/v1/checks/findings/{finding_id}", "method": "get", "operation_id": "get_finding_api_v1_checks_findings__finding_id__get"},
    {"path": "/api/v1/checks/leaderboard", "method": "get", "operation_id": "check_leaderboard_api_v1_checks_leaderboard_get"},
    {"path": "/api/v1/checks/{check_id}", "method": "get", "operation_id": "get_check_definition_api_v1_checks__check_id__get"},
    {"path": "/api/v1/checks/{check_id}/acceptance-rate", "method": "get", "operation_id": "get_acceptance_rate_api_v1_checks__check_id__acceptance_rate_get"},
    {"path": "/api/v1/checks/{check_id}/mute-policy", "method": "get", "operation_id": "get_mute_policy_api_v1_checks__check_id__mute_policy_get"},
    {"path": "/api/v1/checks/{check_id}/policy-gate", "method": "get", "operation_id": "get_policy_gate_api_v1_checks__check_id__policy_gate_get"},
    {"path": "/api/v1/checks/{check_id}/timeseries", "method": "get", "operation_id": "check_timeseries_api_v1_checks__check_id__timeseries_get"},
    {"path": "/api/v1/compliance/evidence-index", "method": "get", "operation_id": "get_evidence_index_endpoint_api_v1_compliance_evidence_index_get"},
    {"path": "/api/v1/dashboard/summary", "method": "get", "operation_id": "dashboard_summary_api_v1_dashboard_summary_get"},
    {"path": "/api/v1/dashboard/trends", "method": "get", "operation_id": "dashboard_trends_api_v1_dashboard_trends_get"},
    {"path": "/api/v1/feedback/proposals", "method": "get", "operation_id": "list_check_proposals_api_v1_feedback_proposals_get"},
    {"path": "/api/v1/guardrails/config", "method": "get", "operation_id": "get_guardrail_config_api_v1_guardrails_config_get"},
    {"path": "/api/v1/guardrails/config/drift", "method": "get", "operation_id": "get_guardrail_drift_api_v1_guardrails_config_drift_get"},
    {"path": "/api/v1/variant-groups/batches/{batch_id}/compare", "method": "get", "operation_id": "batch_compare_api_v1_variant_groups_batches__batch_id__compare_get"},
    {"path": "/api/v1/agents/{agent_id}", "method": "patch", "operation_id": "update_agent_endpoint_api_v1_agents__agent_id__patch"},
    {"path": "/api/v1/check-datasets/{dataset_id}", "method": "patch", "operation_id": "update_check_dataset_api_v1_check_datasets__dataset_id__patch"},
    {"path": "/api/v1/check-suites/{suite_id}", "method": "patch", "operation_id": "update_check_suite_api_v1_check_suites__suite_id__patch"},
    {"path": "/api/v1/checks/{check_id}/mute-policy", "method": "patch", "operation_id": "update_mute_policy_api_v1_checks__check_id__mute_policy_patch"},
    {"path": "/api/v1/checks/{check_id}/policy-gate/toggle", "method": "patch", "operation_id": "toggle_policy_gate_api_v1_checks__check_id__policy_gate_toggle_patch"},
    {"path": "/api/v1/agents/{agent_id}/prompts/{version}/apply", "method": "post", "operation_id": "apply_optimized_prompt_api_v1_agents__agent_id__prompts__version__apply_post"},
    {"path": "/api/v1/agents/{agent_id}/prompts/rollback/{version}", "method": "put", "operation_id": "rollback_prompt_api_v1_agents__agent_id__prompts_rollback__version__put"},
    {"path": "/api/v1/agents/{agent_id}/prompts/{version}/optimize", "method": "post", "operation_id": "optimize_prompt_api_v1_agents__agent_id__prompts__version__optimize_post"},
    {"path": "/api/v1/check-datasets", "method": "post", "operation_id": "create_check_dataset_api_v1_check_datasets_post"},
    {"path": "/api/v1/check-suites", "method": "post", "operation_id": "create_check_suite_api_v1_check_suites_post"},
    {"path": "/api/v1/checks", "method": "post", "operation_id": "create_check_definition_api_v1_checks_post"},
    {"path": "/api/v1/checks/compare", "method": "post", "operation_id": "compare_checks_api_v1_checks_compare_post"},
    {"path": "/api/v1/checks/findings/{finding_id}/resolve", "method": "post", "operation_id": "resolve_finding_api_v1_checks_findings__finding_id__resolve_post"},
    {"path": "/api/v1/checks/from-run", "method": "post", "operation_id": "create_check_from_run_api_v1_checks_from_run_post"},
    {"path": "/api/v1/checks/{check_id}/mute-policy/unmute", "method": "post", "operation_id": "unmute_definition_endpoint_api_v1_checks__check_id__mute_policy_unmute_post"},
    {"path": "/api/v1/checks/{check_id}/policy-gate", "method": "post", "operation_id": "create_policy_gate_api_v1_checks__check_id__policy_gate_post"},
    {"path": "/api/v1/feedback/proposals/{record_id}/publish", "method": "post", "operation_id": "publish_check_proposal_api_v1_feedback_proposals__record_id__publish_post"},
    {"path": "/api/v1/feedback/{record_id}/detect-gap", "method": "post", "operation_id": "detect_check_gap_api_v1_feedback__record_id__detect_gap_post"},
    {
        "path": "/api/v1/feedback/inbox/{record_id}/review",
        "method": "post",
        "operation_id": "review_feedback_api_v1_feedback_inbox__record_id__review_post",
    },
    {"path": "/api/v1/guardrails/config/apply", "method": "post", "operation_id": "apply_guardrail_config_api_v1_guardrails_config_apply_post"},
    {"path": "/api/v1/guardrails/config/drift/check", "method": "post", "operation_id": "post_guardrail_drift_check_api_v1_guardrails_config_drift_check_post"},
    {"path": "/api/v1/guardrails/config/import", "method": "post", "operation_id": "import_guardrail_config_api_v1_guardrails_config_import_post"},
    {"path": "/api/v1/guardrails/config/propose", "method": "post", "operation_id": "propose_guardrail_config_api_v1_guardrails_config_propose_post"},
    {"path": "/api/v1/guardrails/config/reject", "method": "post", "operation_id": "reject_guardrail_config_api_v1_guardrails_config_reject_post"},
    {"path": "/api/v1/pipelines/{pipeline_id}/quality-report", "method": "post", "operation_id": "trigger_quality_report_api_v1_pipelines__pipeline_id__quality_report_post"},
    {"path": "/api/v1/runs/{run_id}/guardrail-override", "method": "post", "operation_id": "guardrail_override_run_api_v1_runs__run_id__guardrail_override_post"},
    {"path": "/api/v1/system-maps/discover", "method": "post", "operation_id": "discover_system_map_api_v1_system_maps_discover_post"},
    {"path": "/api/v1/system-maps/{map_id}/revisions", "method": "post", "operation_id": "create_system_map_revision_endpoint_api_v1_system_maps__map_id__revisions_post"},
    {"path": "/api/v1/variant-groups", "method": "post", "operation_id": "create_group_api_v1_variant_groups_post"},
    {"path": "/api/v1/checks/suites/{suite_id}/alerting", "method": "put", "operation_id": "update_suite_alerting_api_v1_checks_suites__suite_id__alerting_put"},
    {"path": "/api/v1/checks/{check_id}", "method": "put", "operation_id": "update_check_definition_api_v1_checks__check_id__put"},
    {"path": "/api/v1/variant-groups/{group_id}", "method": "put", "operation_id": "update_group_api_v1_variant_groups__group_id__put"},
    {
        # FAR-3440 changed ``stream_chat`` (removed UI navigation tooling and the
        # ``exclude_navigation_tools`` request flag). The route streams SSE through
        # a free-form ``unknown`` 200 response, so a live call is not a JSON
        # sample; pin its contract deterministically instead.
        "path": "/api/v1/assistant/sessions/{session_id}/stream",
        "method": "post",
        "operation_id": "stream_chat_api_v1_assistant_sessions__session_id__stream_post",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}/license",
        "method": "get",
        "operation_id": "admin_get_org_license_api_v1_admin_orgs__org_id__license_get",
    },
    {
        # RULES-02: historical reads resolve the compiled rule digest from a
        # seeded run snapshot, so pin the deterministic wire shape.
        "path": "/api/v1/runs/{run_id}/workspace-rules",
        "method": "get",
        "operation_id": "get_run_workspace_rules_api_v1_runs__run_id__workspace_rules_get",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}",
        "method": "patch",
        "operation_id": "admin_rename_org_api_v1_admin_orgs__org_id__patch",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}/members",
        "method": "get",
        "operation_id": "admin_list_org_members_api_v1_admin_orgs__org_id__members_get",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}/members/{account_id}",
        "method": "put",
        "operation_id": "admin_update_org_member_api_v1_admin_orgs__org_id__members__account_id__put",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}/members/{account_id}/restore",
        "method": "post",
        "operation_id": "admin_restore_org_member_api_v1_admin_orgs__org_id__members__account_id__restore_post",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source",
        "method": "get",
        "operation_id": "connector_code_source_descriptor_endpoint_api_v1_connectors__connector_id__code_source_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/repositories",
        "method": "get",
        "operation_id": "connector_code_source_repositories_endpoint_api_v1_connectors__connector_id__code_source_repositories_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/branches",
        "method": "get",
        "operation_id": "connector_code_source_branches_endpoint_api_v1_connectors__connector_id__code_source_branches_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/pull-requests",
        "method": "get",
        "operation_id": "connector_code_source_pull_requests_endpoint_api_v1_connectors__connector_id__code_source_pull_requests_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/operations",
        "method": "post",
        "operation_id": "connector_code_source_operation_endpoint_api_v1_connectors__connector_id__code_source_operations_post",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions",
        "method": "get",
        "operation_id": "list_agent_versions_endpoint_api_v1_agents__agent_id__versions_get",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions",
        "method": "post",
        "operation_id": "create_agent_version_endpoint_api_v1_agents__agent_id__versions_post",
        "status": "201",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions/{version_id}",
        "method": "get",
        "operation_id": "get_agent_version_endpoint_api_v1_agents__agent_id__versions__version_id__get",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions/{version_id}",
        "method": "patch",
        "operation_id": "update_agent_version_endpoint_api_v1_agents__agent_id__versions__version_id__patch",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions/{version_id}/publish",
        "method": "post",
        "operation_id": "publish_agent_version_endpoint_api_v1_agents__agent_id__versions__version_id__publish_post",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions/{version_id}/archive",
        "method": "post",
        "operation_id": "archive_agent_version_endpoint_api_v1_agents__agent_id__versions__version_id__archive_post",
    },
    {
        "path": "/api/v1/agents/{agent_id}/versions/{version_id}/preview",
        "method": "get",
        "operation_id": "preview_agent_version_endpoint_api_v1_agents__agent_id__versions__version_id__preview_get",
    },
    {
        "path": "/api/v1/agents/{agent_id}/export",
        "method": "get",
        "operation_id": "export_agent_version_endpoint_api_v1_agents__agent_id__export_get",
    },
    {
        # Deterministic-only: the handler returns raw bundle bytes with an inline
        # free-form JSON response and a live call needs a seeded agent-bundle
        # grant.
        "path": "/api/v1/agent-versions/{version_id}/bundle",
        "method": "get",
        "operation_id": "get_agent_version_bundle_api_v1_agent_versions__version_id__bundle_get",
    },
    {
        "path": "/api/v1/snippet-folders",
        "method": "get",
        "operation_id": "list_snippet_folders_endpoint_api_v1_snippet_folders_get",
    },
    {
        "path": "/api/v1/snippet-folders",
        "method": "post",
        "operation_id": "create_snippet_folder_endpoint_api_v1_snippet_folders_post",
        "status": "201",
    },
    {
        "path": "/api/v1/snippet-folders/{folder_id}",
        "method": "get",
        "operation_id": "get_snippet_folder_endpoint_api_v1_snippet_folders__folder_id__get",
    },
    {
        "path": "/api/v1/snippet-folders/{folder_id}",
        "method": "patch",
        "operation_id": "update_snippet_folder_endpoint_api_v1_snippet_folders__folder_id__patch",
    },
    {
        "path": "/api/v1/snippets",
        "method": "get",
        "operation_id": "list_snippets_endpoint_api_v1_snippets_get",
    },
    {
        "path": "/api/v1/snippets",
        "method": "post",
        "operation_id": "create_snippet_endpoint_api_v1_snippets_post",
        "status": "201",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}",
        "method": "get",
        "operation_id": "get_snippet_endpoint_api_v1_snippets__snippet_id__get",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}",
        "method": "patch",
        "operation_id": "update_snippet_endpoint_api_v1_snippets__snippet_id__patch",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}/tags",
        "method": "put",
        "operation_id": "set_snippet_tags_endpoint_api_v1_snippets__snippet_id__tags_put",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}/versions",
        "method": "get",
        "operation_id": "list_snippet_versions_endpoint_api_v1_snippets__snippet_id__versions_get",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}/versions",
        "method": "post",
        "operation_id": "create_snippet_version_endpoint_api_v1_snippets__snippet_id__versions_post",
        "status": "201",
    },
    {
        "path": "/api/v1/snippets/{snippet_id}/versions/{version}",
        "method": "get",
        "operation_id": "get_snippet_version_endpoint_api_v1_snippets__snippet_id__versions__version__get",
    },
    {
        "path": "/api/v1/tags",
        "method": "get",
        "operation_id": "list_tags_endpoint_api_v1_tags_get",
    },
    {
        "path": "/api/v1/tags",
        "method": "post",
        "operation_id": "create_tag_endpoint_api_v1_tags_post",
        "status": "201",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source",
        "method": "get",
        "operation_id": "connector_code_source_descriptor_endpoint_api_v1_connectors__connector_id__code_source_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/repositories",
        "method": "get",
        "operation_id": "connector_code_source_repositories_endpoint_api_v1_connectors__connector_id__code_source_repositories_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/branches",
        "method": "get",
        "operation_id": "connector_code_source_branches_endpoint_api_v1_connectors__connector_id__code_source_branches_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/pull-requests",
        "method": "get",
        "operation_id": "connector_code_source_pull_requests_endpoint_api_v1_connectors__connector_id__code_source_pull_requests_get",
    },
    {
        "path": "/api/v1/connectors/{connector_id}/code-source/operations",
        "method": "post",
        "operation_id": "connector_code_source_operation_endpoint_api_v1_connectors__connector_id__code_source_operations_post",
    },
    {
        # FAR-3668 added the credential-scope call inside these handlers; the
        # reads need a seeded composite template / schema / run row, so the
        # wire shapes are pinned deterministically against the response models.
        "path": "/api/v1/composite-templates",
        "method": "get",
        "operation_id": "list_composite_templates_endpoint_api_v1_composite_templates_get",
    },
    {
        "path": "/api/v1/composite-templates/{template_id}",
        "method": "get",
        "operation_id": "get_composite_template_endpoint_api_v1_composite_templates__template_id__get",
    },
    {
        "path": "/api/v1/composite-templates/{template_id}/editor",
        "method": "get",
        "operation_id": "get_composite_editor_endpoint_api_v1_composite_templates__template_id__editor_get",
    },
    {
        "path": "/api/v1/runs/{run_id}/work-items/enrichment",
        "method": "get",
        "operation_id": "get_run_work_item_enrichment_api_v1_runs__run_id__work_items_enrichment_get",
    },
    {
        "path": "/api/v1/runs/{run_id}/schema-enforcement",
        "method": "get",
        "operation_id": "get_run_schema_enforcement_api_v1_runs__run_id__schema_enforcement_get",
    },
    {
        "path": "/api/v1/schemas",
        "method": "get",
        "operation_id": "list_schemas_endpoint_api_v1_schemas_get",
    },
    {
        "path": "/api/v1/schemas",
        "method": "post",
        "operation_id": "create_schema_endpoint_api_v1_schemas_post",
    },
    {
        "path": "/api/v1/schemas/{schema_id}",
        "method": "patch",
        "operation_id": "update_schema_endpoint_api_v1_schemas__schema_id__patch",
    },
    {
        "path": "/api/v1/schemas/{schema_id}/versions",
        "method": "get",
        "operation_id": "list_schema_versions_endpoint_api_v1_schemas__schema_id__versions_get",
    },
    {
        "path": "/api/v1/schemas/{schema_id}/versions",
        "method": "post",
        "operation_id": "create_schema_version_endpoint_api_v1_schemas__schema_id__versions_post",
    },
    {
        # FAR-3656 rejected SCIM writes. A live call needs a warning seeded by a
        # failed SCIM request, so the wire shapes are pinned deterministically.
        "path": "/api/v1/admin/scim/rejected-writes",
        "method": "get",
        "operation_id": "list_scim_rejected_writes_api_v1_admin_scim_rejected_writes_get",
    },
    {
        "path": "/api/v1/admin/scim/rejected-writes/acknowledge",
        "method": "post",
        "operation_id": "acknowledge_scim_rejected_writes_api_v1_admin_scim_rejected_writes_acknowledge_post",
    },
    {
        "path": "/api/v1/admin/scim/rejected-writes/{write_id}/acknowledge",
        "method": "post",
        "operation_id": "acknowledge_scim_rejected_write_api_v1_admin_scim_rejected_writes__write_id__acknowledge_post",
    },
    {
        # The directory-check routes answer only after the credential, links and
        # a queued run exist in a fresh write org; the live ``write_org`` harness
        # cannot seed them, so the wire shapes are pinned deterministically.
        "path": "/api/v1/admin/directory-check/connection",
        "method": "get",
        "operation_id": "get_directory_connection_api_v1_admin_directory_check_connection_get",
    },
    {
        "path": "/api/v1/admin/directory-check/connection",
        "method": "put",
        "operation_id": "save_directory_connection_api_v1_admin_directory_check_connection_put",
    },
    {
        "path": "/api/v1/admin/directory-check/group-links",
        "method": "get",
        "operation_id": "list_directory_group_links_api_v1_admin_directory_check_group_links_get",
    },
    {
        "path": "/api/v1/admin/directory-check/group-links",
        "method": "put",
        "operation_id": "save_directory_group_links_api_v1_admin_directory_check_group_links_put",
    },
    {
        "path": "/api/v1/admin/directory-check/runs/latest",
        "method": "get",
        "operation_id": "get_latest_directory_check_api_v1_admin_directory_check_runs_latest_get",
    },
    {
        "path": "/api/v1/admin/directory-check/runs",
        "method": "post",
        "operation_id": "start_directory_check_api_v1_admin_directory_check_runs_post",
        "status": "202",
    },
    {
        "path": "/api/v1/connectors",
        "method": "post",
        "operation_id": "create_connector_endpoint_api_v1_connectors_post",
    },
    {
        # SCIM OAuth client management: SCIM is off by default, so the live
        # tier cannot mint a client; the wire shapes are pinned deterministically.
        "path": "/api/v1/admin/scim/clients",
        "method": "get",
        "operation_id": "list_clients_api_v1_admin_scim_clients_get",
    },
    {
        "path": "/api/v1/admin/scim/clients",
        "method": "post",
        "operation_id": "create_client_api_v1_admin_scim_clients_post",
        "status": "201",
    },
    {
        "path": "/api/v1/admin/scim/clients/{client_row_id}/rotate",
        "method": "post",
        "operation_id": "rotate_client_api_v1_admin_scim_clients__client_row_id__rotate_post",
    },
    {
        "path": "/api/v1/admin/scim/clients/{client_row_id}",
        "method": "delete",
        "operation_id": "revoke_client_api_v1_admin_scim_clients__client_row_id__delete",
    },
    {
        # The opt-in agent trace settings extended update_observability_settings.
        # The PUT needs an authenticated org admin plus a DB write, so pin the
        # wire shape deterministically against ``OtelSettingsResponse``.
        "path": "/api/v1/settings/observability",
        "method": "put",
        "operation_id": "update_observability_settings_api_v1_settings_observability_put",
    },
    {
        "path": "/api/v1/runs/{run_id}/tool-events",
        "method": "post",
        "operation_id": "ingest_run_tool_event_api_v1_runs__run_id__tool_events_post",
    },
    # FAR-2042 added the judge-backend registry (ADR 066 S3). Its JSON routes
    # are gated on the org-scoped typed_judge flag (default off) and need
    # seeded registry rows, so their wire shapes are pinned deterministically
    # against the JudgeBackend* response models. The DELETE lifecycle is the
    # live shaped case (SHAPED_SAMPLED_ROUTES) because a 204 carries no body.
    {
        "path": "/api/v1/judge-backends",
        "method": "get",
        "operation_id": "list_judge_backends_endpoint_api_v1_judge_backends_get",
    },
    {
        "path": "/api/v1/judge-backends",
        "method": "post",
        "operation_id": "create_judge_backend_endpoint_api_v1_judge_backends_post",
        "status": "201",
    },
    {
        "path": "/api/v1/judge-backends/{backend_id}",
        "method": "get",
        "operation_id": "get_judge_backend_endpoint_api_v1_judge_backends__backend_id__get",
    },
    {
        "path": "/api/v1/judge-backends/{backend_id}",
        "method": "patch",
        "operation_id": "update_judge_backend_endpoint_api_v1_judge_backends__backend_id__patch",
    },
    {
        "path": "/api/v1/judge-backends/{backend_id}/probe",
        "method": "post",
        "operation_id": "probe_judge_backend_endpoint_api_v1_judge_backends__backend_id__probe_post",
    },
    {
        "path": "/api/v1/judge-backends/{backend_id}/activate",
        "method": "post",
        "operation_id": "activate_judge_backend_endpoint_api_v1_judge_backends__backend_id__activate_post",
    },
    # FAR-3679 definition workspace containment: the four definition families
    # whose create/list handlers gained workspace_id, pinned deterministically.
    {
        "path": "/api/v1/external-agents",
        "method": "get",
        "operation_id": "list_external_agents_endpoint_api_v1_external_agents_get",
    },
    {
        "path": "/api/v1/external-agents",
        "method": "post",
        "operation_id": "create_external_agent_endpoint_api_v1_external_agents_post",
        "status": "201",
    },
    {
        "path": "/api/v1/mcp-servers",
        "method": "get",
        "operation_id": "list_mcp_servers_endpoint_api_v1_mcp_servers_get",
    },
    {
        "path": "/api/v1/mcp-servers",
        "method": "post",
        "operation_id": "create_mcp_server_endpoint_api_v1_mcp_servers_post",
        "status": "201",
    },
    {
        "path": "/api/v1/parameter-schemas",
        "method": "get",
        "operation_id": "list_parameter_schemas_endpoint_api_v1_parameter_schemas_get",
    },
    {
        "path": "/api/v1/parameter-schemas",
        "method": "post",
        "operation_id": "create_parameter_schema_endpoint_api_v1_parameter_schemas_post",
        "status": "201",
    },
    # FAR-3808 definition workspace containment (batch 1): the two batch-1
    # handlers whose list/create gained ``workspace_id`` and had no sample.
    {
        "path": "/api/v1/connectors",
        "method": "get",
        "operation_id": "list_connectors_endpoint_api_v1_connectors_get",
    },
    {
        "path": "/api/v1/model-backends",
        "method": "post",
        "operation_id": "create_model_backend_endpoint_api_v1_model_backends_post",
        "status": "201",
    },
    # FAR-3808 definition workspace containment (batch 2): lifecycle maps,
    # system maps and the library lifecycle-map copy endpoint.
    {"path": "/api/v1/lifecycle-maps", "method": "get", "operation_id": "list_lifecycle_maps_endpoint_api_v1_lifecycle_maps_get"},
    {"path": "/api/v1/lifecycle-maps", "method": "post", "operation_id": "create_lifecycle_map_endpoint_api_v1_lifecycle_maps_post"},
    {"path": "/api/v1/lifecycle-maps/import", "method": "post", "operation_id": "import_lifecycle_map_endpoint_api_v1_lifecycle_maps_import_post"},
    {"path": "/api/v1/system-maps", "method": "get", "operation_id": "list_system_maps_endpoint_api_v1_system_maps_get"},
    {"path": "/api/v1/system-maps", "method": "post", "operation_id": "create_system_map_endpoint_api_v1_system_maps_post"},
    {
        "path": "/api/v1/libraries/{primitive_id}/create-lifecycle-map",
        "method": "post",
        "operation_id": "create_lifecycle_map_from_primitive_endpoint_api_v1_libraries__primitive_id__create_lifecycle_map_post",
    },
    # FAR-3808 folder workspace containment (batch 3): pipeline and schema
    # folder list/create responses carry workspace_id and require/filter it.
    {"path": "/api/v1/pipeline-folders", "method": "get", "operation_id": "list_folders_endpoint_api_v1_pipeline_folders_get"},
    {"path": "/api/v1/pipeline-folders", "method": "post", "operation_id": "create_folder_endpoint_api_v1_pipeline_folders_post", "status": "201"},
    {"path": "/api/v1/schema-folders", "method": "get", "operation_id": "list_folders_endpoint_api_v1_schema_folders_get"},
    {"path": "/api/v1/schema-folders", "method": "post", "operation_id": "create_folder_endpoint_api_v1_schema_folders_post", "status": "201"},
)


#: REFUSAL samples: routes that carry NO success JSON body - they always refuse
#: with a non-2xx status and declare only that status. There is no response
#: model and no named generated frontend type to validate, so a full
#: ``SAMPLE_PAYLOADS``/frontend-type case cannot express them. A round-trip
#: "case" here is the deterministic assertion (see
#: ``test_refusal_sampled_routes_declare_their_refusal_status``) that the route
#: still exists with its expected operationId, still declares its documented
#: refusal status, and still serves NO success (2xx) response. That keeps the
#: ratchet honest for a refusal route whose handler changed: it cannot be
#: silently dropped from coverage, and if it ever grows a success body the check
#: fails and forces it into ``SAMPLED_ROUTES``/``CONTRACT_SAMPLED_ROUTES``.
REFUSAL_SAMPLED_ROUTES: tuple[dict[str, str], ...] = (
    {
        "path": "/api/v1/admin/org",
        "method": "delete",
        "operation_id": "delete_org_immediate_api_v1_admin_org_delete",
        "refusal_status": "403",
    },
    {
        "path": "/api/v1/admin/org/deletion-confirm",
        "method": "post",
        "operation_id": "confirm_org_deletion_api_v1_admin_org_deletion_confirm_post",
        "refusal_status": "403",
    },
    {
        "path": "/api/v1/admin/org/deletion-request",
        "method": "post",
        "operation_id": "request_org_deletion_api_v1_admin_org_deletion_request_post",
        "refusal_status": "403",
    },
    {
        "path": "/scim/v2/.search",
        "method": "post",
        "operation_id": "search_resources_scim_v2__search_post",
        "refusal_status": "501",
    },
)

#: Every route id the ratchet considers covered, live or contract-only.
ALL_SAMPLED_ROUTES: tuple[dict[str, str], ...] = SAMPLED_ROUTES + CONTRACT_SAMPLED_ROUTES

#: A representative, well-formed payload per sampled route. Shared by the
#: OpenAPI check and the generated-frontend-type check so both contracts are
#: exercised with the same deterministic shape (no database needed).
#:
#: The four FAR-3137 update-check routes all answer with the same
#: ``UpdateCheckStatusPayload``; the disabled-and-never-run shape carries every
#: required key (null latest/update_available, empty advisories) so both the
#: OpenAPI and generated-frontend-type checks validate the full wire shape.
_UPDATE_CHECK_STATUS_SAMPLE: dict[str, Any] = {
    "running_version": "1.0.0",
    "egress_allowed": False,
    "auto_check_enabled": False,
    "feed_url": "",
    "interval_seconds": 86400,
    "last_check_at": None,
    "last_check_result": "never",
    "last_check_error": None,
    "latest_version": None,
    "update_available": None,
    "state": "disabled",
    "message": ("Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown"),
    "advisories": [],
}

_DIRECTORY_FINDING_SAMPLE: dict[str, Any] = {
    "type": "group_member_not_in_team",
    "team_id": "00000000-0000-0000-0000-0000000000a3",
    "team_name": "Platform",
    "account_id": "00000000-0000-0000-0000-0000000000a2",
    "email": "member@example.com",
    "display_name": "Platform Member",
    "directory_user_id": "00u1directoryuser",
}

_DIRECTORY_RUN_SAMPLE: dict[str, Any] = {
    "id": "00000000-0000-0000-0000-0000000000c1",
    "status": "succeeded",
    "error_code": None,
    "started_at": "2026-01-02T03:04:05Z",
    "finished_at": "2026-01-02T03:04:06Z",
    "counts": {"group_member_not_in_team": 1},
    "findings": [_DIRECTORY_FINDING_SAMPLE],
    "truncated": False,
}

_CONNECTOR_RESPONSE_SAMPLE: dict[str, Any] = {
    "id": "00000000-0000-0000-0000-0000000000d1",
    "organisation_id": "00000000-0000-0000-0000-000000000001",
    "name": "Contract Roundtrip Connector",
    "connector_type_id": "github",
    "has_credentials": True,
    "config_json": {},
    "allowed_operations": [],
    "status": "active",
    "visibility": "org",
    "workspace_id": "00000000-0000-0000-0000-0000000000c1",
    "tier": "native",
    "created_at": "2026-01-02T03:04:05Z",
    "updated_at": "2026-01-02T03:04:05Z",
}

_SCIM_REJECTED_WRITE_SAMPLE: dict[str, Any] = {
    "id": "00000000-0000-0000-0000-000000000051",
    "resource_type": "Group",
    "kind": "resource",
    "resource_id": "00000000-0000-0000-0000-000000000052",
    "resource_name": "Platform",
    "user_name": None,
    "external_id": None,
    "display_name": None,
    "method": "PATCH",
    "status_code": 400,
    "scim_type": "invalidValue",
    "detail": "Invalid member value",
    "failure_count": 1,
    "revision": 1,
    "first_failed_at": "2026-01-02T03:04:05Z",
    "last_failed_at": "2026-01-02T03:04:05Z",
    "acknowledged_at": None,
}

_SCIM_CLIENT_SAMPLE: dict[str, Any] = {
    "id": "00000000-0000-0000-0000-000000000061",
    "client_id": "scim_000000000000000000000000",
    "name": "Entra",
    "created_at": "2026-01-02T03:04:05Z",
    "secret_rotated_at": None,
    "last_token_issued_at": None,
    "revoked_at": None,
    "minted_by_email": "admin@example.com",
    "minted_by_authorised": True,
}

_SCIM_CLIENT_SECRET_SAMPLE: dict[str, Any] = {"client": _SCIM_CLIENT_SAMPLE, "client_secret": "example"}

_JUDGE_BACKEND_RESPONSE_SAMPLE: dict[str, Any] = {
    "id": "00000000-0000-0000-0000-0000000000f1",
    "name": "contract-judge-backend",
    "kind": "model_backend",
    "vendor": None,
    "model_class": None,
    "model_backend_id": "00000000-0000-0000-0000-0000000000a1",
    "credential_secret_key": None,
    "base_url": None,
    "cost_per_call_usd": None,
    "status": "inactive",
    "created_at": "2026-01-02T03:04:05Z",
    "updated_at": "2026-01-02T03:04:05Z",
}

SAMPLE_PAYLOADS: dict[str, Any] = {
    "get /api/v1/pipelines": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-000000000030",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Roundtrip Pipeline",
                "description": None,
                "visibility": "private",
                "max_concurrent_runs": 1,
                "queue_priority": 5,
                "lock_wait_timeout_seconds": 30,
                "node_timeout_seconds": 600,
                "run_context_defaults": {},
                "stale_run_timeout_minutes": 30,
                "retry_policy": {},
                "circuit_breaker_tripped": False,
                "run_enabled": True,
                "snapshot_count": 0,
                "node_count": 0,
                "connector_rebind_required": False,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            },
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
        "next_cursor": None,
        "has_more": False,
    },
    "post /api/v1/pipelines/{pipeline_id}/clone": {
        "id": "00000000-0000-0000-0000-000000000031",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Clone",
        "description": None,
        "visibility": "org",
        "max_concurrent_runs": 1,
        "queue_priority": 5,
        "lock_wait_timeout_seconds": 30,
        "node_timeout_seconds": 600,
        "run_context_defaults": {},
        "stale_run_timeout_minutes": 30,
        "retry_policy": {},
        "circuit_breaker_tripped": False,
        "run_enabled": True,
        "snapshot_count": 0,
        "node_count": 0,
        "connector_rebind_required": False,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/workspaces": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000c1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Roundtrip Workspace",
                "description": "Created by the contract round-trip",
                "owner_team_id": None,
                "visibility": "org",
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            },
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/workspaces": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Workspace",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/workspaces/{workspace_id}": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Workspace",
        "description": "Created by the contract round-trip",
        "owner_team_id": None,
        "visibility": "org",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "patch /api/v1/workspaces/{workspace_id}": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Workspace",
        "description": "Updated by the contract round-trip",
        "owner_team_id": None,
        "visibility": "org",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/admin/scim/rejected-writes": {"items": [_SCIM_REJECTED_WRITE_SAMPLE], "total": 1, "open_count": 1, "acknowledged_count": 0},
    "/api/v1/admin/scim/rejected-writes/acknowledge": {"acknowledged": 1, "skipped": 0},
    "/api/v1/admin/scim/rejected-writes/{write_id}/acknowledge": _SCIM_REJECTED_WRITE_SAMPLE,
    # Directory-check responses carry every required key and never the
    # write-only credential. The connection and group-link paths each host a
    # read and a write that share one response model.
    "/api/v1/admin/directory-check/connection": {
        "configured": True,
        "provider": "entra",
        "domain": None,
        "tenant_id": "00000000-0000-0000-0000-000000000001",
        "client_id": "app-client-id",
        "key_id": None,
        "match_attribute": "mail_nickname",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/admin/directory-check/group-links": {
        "items": [{"team_id": "00000000-0000-0000-0000-0000000000a3", "group_id": "00g1"}],
    },
    "/api/v1/admin/directory-check/runs/latest": {"run": _DIRECTORY_RUN_SAMPLE},
    "/api/v1/admin/directory-check/runs": _DIRECTORY_RUN_SAMPLE,
    "/api/v1/admin/scim/clients": {
        "scim_enabled": True,
        "is_target_organisation": True,
        "can_mint": True,
        "token_endpoint": "https://farna.example.com/scim/oauth/token",
        "scim_base_url": "https://farna.example.com/scim/v2",
        "clients": [_SCIM_CLIENT_SAMPLE],
    },
    "post /api/v1/admin/scim/clients": _SCIM_CLIENT_SECRET_SAMPLE,
    "/api/v1/admin/scim/clients/{client_row_id}/rotate": _SCIM_CLIENT_SECRET_SAMPLE,
    "/api/v1/admin/scim/clients/{client_row_id}": _SCIM_CLIENT_SAMPLE,
    # FAR-3483 pinned ``readiness`` (GET /healthz/ready) deterministically;
    # the sample carries every required ``ReadinessResponse`` key.
    "/healthz/ready": {
        "status": "ok",
        "version": "1.0.0",
        "uptime_seconds": 1.5,
        "checks": {
            "database": {"status": "ok", "latency_ms": 1.2, "detail": "connected"},
        },
    },
    "/api/v1/admin/update-check": _UPDATE_CHECK_STATUS_SAMPLE,
    "/api/v1/admin/update-check/config": _UPDATE_CHECK_STATUS_SAMPLE,
    "/api/v1/admin/update-check/run": _UPDATE_CHECK_STATUS_SAMPLE,
    "/api/v1/admin/update-check/import": _UPDATE_CHECK_STATUS_SAMPLE,
    # FAR-3072 ``issue_license`` returns the signed key plus its derived claims;
    # a contract-only sample carries every required ``LicenseIssueResponse`` key.
    "/api/v1/admin/license/issue": {
        "license_key": "eyJhbGciOiJFZERTQSJ9.eyJvcmciOiJBY21lIn0.c2lnbmF0dXJl",
        "expires_at": "2027-01-02T03:04:05Z",
        "org_name": "Acme",
        "tier": "team",
        "features": ["team"],
        "org_id": "00000000-0000-0000-0000-000000000001",
    },
    # FAR-3418 added the privileged rotation permission to ``rotation_status``;
    # its 200 body is ``RotationStatusResponse``. Pinned deterministically here.
    "/api/v1/admin/rotation/status": {
        "rotation_in_progress": False,
        "last_rotation_result": None,
    },
    # FAR-3149 ``set_deployment_drain`` returns an inline ``{active}`` object;
    # the contract-only sample pins that shape.
    "/api/v1/deployment/drain": {"active": False},
    # FAR-3135 ``deployment_info`` returns an inline free-form object carrying
    # the deferred-admission population alongside the build metadata.
    "/api/v1/deployment": {
        "version": "1.0.0",
        "uptime_seconds": 0,
        "started_at": "2026-01-02T03:04:05+00:00",
        "python_version": "3.12.0",
        "environment": "development",
        "git_sha": "",
        "git_commit_timestamp": "",
        "build_timestamp": "",
        "active_sandbox_runs": 0,
        "deferred_admission_runs": 0,
        "deferred_admission_oldest_at": None,
        "deployment_drain": False,
    },
    # FAR-3038 first-run setup: the status read's two booleans, and the 201
    # body first-admin creation returns (both deterministic-only samples).
    "/api/v1/setup/status": {"requires_setup": True, "setup_allowed": True},
    "/api/v1/setup/admin": {
        "account_id": "00000000-0000-0000-0000-000000000041",
        "email": "admin@example.com",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
    },
    # The opt-in agent trace settings extended the observability wire shape.
    # The PUT requires an authenticated org admin plus a DB write, so pin the
    # deterministic ``OtelSettingsResponse`` shape (including the agent_trace
    # block and its has_*_ref booleans, never the vault references themselves).
    "/api/v1/settings/observability": {
        "otlp_endpoint": "http://otel-collector:4318",
        "otlp_headers": {"Authorization": "masked"},
        "export_interval_seconds": 10,
        "langsmith_enabled": False,
        "has_langsmith_api_key": False,
        "effective_otlp_endpoint": "http://otel-collector:4318",
        "env_override_active": False,
        "agent_trace": {
            "enabled": True,
            "provider": "langfuse",
            "host": "https://langfuse.example.com",
            "project_id": "contract-project",
            "has_public_key_ref": True,
            "has_secret_key_ref": True,
            "has_read_public_key_ref": True,
            "has_read_secret_key_ref": True,
        },
    },
    # CONTRACT-ONLY samples for the FAR-2888 changed handlers. Payloads carry
    # every required wire key; a created pipeline has no graph yet and the two
    # node conversions return the graph they just rewrote, so empty lists are
    # the honest minimal ``PipelineGraphResponse``.
    "/api/v1/triggers/{trigger_id}/slack": {"run_id": "00000000-0000-0000-0000-000000000030", "status": "accepted"},
    "/api/v1/triggers/{trigger_id}/webhook/replay/{event_id}": {"run_id": "00000000-0000-0000-0000-000000000030", "status": "accepted"},
    "/api/v1/pipelines": {
        "id": "00000000-0000-0000-0000-000000000030",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Pipeline",
        "description": None,
        "visibility": "private",
        "max_concurrent_runs": 1,
        "queue_priority": 5,
        "lock_wait_timeout_seconds": 30,
        "node_timeout_seconds": 600,
        "run_context_defaults": {},
        # Defaulted fields the generated frontend type marks as required
        # (openapi-typescript drops ``?`` for a field with an OpenAPI default).
        "stale_run_timeout_minutes": 30,
        "retry_policy": {},
        "circuit_breaker_tripped": False,
        "run_enabled": True,
        "snapshot_count": 0,
        "node_count": 0,
        "connector_rebind_required": False,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent": {"nodes": [], "edges": []},
    "/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/revert-to-manual": {"nodes": [], "edges": []},
    "/api/v1/pipelines/{pipeline_id}/snapshots/by-version/{snapshot_version}": {
        "id": "00000000-0000-0000-0000-000000000022",
        "pipeline_id": "00000000-0000-0000-0000-000000000021",
        "snapshot_version": 1,
        "tag": None,
        "notes": None,
        "created_at": "2026-01-02T03:04:05Z",
        "created_by": None,
        "version_kind": "run",
        "created_kind": "run",
        "draft": False,
        "channel": "none",
        "environment_profile_id": None,
        "graph_json": None,
        "connector_bindings_json": None,
        "schema_pins_json": None,
        "prompt_pins_json": None,
        "model_backend_pins_json": None,
        "default_autonomy_level": None,
        "max_autonomy_level": None,
        "run_context_defaults": None,
    },
    "/api/v1/pipelines/{pipeline_id}": {
        "id": "00000000-0000-0000-0000-000000000030",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Pipeline",
        "description": None,
        "visibility": "private",
        "max_concurrent_runs": 1,
        "queue_priority": 5,
        "lock_wait_timeout_seconds": 30,
        "node_timeout_seconds": 600,
        "run_context_defaults": {},
        "stale_run_timeout_minutes": 30,
        "retry_policy": {},
        "circuit_breaker_tripped": False,
        "run_enabled": True,
        "snapshot_count": 0,
        "node_count": 0,
        "connector_rebind_required": False,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/pipelines/{pipeline_id}/restore": {
        "id": "00000000-0000-0000-0000-000000000030",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Pipeline",
        "description": None,
        "visibility": "private",
        "max_concurrent_runs": 1,
        "queue_priority": 5,
        "lock_wait_timeout_seconds": 30,
        "node_timeout_seconds": 600,
        "run_context_defaults": {},
        "stale_run_timeout_minutes": 30,
        "retry_policy": {},
        "circuit_breaker_tripped": False,
        "run_enabled": True,
        "snapshot_count": 0,
        "node_count": 0,
        "connector_rebind_required": False,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/pipelines/{pipeline_id}/graph": {"nodes": [], "edges": []},
    "/api/v1/pipelines/{pipeline_id}/graph/nodes/{node_id}": {"nodes": [], "edges": []},
    "/api/v1/pipelines/{pipeline_id}/save-as-composite": {
        "id": "00000000-0000-0000-0000-000000000031",
    },
    "/api/v1/pipelines/{pipeline_id}/snapshots": {
        "id": "00000000-0000-0000-0000-000000000022",
        "pipeline_id": "00000000-0000-0000-0000-000000000021",
        "snapshot_version": 1,
        "tag": None,
        "notes": None,
        "created_at": "2026-01-02T03:04:05Z",
        "created_by": None,
        "version_kind": "edit",
        "created_kind": "edit",
        "draft": False,
        "channel": "none",
        "environment_profile_id": None,
    },
    "/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot_id}/rollback": {
        "id": "00000000-0000-0000-0000-000000000022",
        "pipeline_id": "00000000-0000-0000-0000-000000000021",
        "snapshot_version": 2,
        "tag": None,
        "notes": None,
        "created_at": "2026-01-02T03:04:05Z",
        "created_by": None,
        "version_kind": "rollback",
        "created_kind": "rollback",
        "draft": False,
        "channel": "none",
        "environment_profile_id": None,
    },
    "/api/v1/composite-templates": {
        "id": "00000000-0000-0000-0000-000000000031",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Composite",
        "description": None,
        "sub_pipeline_graph_json": {"nodes": [], "edges": []},
        "parameter_ports_json": [],
        "input_schema_id": None,
        "output_schema_id": None,
        "parameter_schema_id": None,
        "version": "1.0.0",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/composite-templates/{template_id}/restore": {
        "id": "00000000-0000-0000-0000-000000000031",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Composite",
        "description": None,
        "sub_pipeline_graph_json": {"nodes": [], "edges": []},
        "parameter_ports_json": [],
        "input_schema_id": None,
        "output_schema_id": None,
        "parameter_schema_id": None,
        "version": "1.0.0",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/composite-templates/{template_id}/publish": {
        "id": "00000000-0000-0000-0000-000000000031",
        "version": "1.0.0",
        "published": True,
    },
    "/api/v1/composite-templates/{template_id}/editor": {"nodes": [], "edges": []},
    # FAR-3283 ``get_first_run_readiness`` returns every required
    # ``FirstRunReadiness`` key: a fresh org with no Docker engine reads an
    # honest ``not_ready`` runner answer and no completed step.
    "/api/v1/onboarding/first-run": {
        "model_backend_configured": False,
        "pipeline_exists": False,
        "successful_terminal_run_exists": False,
        "runner_readiness": {
            "state": "not_ready",
            "runner": None,
            "reason": "No Docker engine endpoint is configured on this deployment, so the bundled runner cannot dispatch.",
            "fix": "Point FARNA_CONTROL_DOCKER_HOST (or DOCKER_HOST) at a reachable Docker engine, then re-check the Runners page.",
            "required_for_first_run": False,
        },
        "actionable_steps": ["model_backend", "pipeline", "first_run"],
        "dismissed": False,
        "should_show": True,
    },
    "/api/v1/onboarding/reference-stack": {
        "stack_tuple": "python-uv-pytest",
        "stack_status": "not_yet_supported",
        "packaging_shape": "Linux amd64, Docker Engine, Compose v2, one host, one runner",
        "ready_to_run": False,
        "steps": [
            {
                "key": "connections",
                "label": "Connections",
                "state": "needs_setup",
                "summary": "No ticket tracker or source host is connected yet.",
                "remedy": "Open Connections and add a ticket tracker and a source host connection, then run the wizard again.",
                "provenance": [
                    {
                        "field": "connections.tracker_configured",
                        "provenance_class": "unavailable",
                        "reason": "No active ticket tracker connection is configured in this organisation.",
                    },
                    {
                        "field": "connections.source_host_configured",
                        "provenance_class": "unavailable",
                        "reason": "No active source host connection is configured in this organisation.",
                    },
                    {
                        "field": "connections.state",
                        "provenance_class": "derived",
                        "value": "needs_setup",
                        "method": "first_run.reference_stack.connections_state",
                    },
                ],
            },
            {
                "key": "model_routing",
                "label": "Model routing",
                "state": "needs_setup",
                "summary": "No model backend is configured yet.",
                "remedy": "Open Model routing and add a model backend, then run the wizard again.",
                "provenance": [
                    {
                        "field": "model_routing.active_backend_count",
                        "provenance_class": "observed",
                        "value": "0",
                    },
                    {
                        "field": "model_routing.active_backend_names",
                        "provenance_class": "unavailable",
                        "reason": "No active model backend is configured in this organisation.",
                    },
                    {
                        "field": "model_routing.state",
                        "provenance_class": "derived",
                        "value": "needs_setup",
                        "method": "first_run.reference_stack.model_routing_state",
                    },
                ],
            },
            {
                "key": "workspace_rules",
                "label": "Workspace rules",
                "state": "needs_setup",
                "summary": "No compiled rule artefact is recorded for this organisation.",
                "remedy": "Open Workspace rules and compile the repository rule source into a read-only artefact, then run the wizard again.",
                "provenance": [
                    {
                        "field": "workspace_rules.repository_source_files",
                        "provenance_class": "observed",
                        "value": "0",
                    },
                    {
                        "field": "workspace_rules.compiled_artefact_digest",
                        "provenance_class": "unavailable",
                        "reason": "No compiled rule artefact is recorded for this organisation.",
                    },
                    {
                        "field": "workspace_rules.drift_state",
                        "provenance_class": "derived",
                        "value": "not_evaluated",
                        "method": "rules_projection.detect_drift",
                    },
                ],
            },
            {
                "key": "execution_environment",
                "label": "Execution environment",
                "state": "needs_setup",
                "summary": "No runner environment profile is recorded in this organisation.",
                "remedy": "Open Runners and create a runner environment profile, then run the wizard again.",
                "provenance": [
                    {
                        "field": "execution_environment.profile",
                        "provenance_class": "unavailable",
                        "reason": "No runner environment profile is recorded in this organisation.",
                    },
                    {
                        "field": "execution_environment.runner",
                        "provenance_class": "unavailable",
                        "reason": "No runner environment profile is recorded in this organisation.",
                    },
                    {
                        "field": "execution_environment.readiness_state",
                        "provenance_class": "derived",
                        "value": "not_ready",
                        "method": "first_run.resolve_runner_readiness",
                    },
                ],
            },
            {
                "key": "components",
                "label": "Components",
                "state": "needs_setup",
                "summary": "Components are pending and the Python with uv and pytest stack tuple is recorded as not yet supported.",
                "remedy": "Review the pending components on the Components page.",
                "provenance": [
                    {
                        "field": "components.present_count",
                        "provenance_class": "observed",
                        "value": "0",
                    },
                    {
                        "field": "components.stack_tuple_status",
                        "provenance_class": "reported",
                        "value": "not_yet_supported",
                        "author": "version-manifest",
                    },
                    {
                        "field": "components.farna_router_digest",
                        "provenance_class": "unavailable",
                        "reason": "The bundled router component is not yet pinned by digest in the pinned version manifest.",
                    },
                    {
                        "field": "components.state",
                        "provenance_class": "derived",
                        "value": "needs_setup",
                        "method": "first_run.reference_stack.components_state",
                    },
                ],
            },
        ],
        "stop_state": {
            "code": "first_run.reference_stack.tracker_connection_missing",
            "sentence": "No active ticket tracker connection is configured.",
            "remedy": "Open Connections and add a ticket tracker connection, then run the wizard again.",
        },
    },
    "/api/v1/onboarding/reference-stack/run": {
        "outcome": "opened_pull_request",
        "ticket_ref": "FAR-3397",
        "repository": "farnalabs/farna-control",
        "stack_tuple": "python-uv-pytest",
        "snapshot_identity": {
            "run_id": "00000000-0000-0000-0000-0000000000a1",
            "minted_at": "2026-01-02T03:04:05Z",
            "snapshot_digest": "sha256:" + "a" * 64,
        },
        "policy_decisions": [
            {
                "decision_id": "00000000-0000-0000-0000-0000000000b1",
                "action": "open_pull_request",
                "outcome": "allowed",
                "reason": "All ticket-to-PR policy checks passed.",
                "policy_bundle_id": "beta-reference-stack",
                "policy_bundle_version": "1.0.0",
                "policy_bundle_digest": "sha256:" + "b" * 64,
            },
        ],
        "per_field_provenance": [
            {
                "field": "run_id",
                "provenance_class": "observed",
                "value": "00000000-0000-0000-0000-0000000000a1",
            },
            {
                "field": "ticket_ref",
                "provenance_class": "observed",
                "value": "FAR-3397",
            },
            {
                "field": "repository",
                "provenance_class": "observed",
                "value": "farnalabs/farna-control",
            },
            {
                "field": "stack_tuple",
                "provenance_class": "reported",
                "value": "python-uv-pytest",
                "author": "version-manifest",
            },
            {
                "field": "pull_request_url",
                "provenance_class": "observed",
                "value": "https://github.com/farnalabs/farna-control/pull/1",
            },
            {
                "field": "branch_name",
                "provenance_class": "derived",
                "value": "first-run/far-3397",
                "method": "ticket_to_pr.branch_name",
            },
            {
                "field": "outcome",
                "provenance_class": "derived",
                "value": "opened_pull_request",
                "method": "ticket_to_pr.dedupe_lookup",
            },
            {
                "field": "snapshot_identity.snapshot_digest",
                "provenance_class": "derived",
                "value": "sha256:" + "a" * 64,
                "method": "snapshot.canonical_digest",
            },
            {
                "field": "policy_decisions",
                "provenance_class": "observed",
                "value": "open_pull_request:allowed",
            },
            {
                "field": "ticket_title",
                "provenance_class": "reported",
                "value": "First-run wizard over the Beta reference stack",
                "author": "linear",
            },
            {
                "field": "model_served_identity",
                "provenance_class": "unavailable",
                "reason": "This governed ticket-to-PR run makes no model call, so no served model identity is observed.",
            },
        ],
    },
    # FAR-3284 ``dismiss_onboarding`` returns the caller's dismissal flag.
    "/api/v1/onboarding/dismiss": {"dismissed": True},
    "/api/v1/onboarding/runner-preflight": {
        "state": "ready",
        "profile_id": "00000000-0000-0000-0000-000000000031",
        "profile_name": "Local runner",
        "provider_type": "local",
        "runner": "Local runner",
        "workspace": {
            "selected": True,
            "folder_id": "00000000-0000-0000-0000-000000000032",
            "name": "Project",
            "read_only": False,
            "is_default": False,
        },
        "capabilities": ["workspace.exec"],
        "missing_capabilities": [],
        "source": {"ref": "main", "sha": "abc123", "state": "supplied_unverified"},
        "model": {"id": "00000000-0000-0000-0000-000000000033", "status": "active", "provider": "openai"},
        "error_code": None,
        "detail": None,
    },
    "/api/v1/onboarding/repository-probe": {
        "outcome": "decline",
        "stack_id": "python-uv-pytest",
        "stack_name": "Python with uv and pytest",
        "reason_code": "repository_not_found",
        "reason": "The repository path does not exist or is not a directory.",
        "commands": [],
        "evidence": [],
    },
    "/api/v1/onboarding/starter-pipeline": {
        "pipeline_id": "00000000-0000-0000-0000-000000000024",
        "name": "SDLC Starter Pipeline",
    },
    # FAR-3288 ``seed_examples`` returns the three created primitive ids.
    "/api/v1/onboarding/seed-examples": {
        "agent_id": "00000000-0000-0000-0000-000000000021",
        "schema_id": "00000000-0000-0000-0000-000000000022",
        "pipeline_id": "00000000-0000-0000-0000-000000000023",
    },
    "/api/v1/me": {
        "user": {"username": "someone"},
        "org": {"org_id": "00000000-0000-0000-0000-000000000001", "org_name": "Org", "settings": {}},
        "team_memberships": [{"team_id": "00000000-0000-0000-0000-000000000002", "team_role": "admin"}],
        "team_memberships_truncated": False,
        "org_role": "admin",
        "preferences": {},
        "is_system_admin": False,
        "must_change_password": False,
    },
    "/api/v1/me/feature-visibility": {"preferences": {}},
    "/api/v1/me/feature-visibility/{flag_name}": {"preferences": {"webhook_notification_log": "hide"}},
    "/api/v1/auth/me": {
        "id": "00000000-0000-0000-0000-000000000003",
        "email": "someone@example.com",
        "display_name": "Someone",
        "org_role": "admin",
        "active": True,
        "created_at": "2026-01-02T03:04:05Z",
        "is_system_admin": False,
        "must_change_password": False,
    },
    # FAR-3496: the login route declares an inline ``unknown`` 200 body; the
    # minted browser token pair is the whole success payload.
    "/api/v1/auth/login": {
        "access_token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJl",
        "token_type": "bearer",
        "requires_bootstrap": False,
        "must_change_password": False,
    },
    # The refresh route declares an inline ``unknown`` 200 body; the rotated
    # access token (a JWT) is the whole success payload.
    "/api/v1/auth/refresh": {
        "access_token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJl",
        "token_type": "bearer",
    },
    "/api/v1/auth/accept-invite": {
        "detail": "Invitation accepted",
        "existing_account": False,
    },
    "/api/v1/admin/runtime-config": {
        "items": [
            {
                "key": "FARNA_CONTROL_SCIM_TOKEN",
                "current_value": "••••••",
                "default_value": "",
                "env_value": "",
                "override_value": "••••••",
                "provenance": "override",
                "hot_reloadable": True,
            }
        ],
        "has_drift": False,
    },
    "/api/v1/admin/telemetry": {"enabled": False},
    "/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock": {
        "held": True,
        "holders": [{"pid": 4242, "application_name": "farna", "state": "idle", "granted": True}],
    },
    "/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock/release": {"released": 1, "pids": [4242]},
    # FAR-3325: the invite-token probe's VALID verdict is the only state that
    # carries identity, so it is the representative payload the deterministic
    # checks pin against ``AcceptInviteValidateResponse`` and the generated
    # frontend type (the unusable states carry ``state`` alone).
    "post /api/v1/auth/accept-invite/validate": {
        "state": "valid",
        "email": "invited@example.com",
        "organisation_name": "Acme Corp",
    },
    # FAR-3152 ``submit_manual_output`` declares an inline ``{ [key: string]:
    # string }`` 200 body; the success payload is the status and run id.
    "/api/v1/runs/{run_id}/manual/{review_id}/submit": {
        "status": "submitted",
        "run_id": "00000000-0000-0000-0000-0000000000b4",
    },
    "/api/v1/me/settings": {},
    # FAR-2938: an empty window records a well-formed zero-row metric, so
    # ``rate`` is omitted (``None``) rather than a misleading ``0.0``.
    "/api/v1/analytics/triage-fallback-rate": {
        "date_from": "2026-01-02T00:00:00Z",
        "date_to": "2026-02-01T00:00:00Z",
        "total": 0,
        "fallbacks": 0,
        "auto_applied": 0,
        "truncated": False,
    },
    "/api/v1/admin/audit/evidence-pack": {
        "pack_version": "1",
        "manifest": {},
        "signature": {},
        "verification_key": {},
        "files": {},
    },
    "/api/v1/admin/audit/verification-key": {
        "algorithm": "ed25519",
        "public_key_pem": "-----BEGIN PUBLIC KEY-----\nkey\n-----END PUBLIC KEY-----\n",
        "key_id": "a" * 16,
    },
    "/api/v1/admin/audit/verify": {
        "valid": True,
        "total_events": 0,
        "checked_events": 0,
        "continuity": {
            "status": "unverified",
            "reason": "no audit events have been recorded for this organisation yet",
            "last_verified_at": None,
            "last_event_at": None,
            "continuous_since": None,
            "gap": None,
            "expected_activity": {"active_runs": 0, "gap_threshold_minutes": 60},
        },
    },
    "/api/v1/pipelines/from-template/{template_id}": {
        "pipeline_id": "00000000-0000-0000-0000-000000000004",
        "pipeline_name": "Template pipeline",
        "agent_count": 0,
        "edge_count": 0,
    },
    # CONTRACT-ONLY samples below. Payloads carry the required wire keys only;
    # optional fields are omitted so the check proves the declared response
    # shape, not a particular populated row.
    "/api/v1/libraries/collections/{primitive_id}/install": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "collection_id": "00000000-0000-0000-0000-000000000011",
        "collection_version": "1.0",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "status": "installed",
        # The generated frontend type marks these defaulted booleans as
        # required (openapi-typescript does not emit ``?`` for a field that has
        # an OpenAPI ``default``), so a representative response must carry them.
        "already_installed": False,
        "owner_team_id": None,
        "registry_sourced": False,
        "agents_granted": False,
        "runnable": False,
        "update_available": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/libraries/collections/{primitive_id}/uninstall": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "deleted": [],
        "detached": [],
    },
    "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/upgrade": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "from_version": "1.0",
        "to_version": "1.1",
    },
    "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/update": {
        "update_available": False,
        "current_version": "1.0",
        "available_version": None,
        "available_version_id": None,
    },
    "/api/v1/libraries/collections/{primitive_id}/installs": {
        "items": [
            {
                "install_id": "00000000-0000-0000-0000-000000000010",
                "collection_id": "00000000-0000-0000-0000-000000000011",
                "collection_version": "1.0",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "status": "installed",
                "already_installed": False,
                "owner_team_id": None,
                "registry_sourced": False,
                "agents_granted": False,
                "runnable": False,
                "update_available": False,
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
    },
    "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "collection_id": "00000000-0000-0000-0000-000000000011",
        "collection_version": "1.0",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "status": "installed",
        "already_installed": False,
        "owner_team_id": None,
        "registry_sourced": False,
        "agents_granted": False,
        "runnable": False,
        "update_available": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/grant": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "collection_id": "00000000-0000-0000-0000-000000000011",
        "collection_version": "1.0",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "status": "installed",
        "already_installed": False,
        "owner_team_id": None,
        "registry_sourced": True,
        "agents_granted": True,
        "runnable": True,
        "update_available": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/libraries/collections/batch-install": {
        "items": [
            {
                "collection_id": "00000000-0000-0000-0000-000000000011",
                "outcome": "installed",
                "install_id": "00000000-0000-0000-0000-000000000010",
                "owner_team_id": None,
                "reason": None,
                "pending_prerequisites": [],
            }
        ]
    },
    # The PATCH returns the install as it now reads (``CollectionInstallResponse``),
    # so its representative payload carries the response's required wire keys.
    "/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/tier-backend-mapping": {
        "install_id": "00000000-0000-0000-0000-000000000010",
        "collection_id": "00000000-0000-0000-0000-000000000011",
        "collection_version": "1.0",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "status": "installed",
        "already_installed": False,
        "owner_team_id": None,
        "registry_sourced": False,
        "agents_granted": False,
        "resolved_manifest": {"tier_backend_mapping": {"light": "backend-light", "standard": "backend-standard", "deep": "backend-deep"}},
        "installed_entities": [],
        "runnable": True,
        "readiness": {"runnable": True, "unmet": []},
        "update_available": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/runs": {
        "run_id": "00000000-0000-0000-0000-000000000010",
        "status": "pending",
        "pipeline_id": "00000000-0000-0000-0000-000000000011",
        "queue_priority": 5,
        "langgraph_thread_id": "contract-roundtrip-thread",
        "child_runs_cost_usd": "0.000000",
        "child_runs_count": 0,
        "aggregate_cost_usd": "0.000000",
        "gate_fired": False,
        "execution_attempt_count": 0,
    },
    # FAR-3683: the runs LIST read answers a keyset-paginated envelope, distinct
    # from the POST trigger response above on the same path.
    "get /api/v1/runs": {
        "items": [],
        "total": 0,
        "page": 1,
        "page_size": 20,
        "next_cursor": None,
        "has_more": False,
    },
    "/api/v1/pipelines/{pipeline_id}/triggers": {
        "id": "00000000-0000-0000-0000-000000000010",
        "pipeline_id": "00000000-0000-0000-0000-000000000011",
        "name": "obs-alerts",
        "trigger_type": "observability_alert",
        "active": True,
        "max_concurrent_runs": 1,
        "daily_spend_limit": None,
        "config_json": {},
        "cron_expression": None,
        "cron_timezone": None,
        "last_fired_at": None,
        "next_fire_at": None,
        "in_flight": 0,
        "streak_status": {
            "enabled": False,
            "streak": 0,
            "threshold": 0,
            "state": "unconfigured",
            "deactivated_reason": None,
            "last_outcomes": [],
        },
        "input_template": None,
    },
    "/api/v1/triggers/{trigger_id}/polling": {"id": "00000000-0000-0000-0000-000000000010", "active": True},
    "/api/v1/triggers/{trigger_id}/ongoing": {"id": "00000000-0000-0000-0000-000000000010", "active": True},
    "/api/v1/triggers/{trigger_id}/test": {
        "event_id": "00000000-0000-0000-0000-000000000010",
        "run_id": None,
        "status": "test_event_created",
    },
    # FAR-2934: the webhook ack is an inline free-form object; the live body is
    # ``{"run_id": <uuid>, "status": "accepted"}``.
    "/api/v1/triggers/{trigger_id}/webhook": {
        "run_id": "00000000-0000-0000-0000-000000000010",
        "status": "accepted",
    },
    "/api/v1/libraries/{primitive_id}/create-pipeline": {
        "id": "00000000-0000-0000-0000-000000000010",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "My First Pipeline",
        "description": "Created from the library template",
        "visibility": "private",
        "template_source_id": _SIMPLEST_WORKFLOW_ID,
        "agent_count": 1,
        "edge_count": 0,
        "ready_to_run": True,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/libraries/{primitive_id}/onboarding-pipeline": {
        "pipeline_id": "00000000-0000-0000-0000-000000000010",
        "pipeline_name": "My First Pipeline",
        "primitive_id": _SIMPLEST_WORKFLOW_ID,
        "bundle_version": "1.0",
        "already_installed": False,
        "installed_entities": [{"entity_type": "pipeline", "entity_id": "00000000-0000-0000-0000-000000000010"}],
        "readiness": {"runnable": True, "unmet": []},
        "connector_checklist": None,
        "warnings": [],
    },
    _RERUN_ROUTE_PATH: {
        "run_id": "00000000-0000-0000-0000-000000000020",
        "status": "queued",
        "pipeline_id": "00000000-0000-0000-0000-000000000021",
        "queue_priority": 5,
        "langgraph_thread_id": "thread-000000000020",
        "snapshot_id": "00000000-0000-0000-0000-000000000022",
        "snapshot_version": 1,
        "trigger_type": "rerun",
        "child_runs_cost_usd": "0.000000",
        "child_runs_count": 0,
        "aggregate_cost_usd": "0.000000",
        "gate_fired": False,
        "execution_attempt_count": 0,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/lifecycle-maps/{lifecycle_map_id}/journeys/self-report": {
        "accepted": 0,
        "rejected": 0,
        "unmatched": 0,
    },
    # FAR-1784 contract-only samples for the air-gap import guard on the adapt
    # and registry-download routes (each returns ``LibraryPrimitiveResponse`` /
    # ``PullResponse`` on success; the guard only affects the refusal arm).
    "/api/v1/libraries/{primitive_id}/adapt": {
        "id": "00000000-0000-0000-0000-000000000040",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "source": "registry",
        "primitive_type": "integration",
        "name": "Example Field Mapping",
        "slug": "example-field-mapping",
        "description": "Adapted by the contract round-trip",
        "author": "example",
        "version": "1.0",
        "tags": [],
        "content_json": {},
        "source_url": None,
        "forked_from": None,
        "checksum": None,
        "ed25519_signature": None,
        "verified": None,
        "trust_tier": None,
        "tier": "native",
        "download_count": None,
        "average_rating": None,
        "review_count": None,
        "owner_team_id": None,
        "visibility": "org",
        "created_by": None,
        "auto_update": True,
        "status": None,
        "manifest_pins": None,
        "trust_header": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/registry/primitives/{slug}/download": {
        "entry": {
            "author": "example",
            "name": "Example Field Mapping",
            "slug": "example-field-mapping",
            "version": "1.0",
            "primitive_type": "integration",
            "description": "Downloaded by the contract round-trip",
            "tags": [],
            "content_json": {},
            "checksum_sha256": "a" * 64,
            "ed25519_signature_hex": "b" * 128,
            "signing_key_fingerprint": "c" * 16,
            "publisher_status": "community",
            "published_at": "2026-01-02T03:04:05Z",
            "download_count": 0,
        },
        "verified": True,
        "integrity_ok": True,
    },
    "/api/v1/registry/publish": {
        "slug": "example/example-primitive",
        "version": "1.0",
        "checksum_sha256": "a" * 64,
        "ed25519_signature_hex": "b" * 128,
        "signing_key_fingerprint": "c" * 16,
        "public_key_pem": "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n-----END PUBLIC KEY-----",
        "trust_anchor_verified": False,
        "verified": True,
    },
    "/api/v1/registry/verify/{slug}": {
        "slug": "example/example-primitive",
        "verified": True,
        "signing_key_fingerprint": "c" * 16,
        "publisher_status": "community",
        "trust_tier": "green",
        "publisher_name": "Example Publisher",
        "trust_anchor_verified": False,
    },
    "/api/v1/api-keys/{key_id}": {
        "id": "00000000-0000-0000-0000-000000000021",
        "name": "Contract Roundtrip API Key",
        "role": "operator",
        "team_id": None,
        "expires_at": None,
    },
    "delete /api/v1/api-keys/{key_id}": {
        "id": "00000000-0000-0000-0000-000000000021",
        "revoked": True,
    },
    "/api/v1/environment-profiles": {
        "id": "00000000-0000-0000-0000-000000000020",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Profile",
        "description": None,
        "provider_type": "local_docker",
        "image_ref": None,
        "capabilities": [],
        "max_node_seconds": 3300,
        "config_json": {},
        "network_policy": "outbound",
        "initialisation_strategy": "git_clone",
        "secret_refs": [],
        "persistence_policy": "ephemeral",
        "status": "active",
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/environment-profiles/{profile_id}": {
        "id": "00000000-0000-0000-0000-000000000020",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Profile",
        "description": "Updated by the contract round-trip",
        "provider_type": "local_docker",
        "image_ref": None,
        "capabilities": [],
        "max_node_seconds": 3300,
        "config_json": {},
        "network_policy": "outbound",
        "initialisation_strategy": "git_clone",
        "secret_refs": [],
        "persistence_policy": "ephemeral",
        "status": "active",
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    # ``GET /api/v1/environment-profiles`` shares its path with the POST sample
    # above but returns a different model (a page, not one profile), so its
    # payload is keyed by method. ``_sample_payload`` prefers that key.
    "get /api/v1/environment-profiles": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-000000000020",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Roundtrip Profile",
                "description": None,
                "provider_type": "local_docker",
                "image_ref": None,
                "capabilities": [],
                "max_node_seconds": 3300,
                "config_json": {},
                "network_policy": "outbound",
                "initialisation_strategy": "git_clone",
                "secret_refs": [],
                "persistence_policy": "ephemeral",
                "status": "active",
                "owner_team_id": None,
                "visibility": "org",
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            },
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/system-maps/{map_id}/overview": {
        "system_map_id": "00000000-0000-0000-0000-000000000030",
        "revision_id": "00000000-0000-0000-0000-000000000031",
        "revision_number": 1,
        "generated_at": "2026-01-02T03:04:05Z",
        "window_days": 7,
        "window_start": "2025-12-26T00:00:00Z",
        "window_end": "2026-01-02T00:00:00Z",
        "nodes": [],
        "loop_configs": [],
        "bottlenecks": [],
    },
    "/api/v1/runs/{run_id}/nodes/{node_id}/recover": {
        "run_id": "00000000-0000-0000-0000-000000000030",
        "node_id": _RUN_START_NODE_ID,
        "action": "replay",
        "status": "running",
    },
    "/api/v1/runs/{run_id}/feedback": {
        "id": "00000000-0000-0000-0000-000000000031",
        "run_id": "00000000-0000-0000-0000-000000000030",
        "review_id": "contract-roundtrip",
        "rejected_by": "00000000-0000-0000-0000-000000000003",
        "rejection_reason": "Recorded by the contract round-trip",
        "feedback_status": "pending",
        "feedback_handler_type": "human",
        "check_gap": None,
        "correction_run_id": None,
    },
    "/api/v1/feedback/inbox/{record_id}/review": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "feedback_status": "resolved",
        "correction_run_id": None,
    },
    "/api/v1/variant-groups/{group_id}/restore": {
        "id": "00000000-0000-0000-0000-000000000034",
        "pipeline_id": "00000000-0000-0000-0000-000000000033",
        "name": "baseline comparison",
        "description": None,
        "variants": [{"snapshot_id": "00000000-0000-0000-0000-000000000022", "name": "baseline"}],
        "selection_strategy": "weighted",
        "run_count": 0,
        "max_concurrent_runs": 5,
        "degraded_checks": False,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/variant-groups/{group_id}/run": {
        "run_id": "00000000-0000-0000-0000-000000000030",
        "variant_name": "baseline",
        "merged_payload": {"topic": "contract round-trip"},
    },
    "/api/v1/variant-groups/{group_id}/batch-run": {
        "runs": [
            {
                "run_id": "00000000-0000-0000-0000-000000000030",
                "variant_name": "baseline",
                "merged_payload": {"topic": "contract round-trip"},
            }
        ],
        "count": 1,
        "batch_id": "00000000-0000-0000-0000-000000000032",
        "has_checks": False,
    },
    # Populated nested rows, so both checkers reach the run and check shapes (a
    # freshly re-fired live batch has no check results yet).
    "/api/v1/variant-batches/{batch_id}/re-fire": {
        "batch_id": "00000000-0000-0000-0000-000000000032",
        "name": "baseline comparison",
        "pipeline_id": "00000000-0000-0000-0000-000000000033",
        "pipeline_name": None,
        "status": "pending",
        "created_at": "2026-01-02T03:04:05+00:00",
        "updated_at": "2026-01-02T03:04:05+00:00",
        "runs": [
            {
                "run_id": "00000000-0000-0000-0000-000000000030",
                "variant_name": "baseline",
                "snapshot_label": "00000000-0000-0000-0000-000000000034",
                "input_label": None,
                "run_status": "complete",
                "pass_rate": 0.5,
                "total_cost_usd": 0.25,
                "total_tokens": 42,
                "node_token_usage": {_RUN_START_NODE_ID: {"total_tokens": 42}},
                "check_results": [
                    {
                        "check_id": "00000000-0000-0000-0000-000000000035",
                        "node_id": None,
                        "passed": True,
                        "score": 1.0,
                        "detail": None,
                    }
                ],
                "node_outputs": None,
            }
        ],
    },
    # The evidence list is an array of ``EvidenceRowResponse``; the single read
    # carries one. A run/node-subject row is the case ADR 070 §4 bounds by its
    # parent run.
    "/api/v1/evidence": [
        {
            "id": "00000000-0000-0000-0000-000000000030",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "key": "run.started",
            "subject_type": "run",
            "subject_id": "00000000-0000-0000-0000-000000000004",
            "value": {"status": "started"},
            "observed_at": "2026-01-02T03:04:05Z",
            "producer_type": "runner",
            "producer_id": "00000000-0000-0000-0000-000000000031",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
            "action": None,
        },
    ],
    "/api/v1/evidence/{evidence_id}": {
        "id": "00000000-0000-0000-0000-000000000030",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "key": "run.started",
        "subject_type": "run",
        "subject_id": "00000000-0000-0000-0000-000000000004",
        "value": {"status": "started"},
        "observed_at": "2026-01-02T03:04:05Z",
        "producer_type": "runner",
        "producer_id": "00000000-0000-0000-0000-000000000031",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "action": None,
    },
    "/api/v1/runs/{run_id}": {
        "run_id": "00000000-0000-0000-0000-000000000004",
        "status": "complete",
        "pipeline_id": "00000000-0000-0000-0000-000000000010",
        "queue_priority": 5,
        "run_number": 1,
        "pipeline_name": "contract-roundtrip",
        "langgraph_thread_id": "contract-roundtrip-thread",
        "snapshot_id": "00000000-0000-0000-0000-000000000011",
        "snapshot_version": 1,
        "error_detail": None,
        "error_code": None,
        "cancel_reason": None,
        "cancelled_by": None,
        "known_fixes": [],
        "total_cost_usd": "0.000000",
        "token_consumption": None,
        "trace_id": None,
        "trace_url": None,
        "node_token_usage": None,
        "cost_breakdown": [],
        "warnings": [],
        "child_runs_cost_usd": "0.000000",
        "child_runs_count": 0,
        "aggregate_cost_usd": "0.000000",
        "created_at": "2026-01-02T03:04:05Z",
        "started_at": "2026-01-02T03:04:06Z",
        "completed_at": "2026-01-02T03:05:05Z",
        "run_classification": {"value": "no_delivery", "reason": "no_work"},
        "gate_fired": False,
        "blocked_partial_summary": None,
        "guardrail_summary": None,
        "seam_coverage": [],
        "legacy_agent_verdict": None,
        "trigger_type": "manual",
        "execution_origin": None,
        "provenance": None,
        "field_provenance": None,
        "agent_provenance": {
            "schema_version": 1,
            "pins": [
                {
                    "node_id": "00000000-0000-0000-0000-000000000020",
                    "agent_id": "00000000-0000-0000-0000-0000000000a2",
                    "agent_name": "PR Reviewer",
                    "agent_version_id": "00000000-0000-0000-0000-0000000000a1",
                    "agent_version_no": 3,
                    "parent_version_id": "00000000-0000-0000-0000-0000000000a3",
                    "kind": "harness",
                    "harness": "opencodev1",
                    "model_class": "builder",
                    "model_id": "router/builder",
                    "bootstrap_version_requirement": "farna-bootstrapper>=0.5.1",
                    "bootstrap_target": "opencodev1",
                    "resolved_digest": "a" * 64,
                    "bundle_digest": "b" * 64,
                    "capabilities": ["harness:opencodev1"],
                    "snippets": [
                        {
                            "field": "role",
                            "target_key": "role.review",
                            "snippet_id": "snip-1",
                            "snippet_version_id": "sv-1",
                            "kind": "role",
                            "slug": "reviewer",
                            "body_sha256": "d" * 64,
                            "origin": "version",
                            "version_id": "00000000-0000-0000-0000-0000000000a1",
                        }
                    ],
                    "files": [
                        {
                            "path": "skills/review/SKILL.md",
                            "sha256": "e" * 64,
                            "origin": "version",
                            "version_id": "00000000-0000-0000-0000-0000000000a1",
                        }
                    ],
                    "mcp_servers": [
                        {
                            "mcp_server_id": "mcp-1",
                            "tools_hash": "f" * 64,
                            "allowed_tools": ["read"],
                            "transport": "stdio",
                            "origin": "version",
                            "version_id": "00000000-0000-0000-0000-0000000000a1",
                        }
                    ],
                    "node_addendum_hash": "9" * 64,
                    "environment_profile_id": "00000000-0000-0000-0000-0000000000a4",
                    "environment_profile_scope_source": "node",
                    "environment_profile_runtime_digest": "c" * 64,
                    "provenance_class": "derived",
                }
            ],
            "observed": {
                "provenance_class": "observed",
                "run_status": "failed",
                "error_code": "bootstrap.digest_mismatch",
                "bootstrap_outcome": "failed",
                "bootstrap_failure": {"code": "bootstrap.digest_mismatch", "stage": "bootstrap"},
                "exit_codes": [{"node_id": "00000000-0000-0000-0000-000000000020", "exit_code": 78}],
            },
            "reported": {
                "provenance_class": "reported",
                "author": "agent",
                "outputs": [
                    {
                        "node_id": "00000000-0000-0000-0000-000000000020",
                        "status": "complete",
                        "summary": "Opened pull request",
                        "pr_url": "https://github.com/farnalabs/farna-control/pull/1",
                    }
                ],
            },
        },
        "capability_deltas": [
            {
                "port": "tracker",
                "contract_version": "1.0",
                "adapter_identifier": "linear",
                "adapter_version": "1",
                "capability": "work_item.list",
                "requirement": "optional",
                "reason": "declared degraded mode",
                "effect": "work-item listing is unavailable",
                "reference": "binding_snapshot.tracker:linear",
            },
        ],
        "binding_snapshot": {
            "schema_version": "1",
            "slots": [
                {
                    "slot": "model_endpoint",
                    "contract_version": "1.0",
                    "adapter_identifier": "model_endpoint/custom",
                    "adapter_version": "1",
                    "adapter_digest": "sha256:" + "a" * 64,
                    "manifest_digest": "sha256:" + "b" * 64,
                    "resolved_capabilities": ["completion.invoke"],
                    "capability_deltas": [],
                    "model_requested_classes": ["builder"],
                    "model_requested_identities": ["snapshot-model"],
                    "model_served_identities": [],
                    "model_identity_origins": ["node_model_class"],
                    "model_identity_provenance": {
                        "model_requested_classes": {
                            "provenance_class": "derived",
                            "method": "run_snapshot.graph_json.nodes.model_class",
                        },
                    },
                    "binding_config": {
                        "model_backends": [
                            {"model_backend_id": "backend-1", "model_id": "snapshot-model"},
                        ],
                    },
                },
            ],
        },
        "trigger_actor": "contract-roundtrip",
        "trigger_id": None,
        "heartbeat_at": None,
        "dispatcher": None,
        "dispatched_at": None,
        "dispatch_phase": None,
        "claim_count": None,
        "enqueue_failed_at": None,
        "execution_attempt_count": 1,
        "work_item_refs": [],
        "child_runs": [],
        "capacity": None,
        "input_payload": None,
        "workspace_inputs": None,
        "deadline_triage": None,
    },
    "/api/v1/runs/{run_id}/attempts": {
        "items": [
            {
                "attempt_index": 0,
                "started_at": "2026-01-02T03:04:05Z",
                "ended_at": "2026-01-02T03:05:05Z",
                "terminal_reason": "stall",
                "model_used": "contract-model",
                "error_code": "agent.stall",
            }
        ],
        "total": 1,
    },
    "/api/v1/runs/{run_id}/authored-values": {
        "run_id": "00000000-0000-0000-0000-0000000000a1",
        "pipeline_id": "00000000-0000-0000-0000-0000000000a2",
        "snapshot_id": "00000000-0000-0000-0000-0000000000a3",
        "snapshot_version": 1,
        "provenance": "run_snapshot",
        "nodes": {
            "00000000-0000-0000-0000-0000000000a4": {
                "agent_id": "00000000-0000-0000-0000-0000000000a5",
                "parameter_schema_id": "00000000-0000-0000-0000-0000000000a6",
                "parameter_set_id": "00000000-0000-0000-0000-0000000000a7",
                "resolved_values": {"allowed_files": ["README.md"]},
            }
        },
    },
    "/api/v1/runs/{run_id}/agent-activity": {
        "run_id": "00000000-0000-0000-0000-0000000000a1",
        "capture_scope": "metadata_and_configuration",
        "scope_note": AGENT_ACTIVITY_SCOPE_NOTE,
        "capture_degraded": False,
        "degraded_capture_count": 0,
        "degraded_capture_classes": [],
        "capability_deltas_unavailable": False,
        "configuration_snapshots": [
            {
                "capture_class": "configuration_snapshot",
                "captured_at": "2026-12-19T12:00:00Z",
                "schema_version": "1",
                "capture_degraded": False,
                "provenance": "observed",
                "fields": {
                    "snapshot_id": "00000000-0000-0000-0000-0000000000b1",
                    "pipeline_id": "00000000-0000-0000-0000-0000000000a1",
                    "provenance": "observed",
                    "configuration": {"trigger_type": "manual"},
                },
            }
        ],
        "governance_events": [],
        "tool_calls": [],
        "model_calls": [],
        "approvals": [
            {
                "capture_class": "approval",
                "captured_at": "2026-12-19T12:00:00Z",
                "schema_version": "1",
                "capture_degraded": False,
                "provenance": "attested",
                "fields": {"approval_id": "approval-1", "decision": "approved", "provenance": "attested"},
            }
        ],
        "policy_decisions": [],
        "capability_deltas": [
            {
                "port": "tracker",
                "contract_version": "1.0",
                "adapter_identifier": "linear",
                "adapter_version": "1",
                "capability": "work_item.list",
                "requirement": "optional",
                "reason": "The tracker binding is bound by issue reference and does not list work items.",
                "effect": "Ticket read, link and write remain available.",
                "reference": "binding_snapshot.tracker:linear",
            }
        ],
    },
    "/api/v1/runs/{run_id}/checks": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-000000000040",
                "run_id": "00000000-0000-0000-0000-000000000004",
                "node_id": None,
                "check_id": "00000000-0000-0000-0000-000000000041",
                "outcome": "pass",
                "passed": True,
                "score": 0.9,
                "detail": None,
                "error_code": None,
                "judge_confidence_kind": None,
                "evaluated_at": "2026-01-02T03:04:05Z",
                "resolution": "pending",
                "resolution_reason": None,
                "resolved_at": None,
                "resolved_by": None,
            },
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    # The changed ``get_run_logs`` handler masks a retained workspace tail at the
    # response boundary. The entry carries every required wire key; ``excerpt``
    # shows already-masked text, which is the shape the endpoint serves.
    "/api/v1/runs/{run_id}/logs": {
        "run_id": "00000000-0000-0000-0000-000000000004",
        "entries": [
            {
                "run_id": "00000000-0000-0000-0000-000000000004",
                "node_id": _RUN_START_NODE_ID,
                "attempt_key": "attempt-1",
                "source": "workspace_tail",
                "provenance": "observed",
                "witnessed_via": "e2b",
                "provider": "e2b",
                "provider_ref": "sandbox-0004",
                "recorded_at": "2026-01-02T03:04:05Z",
                "excerpt": "pushed with https://x-access-token:***@github.com/org/repo",
            },
        ],
    },
    # The changed ``get_run_events`` handler reads the durable run-event log.
    # The entry carries every required ``RunEventsResponse`` wire key: the run
    # id plus a ``RunEventItem`` array (``seq``, ``event_type``, ``payload``,
    # ``ts``).
    "/api/v1/runs/{run_id}/events": {
        "run_id": "00000000-0000-0000-0000-000000000004",
        "events": [
            {
                "seq": 1,
                "event_type": "node_started",
                "payload": {"node_id": _RUN_START_NODE_ID},
                "ts": "2026-01-02T03:04:05Z",
            },
            {
                "seq": 2,
                "event_type": "node.stdout_chunk",
                "payload": {"node_id": _RUN_START_NODE_ID, "chunk": "building\n"},
                "ts": "2026-01-02T03:04:06Z",
            },
        ],
    },
    "/api/v1/runs/{run_id}/workspace-events": [
        {
            "event": "created",
            "detail": "workspace ready",
            "timestamp": "2026-01-02T03:04:05Z",
        },
    ],
    # The changed upload handler returns the analysis of the extracted bundle.
    # ``pipeline_name`` and ``bundle_json`` are the required wire keys the
    # generated frontend type marks non-optional; the rest default to empty.
    "/api/v1/libraries/import/upload-zip": {
        "warnings": [],
        "pipeline_name": "Imported pipeline",
        "bundle_json": "{}",
        "resolved_schemas": [],
        "resolved_connectors": [],
        "resolved_model_backends": [],
        "name_conflicts": [],
        "available_teams": [],
    },
    "/api/v1/libraries/import/confirm": {
        "pipeline_id": "00000000-0000-0000-0000-000000000004",
        "pipeline_name": "Imported pipeline",
        "primitive_id": "00000000-0000-0000-0000-000000000005",
        "agent_count": 0,
        "edge_count": 0,
        "schema_count": 0,
        "agents": {},
        "schemas": {},
        "warnings": [],
        "connector_bindings": [],
    },
    "/api/v1/connectors/types": {
        "items": [{"id": "github", "display_name": "Github"}],
    },
    "/api/v1/connectors": _CONNECTOR_RESPONSE_SAMPLE,
    "post /api/v1/connectors": _CONNECTOR_RESPONSE_SAMPLE,
    # FAR-3808: the list wire shape, sharing the one connector response sample.
    "get /api/v1/connectors": {
        "items": [_CONNECTOR_RESPONSE_SAMPLE],
        "total": 1,
        "page": 1,
        "page_size": 20,
        "next_cursor": None,
        "has_more": False,
    },
    # FAR-3808: create returns the single ``ModelBackendResponse`` (201), not the
    # list envelope the bare ``/api/v1/model-backends`` key carries.
    "post /api/v1/model-backends": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-backend",
        "display_name": "Contract Backend",
        "provider": "openai",
        "model_id": "gpt-4",
        "has_credentials": True,
        "status": "active",
        "base_url": None,
        "default_params": {},
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "tier": "native",
        "fallback_backend_ids": None,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
        "validation_level": None,
        "pipeline_count": 0,
    },
    "/api/v1/model-backends/presets": {
        "items": [
            {
                "id": "openai",
                "provider": "openai",
                "display_name": "OpenAI",
                "default_model_id": "gpt-4",
                "description": "Hosted OpenAI models.",
                "api_key_docs_url": "https://platform.openai.com/api-keys",
                "default_params": {},
            },
        ],
        "base_url_providers": ["openai"],
    },
    "/api/v1/connectors/{connector_id}/code-source": {
        "provider": "github",
        "capabilities": ["list_repositories", "list_branches", "read_file"],
        "terminology": {
            "repository": "repository",
            "pull_request": "pull request",
            "review": "review",
        },
    },
    "/api/v1/connectors/{connector_id}/code-source/repositories": {
        "provider": "github",
        "items": [
            {
                "id": 10,
                "name": "owner/repo",
                "url": "https://github.com/owner/repo",
                "default_branch": "main",
                "commit_sha": None,
                "protected": None,
                "number": None,
                "title": None,
                "state": None,
                "source_branch": None,
                "target_branch": None,
            },
        ],
        "next_cursor": None,
        "limit": 50,
    },
    "/api/v1/connectors/{connector_id}/code-source/branches": {
        "provider": "github",
        "items": [
            {
                "id": None,
                "name": "main",
                "url": None,
                "default_branch": None,
                "commit_sha": "abc123",
                "protected": False,
                "number": None,
                "title": None,
                "state": None,
                "source_branch": None,
                "target_branch": None,
            },
        ],
        "next_cursor": None,
        "limit": 50,
    },
    "/api/v1/connectors/{connector_id}/code-source/pull-requests": {
        "provider": "github",
        "items": [
            {
                "id": 12,
                "name": None,
                "url": "https://github.com/owner/repo/pull/12",
                "default_branch": None,
                "commit_sha": None,
                "protected": None,
                "number": 12,
                "title": "Fix",
                "state": "open",
                "source_branch": "feature",
                "target_branch": "main",
            },
        ],
        "next_cursor": None,
        "limit": 50,
    },
    "/api/v1/connectors/{connector_id}/code-source/operations": {
        "operation": "get_repository",
        "result": {
            "id": 10,
            "name": "owner/repo",
            "url": "https://github.com/owner/repo",
            "default_branch": "main",
        },
    },
    "/api/v1/model-backends": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000a1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "contract-backend",
                "display_name": "Contract Backend",
                "provider": "openai",
                "model_id": "gpt-4",
                "has_credentials": True,
                "status": "active",
                "base_url": None,
                "default_params": {},
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "tier": "native",
                "fallback_backend_ids": None,
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": "2025-01-01T00:00:00Z",
                "validation_level": None,
                "pipeline_count": 2,
            },
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/model-backends/{backend_id}": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-backend",
        "display_name": "Contract Backend",
        "provider": "openai",
        "model_id": "gpt-4",
        "has_credentials": True,
        "status": "active",
        "base_url": None,
        "default_params": {},
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "tier": "native",
        "fallback_backend_ids": None,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
        "validation_level": None,
        "pipeline_count": 3,
    },
    "/api/v1/model-backends/{backend_id}/health-check": {
        "status": "healthy",
        "detail": None,
        "reason_code": None,
        "checked_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/runners/status": {
        "aggregate_state": "healthy",
        "engine_configured": True,
        "execution_engine_configured": True,
        "probe_interval_seconds": 30,
        "staleness_threshold_seconds": 120,
        "machines": [],
        "profiles": [],
        "concurrency": {
            "sandbox_concurrency_limit": None,
            "is_default": True,
            "preflight": {"state": "ok"},
        },
    },
    "/api/v1/runners/workspaces": {
        "folders": [
            {
                "id": "00000000-0000-0000-0000-0000000000e1",
                "name": "Default run directory",
                "path": "/home/runner/.farna-control/workspace",
                "read_only": False,
                "is_default": True,
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
        "capability": {
            "allowlist_enforced": True,
            "local_runner_available": False,
            "local_runner_state": "executor_missing",
            "default_workspace_exists": True,
            "local_supports_read_only": False,
            "docker_supports_read_only": True,
            "docker_engine_configured": False,
            "workspace_selection_field": "config_json.workspace_folder_id",
            "folders": [
                {
                    "id": "00000000-0000-0000-0000-0000000000e1",
                    "name": "Default run directory",
                    "read_only": False,
                    "is_default": True,
                }
            ],
        },
    },
    "post /api/v1/runners/workspaces": {
        "id": "00000000-0000-0000-0000-0000000000e2",
        "name": "Contract Roundtrip Workspace",
        "path": "/home/runner/work/farna-control/farna-control",
        "read_only": False,
        "is_default": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/runners/workspaces/capability": {
        "allowlist_enforced": True,
        "local_runner_available": False,
        "local_runner_state": "executor_missing",
        "default_workspace_exists": True,
        "local_supports_read_only": False,
        "docker_supports_read_only": True,
        "docker_engine_configured": False,
        "workspace_selection_field": "config_json.workspace_folder_id",
        "folders": [
            {
                "id": "00000000-0000-0000-0000-0000000000e1",
                "name": "Default run directory",
                "read_only": False,
                "is_default": True,
            }
        ],
    },
    "/api/v1/runners/workspaces/{folder_id}": {
        "id": "00000000-0000-0000-0000-0000000000e2",
        "name": "Contract Roundtrip Workspace",
        "path": "/home/runner/work/farna-control/farna-control",
        "read_only": False,
        "is_default": False,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/admin/air-gap/readiness": {
        "enabled": False,
        "categories": [
            {"category": "forge", "available": ["gitea", "gitlab"], "gap": None},
            {"category": "secrets", "available": [], "gap": "No curated in-perimeter secret manager."},
        ],
        "known_gaps": {"secrets": "No curated in-perimeter secret manager."},
    },
    "/api/v1/triggers/{trigger_id}/tracker/{provider}": {
        "run_id": "00000000-0000-0000-0000-0000000000a5",
        "status": "accepted",
    },
    "/api/v1/checks/{check_id}/policy-gate": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "check_id": "00000000-0000-0000-0000-0000000000c2",
        "action": "warn",
        "evaluation_mode": "automatic",
        "version": 2,
        "pre_version_raw": {"action": "warn", "evaluation_mode": "automatic"},
        "warnings": [],
        "enabled": True,
        "enabled_at": "2026-01-02T03:04:05Z",
        "disabled_at": None,
    },
    # FAR-2924: the activity-report read returns ``ActivityReportResponse``.
    # Every fact is a ``{value, provenance, source}`` object; the arrays carry
    # free-form per-run projections.
    "/api/v1/activity-reports": {
        "report": "activity",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "generated_at": "2026-01-08T00:00:00Z",
        "period": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-08T00:00:00Z"},
        "summary": {
            "total_runs": {"value": 0, "provenance": "derived", "source": "count of retained runs in the period"},
        },
        "runs": [],
        "changes": [],
        "failures": [],
        "refusals": [],
        "policy_stops": [],
        "escalations": [],
        "approvals": [],
        "gaps": [],
    },
    # FAR-2924: the scheduled export returns the created row's projection.
    "/api/v1/activity-reports/schedules": {
        "id": "00000000-0000-0000-0000-0000000000d1",
        "name": "Weekly activity report",
        "report_type": "activity",
        "cron_expression": "0 9 * * 1",
        "next_send_at": "2026-01-05T09:00:00Z",
        "active": True,
    },
    "/api/v1/admin/notifications/{webhook_id}/test": {
        "success": True,
        "status_code": 200,
        "response_body": "OK",
        "error": None,
    },
    "/api/v1/admin/sensitive/reveal": {
        "token": "00000000-0000-0000-0000-0000000000d1",
        "value": "revealed-value",
        "expires_in_seconds": 30,
    },
    # FAR-3009 changed the ``offset`` bound on these seven list reads; the
    # success wire shape is unchanged, so a minimal representative body pins it.
    "/api/v1/admin/search": {
        "results": [
            {
                "type": "pipeline",
                "id": "00000000-0000-0000-0000-0000000000e1",
                "title": "Contract Roundtrip Pipeline",
                "url": "/pipelines/00000000-0000-0000-0000-0000000000e1",
            }
        ],
        "total_by_type": {"pipeline": 1},
    },
    "/api/v1/analytics/export": {
        "items": [
            {
                "run_id": "00000000-0000-0000-0000-0000000000e2",
                "run_date": "2026-01-02",
                "trigger_type": "manual",
                "status": "complete",
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "offset": 0,
        "limit": 20,
    },
    "/api/v1/errors": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e3",
                "fingerprint": "contract-roundtrip-fingerprint",
                "status": "unresolved",
                "level_peak": "error",
                "count": 1,
                "first_seen": "2026-01-02T03:04:05Z",
                "last_seen": "2026-01-02T03:04:05Z",
                "sample_message": "Contract round-trip sample error",
            }
        ],
        "total": 1,
        "limit": 20,
        "offset": 0,
    },
    "/api/v1/errors/instance": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e4",
                "fingerprint": "contract-roundtrip-instance-fingerprint",
                "status": "unresolved",
                "level_peak": "error",
                "count": 1,
                "first_seen": "2026-01-02T03:04:05Z",
                "last_seen": "2026-01-02T03:04:05Z",
                "sample_message": "Contract round-trip instance error",
            }
        ],
        "total": 1,
        "limit": 20,
        "offset": 0,
    },
    "/api/v1/errors/instance/{error_id}": {
        "id": "00000000-0000-0000-0000-0000000000e4",
        "fingerprint": "contract-roundtrip-instance-fingerprint",
        "status": "unresolved",
        "level_peak": "error",
        "count": 1,
        "first_seen": "2026-01-02T03:04:05Z",
        "last_seen": "2026-01-02T03:04:05Z",
        "sample_event": None,
        "assigned_to": None,
    },
    "/api/v1/errors/instance/{error_id}/events": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e5",
                "level": "error",
                "message": "Contract round-trip instance event",
                "source": "backend",
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "limit": 20,
        "offset": 0,
    },
    "/api/v1/errors/notification-rules": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e6",
                "name": "Contract round-trip rule",
                "enabled": True,
                "condition_level": "error",
                "condition_min_count": 1,
                "condition_window_seconds": 300,
                "action_type": "in_app",
                "cooldown_seconds": 300,
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "limit": 20,
        "offset": 0,
    },
    "/api/v1/errors/{error_id}/events": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e7",
                "level": "error",
                "message": "Contract round-trip event",
                "source": "backend",
                "created_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "limit": 20,
        "offset": 0,
    },
    "/api/v1/admin/run-retention/candidates": {
        "runs": [
            {
                "id": "00000000-0000-0000-0000-0000000000e8",
                "created_at": "2026-01-02T03:04:05Z",
                "status": "complete",
                "pipeline_id": "00000000-0000-0000-0000-0000000000e9",
                "thread_id": "contract-roundtrip-thread",
                "estimated_bytes": 1024,
            }
        ],
        "total_count": 1,
        "total_estimated_bytes": 1024,
        "terminal_total": 1,
        "terminal_estimated_bytes": 1024,
        "estimate_degraded": False,
    },
    # FAR-2993 /me/assistant samples. ``/skills`` hosts a list read (get) and a
    # single-object create (post), so both are keyed by method; the bare key is
    # the create shape (it must exist for the two-set not-conflated check).
    "/api/v1/me/assistant/skills": {
        "id": "00000000-0000-0000-0000-0000000000f0",
        "name": "Contract round-trip skill",
        "description": "Created by the contract round-trip",
        "triggers": ["contract", "round-trip"],
        "body": "When asked, say hello.",
        "active": True,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/me/assistant/skills": [
        {
            "id": "00000000-0000-0000-0000-0000000000f0",
            "name": "Contract round-trip skill",
            "description": "Created by the contract round-trip",
            "triggers": ["contract", "round-trip"],
            "body": "When asked, say hello.",
            "active": True,
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
        }
    ],
    "/api/v1/me/assistant/skills/{skill_id}": {
        "id": "00000000-0000-0000-0000-0000000000f0",
        "name": "Contract round-trip skill",
        "description": "Created by the contract round-trip",
        "triggers": ["contract", "round-trip"],
        "body": "When asked, say hello.",
        "active": True,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/me/assistant/context-sources": [
        {
            "key": "workspace",
            "name": "Workspace",
            "description": "Shared workspace content",
            "source_mode": "always_on",
            "is_overridden": False,
        }
    ],
    "/api/v1/me/assistant/context-sources/{source_key}": [
        {
            "key": "workspace",
            "name": "Workspace",
            "description": "Shared workspace content",
            "source_mode": "tool",
            "is_overridden": True,
        }
    ],
    # FAR-3443 assistant capability and model backend configuration samples.
    "/api/v1/admin/assistant/config": {
        "system_prompt": "You are Assistant.",
        "additional_guidance": None,
        "access_list": {"user_ids": [], "team_ids": [], "org_roles": ["admin"]},
        "default_provider": "anthropic",
        "default_model": "claude-sonnet-4-20250514",
        "default_context_window": 200000,
        "allowed_providers": ["anthropic"],
        "allowed_models": ["claude-sonnet-4-20250514"],
        "model_backend_id": None,
    },
    "put /api/v1/admin/assistant/config": {
        "system_prompt": "You are Assistant.",
        "additional_guidance": None,
        "access_list": {"user_ids": [], "team_ids": [], "org_roles": ["admin"]},
        "default_provider": "anthropic",
        "default_model": "claude-sonnet-4-20250514",
        "default_context_window": 200000,
        "allowed_providers": ["anthropic"],
        "allowed_models": ["claude-sonnet-4-20250514"],
        "model_backend_id": None,
    },
    "/api/v1/admin/feature-flags/assistant-capability": {
        "stored_tier": "disabled",
        "effective_tier": "disabled",
        "hard_disabled": True,
        "capabilities": [],
        "tiers": [
            {"value": "disabled", "capabilities": []},
            {"value": "chat_only", "capabilities": ["chat"]},
            {"value": "ui_read", "capabilities": ["chat", "ui_read"]},
            {"value": "full", "capabilities": ["chat", "ui_read", "edit"]},
        ],
    },
    "put /api/v1/admin/feature-flags/assistant-capability": {
        "stored_tier": "disabled",
        "effective_tier": "disabled",
        "hard_disabled": True,
        "capabilities": [],
        "tiers": [
            {"value": "disabled", "capabilities": []},
            {"value": "chat_only", "capabilities": ["chat"]},
            {"value": "ui_read", "capabilities": ["chat", "ui_read"]},
            {"value": "full", "capabilities": ["chat", "ui_read", "edit"]},
        ],
    },
    "/api/v1/me/assistant/capabilities": {
        "tier": "disabled",
        "enabled": False,
        "capabilities": [],
        "ui_read": False,
        "edits": False,
    },
    "/api/v1/assistant/sessions/{session_id}/stream": {
        "event": "done",
        "data": {"message_id": "00000000-0000-0000-0000-0000000000f1"},
    },
    # The FERNET_KEY canonicalisation fix changed ``rotate_key``; its 202 body
    # is ``RotateKeyResponse``. A live call would start a real cross-org
    # re-encryption, so the wire shape is pinned deterministically here.
    "/api/v1/admin/rotation/rotate-key": {
        "status": "accepted",
        "task_id": "140000000000000",
        "message": "Key rotation started — all encrypted data will be re-encrypted with the new key",
    },
    # FAR-3073 changed ``admin_set_org_license``; its 200 body is
    # ``OrgLicenseResponse``. Pinned deterministically here because a live call
    # would need a real signed key and an existing org.
    "/api/v1/admin/orgs/{org_id}/license": {
        "has_license": True,
        "tier": "team",
        "features": ["sso"],
        "expires_at": "2027-01-02T03:04:05Z",
        "org_id": "00000000-0000-0000-0000-000000000001",
    },
    "/api/v1/admin/orgs": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Org",
                "slug": "contract-org",
                "plan_id": "team",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "member_count": 2,
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/admin/orgs/{org_id}": {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Org Renamed",
        "slug": "contract-org-renamed",
        "plan_id": None,
        "status": "active",
        "created_at": "2026-01-01T00:00:00Z",
        "member_count": 2,
    },
    "/api/v1/admin/orgs/{org_id}/members": {
        "items": [
            {
                "account_id": "00000000-0000-0000-0000-000000000002",
                "email": "member@example.com",
                "display_name": "Contract Member",
                "role": "runner",
                "is_active": True,
                "deactivated_at": None,
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/admin/orgs/{org_id}/members/{account_id}": {
        "account_id": "00000000-0000-0000-0000-000000000002",
        "email": "member@example.com",
        "display_name": "Contract Member",
        "role": "operator",
        "is_active": True,
        "deactivated_at": None,
    },
    "/api/v1/admin/orgs/{org_id}/members/{account_id}/restore": {
        "account_id": "00000000-0000-0000-0000-000000000002",
        "email": "member@example.com",
        "display_name": "Contract Member",
        "role": "runner",
        "is_active": True,
        "deactivated_at": None,
    },
    # FAR-3056 changed ``create_agent_endpoint``; its 201 body is
    # ``AgentResponse``. Every required wire key is present; optional fields
    # (``schema_profile``) are omitted so the declared shape is proven, and
    # ``template_id`` round-trips a real UUID rather than a silently-nulled null.
    "/api/v1/agents": {
        "id": "00000000-0000-0000-0000-000000000051",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Roundtrip Agent",
        "description": None,
        "is_executable": True,
        "input_schema_id": "00000000-0000-0000-0000-000000000052",
        "input_schema_version": "latest",
        "output_schema_id": "00000000-0000-0000-0000-000000000053",
        "output_schema_version": "latest",
        "prompt_template": "You are a contract round-trip agent.",
        "prompt_version_history": [],
        "model_backend_id": "00000000-0000-0000-0000-000000000054",
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": "00000000-0000-0000-0000-000000000055",
        "agent_commands": None,
        "kind": "inline_llm",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "diverged_from_source": False,
    },
    "/api/v1/agents/catalogue": {
        "items": [
            {
                "identifier": "persona-pull-request-reviewer",
                "name": "Pull Request Reviewer",
                "kind": "persona",
                "version": "1.0.0",
                "digest": "sha256:" + "a" * 64,
                "provenance_class": "observed",
                "description": "Reviews a pull request.",
                "prompt_template": "You review a pull request diff.",
                "agent_commands": None,
                "required_environment_capabilities": [],
                "connector_type_refs": [],
                "compatible_stack_tuples": ["python-uv-pytest"],
                "compatible_stack_names": ["Python with uv and pytest"],
                "required_capabilities": ["workspace.exec", "workspace.file.read", "pull_request.read"],
                "deprecated": False,
                "deprecation_notice": None,
                "replaced_by_version": None,
                "available_versions": [
                    {
                        "version": "1.0.0",
                        "digest": "sha256:" + "a" * 64,
                        "description": "Reviews a pull request.",
                        "required_environment_capabilities": [],
                        "compatible_stack_tuples": ["python-uv-pytest"],
                        "compatible_stack_names": ["Python with uv and pytest"],
                        "deprecated": False,
                        "deprecation_notice": None,
                        "replaced_by_version": None,
                    }
                ],
            }
        ],
        "total": 1,
    },
    "/api/v1/agents/catalogue/{identifier}/copy": {
        "id": "00000000-0000-0000-0000-000000000051",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Pull Request Reviewer",
        "description": "Reviews a pull request.",
        "is_executable": True,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "prompt_template": "You review a pull request diff.",
        "prompt_version_history": [],
        "model_backend_id": None,
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": None,
        "agent_commands": None,
        "kind": "inline_llm",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "catalogue_source": {
            "identifier": "persona-pull-request-reviewer",
            "version": "1.0.0",
            "digest": "sha256:" + "a" * 64,
            "provenance_class": "observed",
        },
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "diverged_from_source": False,
    },
    "/api/v1/pipelines/{pipeline_id}/catalogue-agents/{identifier}": {
        "pipeline_id": "00000000-0000-0000-0000-000000000052",
        "node_id": "00000000-0000-0000-0000-000000000053",
        "node_type": "agent",
        "agent": {
            "id": "00000000-0000-0000-0000-000000000051",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "name": "Specification Implementer",
            "description": "Implements a written specification.",
            "is_executable": True,
            "input_schema_id": None,
            "input_schema_version": None,
            "output_schema_id": None,
            "output_schema_version": None,
            "prompt_template": "You implement a written specification.",
            "prompt_version_history": [],
            "model_backend_id": None,
            "connector_type_refs": [],
            "checks": None,
            "retry_policy": {},
            "token_budget": None,
            "max_input_length": None,
            "library_id": None,
            "prompt_always_visible": False,
            "required_environment_capabilities": [],
            "template_id": None,
            "agent_commands": None,
            "kind": "inline_llm",
            "visibility": "org",
            "owner_team_id": None,
            "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            "catalogue_source": {
                "identifier": "persona-specification-implementer",
                "version": "1.0.0",
                "digest": "sha256:" + "b" * 64,
                "provenance_class": "observed",
            },
            "created_by": "00000000-0000-0000-0000-000000000002",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
            "diverged_from_source": False,
        },
    },
    # FAR-3177 admin route round-trip payloads (required keys + types,
    # validated against both the OpenAPI schema and the generated frontend
    # type). Multi-method paths also get a qualified "<method> <path>" key.
    "/api/v1/admin/billing/overview": {"plan_tier": "", "total_users": 0, "total_teams": 0, "total_pipelines": 0, "total_runs_this_month": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/dashboard/summary": {},  # FAR-3177 admin round-trip
    "/api/v1/admin/checks/dashboard": {"summary": {"total_results": 0, "passed": 0, "failed": 0, "pass_rate": 0, "total_definitions": 0}, "trend": [], "by_type": [], "coverage_gaps": [], "recent_results": []},  # FAR-3177 admin round-trip
    "/api/v1/admin/checks/okr-progress/{suite_id}": {"suite_id": "", "suite_name": "", "current_score": 0, "pass_threshold": 0, "trend": [], "trend_direction": "", "days_to_target": 0, "breach": False},  # FAR-3177 admin round-trip
    "/api/v1/admin/checks/regressions": {"alerts": [], "total_regressions": 0, "threshold": 0, "recent_window_ratio": 0, "lookback_days": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/hitl/overdue": {"claims": []},  # FAR-3177 admin round-trip
    "/api/v1/admin/org": {"id": "", "name": "", "slug": "", "created_at": ""},  # FAR-3177 admin round-trip
    "get /api/v1/admin/org": {"id": "", "name": "", "slug": "", "created_at": ""},
    "put /api/v1/admin/org": {"id": "", "name": "", "slug": "", "created_at": ""},
    "/api/v1/admin/publishers": {"items": [], "total": 0, "page": 0, "page_size": 0},  # FAR-3177 admin round-trip
    "get /api/v1/admin/publishers": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "post /api/v1/admin/publishers": {"id": "", "name": "", "contact_email": "", "public_key_hex": "", "trust_tier": "", "verified_since": "", "website_url": "", "created_at": "", "updated_at": ""},
    "/api/v1/admin/runs/retention": {"retention_days": 0},  # FAR-3177 admin round-trip
    "get /api/v1/admin/runs/retention": {"retention_days": 0},
    "put /api/v1/admin/runs/retention": {"retention_days": 0},
    "/api/v1/admin/runs/storage": {"total_runs": 0, "status_breakdown": {}, "estimated_saved_bytes": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/teams": {"items": [], "total": 0, "page": 0, "page_size": 0},  # FAR-3177 admin round-trip
    "get /api/v1/admin/teams": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "post /api/v1/admin/teams": {"id": "", "name": "", "description": "", "account_id": "", "created_at": ""},
    "/api/v1/admin/users": {"items": [], "total": 0, "page": 0, "page_size": 0},  # FAR-3177 admin round-trip
    "get /api/v1/admin/users": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "post /api/v1/admin/users": {"id": "", "email": "", "display_name": "", "org_role": ""},
    "/api/v1/admin/users/invitations": {"items": [], "total": 0, "page": 0, "page_size": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/org/regenerate-api-key": {},  # FAR-3177 admin round-trip
    "/api/v1/admin/purge": {},  # FAR-3177 admin round-trip
    "/api/v1/admin/purge/runs": {},  # FAR-3177 admin round-trip
    "/api/v1/admin/runs/purge": {"purged_count": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/teams/{team_id}/reassign-all": {"reassigned": 0},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/invite": {"id": "", "invite_url": "", "expires_at": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/{user_id}/deactivate": {"id": "", "email": "", "display_name": "", "org_role": "", "is_active": False, "is_system_admin": False, "auth_provider": "", "created_at": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/{user_id}/reactivate": {"id": "", "email": "", "display_name": "", "org_role": "", "is_active": False, "is_system_admin": False, "auth_provider": "", "created_at": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/{user_id}/reset-password": {"temporary_password": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/{user_id}/system-admin": {"id": "", "email": "", "display_name": "", "org_role": "", "is_active": False, "is_system_admin": True, "auth_provider": "", "created_at": ""},
    "/api/v1/admin/publishers/{publisher_id}": {"id": "", "name": "", "contact_email": "", "public_key_hex": "", "trust_tier": "", "verified_since": "", "website_url": "", "created_at": "", "updated_at": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/teams/{team_id}": {"id": "", "name": "", "account_id": "", "created_at": "", "member_count": 0, "owned_resource_count": 0, "updated_at": ""},  # FAR-3177 admin round-trip
    "/api/v1/admin/users/{user_id}": {"id": "", "email": "", "display_name": "", "org_role": "", "is_active": False, "is_system_admin": False, "auth_provider": "", "created_at": ""},  # FAR-3177 admin round-trip
    # FAR-3177 service-account lifecycle round-trip payloads (required keys +
    # types, validated against both the OpenAPI schema and the generated
    # frontend type). The list read shares its path with the create POST, so
    # each also gets a qualified "<method> <path>" key.
    "/api/v1/service-accounts": {"items": [], "total": 0, "page": 1, "page_size": 20},
    "get /api/v1/service-accounts": {"items": [], "total": 0, "page": 1, "page_size": 20},
    "post /api/v1/service-accounts": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "name": "contract-roundtrip-service-account",
        "kind": "service",
        "role": "operator",
        "active": True,
        "decommissioned_at": None,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/service-accounts/{service_account_id}": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "name": "contract-roundtrip-service-account",
        "kind": "service",
        "role": "operator",
        "active": True,
        "decommissioned_at": None,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/service-accounts/{service_account_id}/decommission": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "decommissioned_at": "2026-01-02T03:04:05Z",
        "revoked_keys": 0,
        "team_memberships_removed": 0,
    },
    "/api/v1/service-accounts/{service_account_id}/keys": {
        "id": "00000000-0000-0000-0000-0000000000c2",
        "name": "contract-roundtrip-service-key",
        "role": "operator",
        "key_value": "mk_contract_roundtrip_key_value",
        "lookup_prefix": "mk_abc123",
        "created_at": "2026-01-02T03:04:05Z",
        "owner_account_id": "00000000-0000-0000-0000-0000000000c1",
        "scope": "org",
        "grants": None,
    },
    # FAR-3311/FAR-3312 org feature-flag governance + plan bootstrap. The list
    # read wraps one ``OrgFeatureFlagItem``; the PUT and DELETE share the bare
    # path key because both serve the same single-item body.
    "/api/v1/admin/org/feature-flags": {
        "flags": [
            {
                "name": "assistant",
                "description": "The assistant surface",
                "enabled": True,
                "overridden": False,
                "default": True,
            }
        ]
    },
    "/api/v1/admin/org/feature-flags/{flag_name}": {
        "name": "assistant",
        "description": "The assistant surface",
        "enabled": True,
        "overridden": True,
        "default": True,
    },
    # FAR-3341 changed the human-linked MCP HITL authority read and write to
    # resolve the flag through the single resolver; the wire shape is
    # ``McpAuthorityResponse``.
    "/api/v1/admin/org/mcp-human-linked-hitl-authority": {
        "enabled": False,
        "overridden": False,
    },
    "put /api/v1/admin/org/mcp-human-linked-hitl-authority": {
        "enabled": True,
        "overridden": True,
    },
    # The system-admin flag readers. Both serve an inline ``dict[str, Any]``
    # body (no named schema), so the contract-only sample pins the shape the
    # handler builds. Only the GET is sampled on the ``{flag_name}`` path, so
    # the bare path key carries the single-flag body the GET serves.
    "/api/v1/admin/feature-flags": {
        "license": {"tier": "community", "has_license_key": False, "is_valid": False},
        "dev_mode": False,
        "flags": [
            {
                "name": "sso",
                "description": "Single sign-on",
                "tier": "team",
                "currently_active": False,
                "depends_on": None,
            }
        ],
        "would_activate": [
            {"name": "sso", "description": "Single sign-on", "tier": "team", "depends_on": None},
        ],
    },
    "/api/v1/admin/feature-flags/{flag_name}": {
        "name": "sso",
        "description": "Single sign-on",
        "tier": "team",
        "currently_active": False,
        "depends_on": None,
    },
    # FAR-3323: the org-toggle PUT shares the ``{flag_name}`` path with the GET
    # but additionally reports ``overridden``; the instance-availability PUT
    # returns the named ``InstanceAvailabilityResponse``.
    "put /api/v1/admin/feature-flags/{flag_name}": {
        "name": "sso",
        "description": "Single sign-on",
        "tier": "team",
        "currently_active": True,
        "depends_on": None,
        "overridden": True,
    },
    "/api/v1/admin/feature-flags/{flag_name}/instance-availability": {
        "name": "sso",
        "available": True,
    },
    # FAR-3345: both org-override handlers serve the same inline two-key body
    # (legacy boolean + canonical position), so one representative payload pins
    # the deterministic contract for GET and PUT.
    "/api/v1/admin/feature-flags/{flag_name}/org-override": {
        "override": True,
        "position": "available",
    },
    "/api/v1/runs/{run_id}/detection-only-outputs": {
        "run_id": "00000000-0000-0000-0000-0000000000a1",
        "detection_only": True,
        "label": "detection-only",
        "provenance_class": "reported",
        "disclosure": DETECTION_ONLY_DISCLOSURE,
        "outputs": [
            {
                "id": "00000000-0000-0000-0000-0000000000b1",
                "run_id": "00000000-0000-0000-0000-0000000000a1",
                "source_kind": "in_harness_hook",
                "source_name": "pre-commit",
                "output": {"violations": 1},
                "summary": "Hook reported one finding.",
                "author": "harness-runner",
                "provenance_class": "reported",
                "detection_only": True,
                "label": "detection-only",
                "recorded_at": "2026-12-19T12:00:00Z",
            }
        ],
    },
    "/api/v1/workspace-rules": {
        "stack_tuple": "python-uv-pytest",
        "repository_source": {
            "url": "https://github.com/farnalabs/farna-control",
            "ref": "main",
            "files": [{"path": ".farna/resources/rules/house.md", "content": "House rule."}],
            "provenance_class": "reported",
            "detection_only": True,
            "label": "detection-only",
        },
        "compiled_artefact": {
            "stack_tuple": "python-uv-pytest",
            "source_digest": "sha256:" + "a" * 64,
            "digest": "sha256:" + "b" * 64,
            "source_digests": [{"path": ".farna/resources/rules/house.md", "digest": "sha256:" + "c" * 64}],
            "documents": [{"target_path": "AGENTS.md"}],
            "read_only": True,
            "provenance_class": "reported",
            "detection_only": True,
            "label": "detection-only",
        },
        "compiled_at": "2026-12-24T12:00:00Z",
        "drift": {
            "state": "in_sync",
            "label": "In sync",
            "source_digest": "sha256:" + "a" * 64,
            "compiled_digest": "sha256:" + "b" * 64,
            "detail": "repository rule source and compiled rule artefact are in sync",
        },
        "projected_files": [
            {
                "path": "AGENTS.md",
                "content": "House rule.",
                "content_digest": "sha256:" + "d" * 64,
                "author": "python-workspace-rules",
                "provenance_class": "reported",
                "detection_only": True,
                "label": "detection-only",
            }
        ],
        "detection_only_outputs": [],
        "provenance": {
            "provenance_class": "reported",
            "author": "python-workspace-rules",
            "detection_only": True,
            "label": "detection-only",
        },
        "provenance_class": "reported",
        "detection_only": True,
        "label": "detection-only",
        "disclosure": DETECTION_ONLY_DISCLOSURE,
    },
    "/api/v1/runs/{run_id}/workspace-rules": {
        "run_id": "00000000-0000-0000-0000-0000000000a1",
        "slot": "rules_projection",
        "compiled_artefact_digest": "sha256:" + "b" * 64,
        "snapshot_available": True,
        "resolved_from": "run_snapshot",
        "digest_provenance": "derived",
        "provenance_class": "reported",
        "detection_only": True,
        "label": "detection-only",
        "disclosure": DETECTION_ONLY_DISCLOSURE,
    },
    "/api/v1/plan": {
        "license": {"tier": "community"},
        "dev_mode": False,
        "flags": [
            {
                "name": "assistant",
                "description": "The assistant surface",
                "tier": "community",
                "currently_active": True,
                "source": "default",
            }
        ],
        "entitlements": [
            {
                "key": "identity",
                "name": "Identity",
                "description": "Single sign-on and user lifecycle",
                "granted": True,
                "flags": ["assistant"],
            }
        ],
    },
    # Deterministic response samples for the check rename sweep
    # (FAR-3306/FAR-3307). Every required wire key the OpenAPI schema and the
    # generated frontend type mark non-optional is present.
    "/api/v1/agents/{agent_id}/prompts": [],
    "/api/v1/agents/{agent_id}/prompts/{version}": {
        "version": "1",
        "template": "contract-roundtrip",
        "created_at": "2026-01-02T03:04:05Z",
        "notes": "contract-roundtrip",
    },
    "/api/v1/check-coverage-gap": {},
    "/api/v1/check-datasets": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "get /api/v1/check-datasets": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "/api/v1/check-datasets/{dataset_id}": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "version": 0,
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "visibility": "contract-roundtrip",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
    },
    "/api/v1/check-suites": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "get /api/v1/check-suites": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "/api/v1/check-suites/{suite_id}": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "version": 0,
        "visibility": "contract-roundtrip",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
    },
    "get /api/v1/checks": {"items": [], "total": 0, "page": 0, "page_size": 0},
    "/api/v1/checks/coverage": {},
    "/api/v1/checks/findings/{finding_id}": {},
    "/api/v1/checks/leaderboard": {},
    "/api/v1/checks/{check_id}": {},
    "/api/v1/checks/{check_id}/acceptance-rate": {"check_id": "00000000-0000-0000-0000-0000000000a1", "acceptance_rate": 0, "total_resolved": 0},
    "/api/v1/checks/{check_id}/mute-policy": {
        "check_id": "00000000-0000-0000-0000-0000000000a1",
        "should_mute": False,
        "acceptance_rate": 0,
        "total_outcomes": 0,
        "reason": "contract-roundtrip",
        "is_muted": False,
    },
    "get /api/v1/checks/{check_id}/mute-policy": {
        "check_id": "00000000-0000-0000-0000-0000000000a1",
        "should_mute": False,
        "acceptance_rate": 0,
        "total_outcomes": 0,
        "reason": "contract-roundtrip",
        "is_muted": False,
    },
    "/api/v1/checks/{check_id}/timeseries": {},
    "/api/v1/compliance/evidence-index": {
        "pack_version": "1",
        "pack_content_hash": "contract-roundtrip-hash",
        "pack_published_at": "2026-01-02T03:04:05Z",
        "generated_at": "2026-01-02T03:04:05Z",
        "period_from": None,
        "period_to": None,
        "product_version": "contract-roundtrip",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "framework_ids": [],
        "coverage": {},
        "complete": False,
        "missing_artifact_types": [],
        "artifacts": [],
    },
    "/api/v1/dashboard/summary": {},
    "/api/v1/dashboard/trends": {},
    "/api/v1/feedback/proposals": {},
    "/api/v1/guardrails/config": {"config_yaml": "version: 1\n", "status": "contract-roundtrip"},
    "/api/v1/guardrails/config/drift": {"status": "contract-roundtrip"},
    "/api/v1/variant-groups/batches/{batch_id}/compare": {"batch_id": "00000000-0000-0000-0000-0000000000a1", "has_checks": False},
    "/api/v1/agents/{agent_id}": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "description": None,
        "is_executable": False,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "prompt_template": "contract-roundtrip",
        "prompt_version_history": [],
        "model_backend_id": None,
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": None,
        "agent_commands": None,
        "kind": "inline_llm",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "contract-roundtrip",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "diverged_from_source": False,
    },
    "patch /api/v1/checks/{check_id}/mute-policy": {"check_id": "00000000-0000-0000-0000-0000000000a1", "is_muted": False},
    "/api/v1/checks/{check_id}/policy-gate/toggle": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "check_id": "00000000-0000-0000-0000-0000000000a1",
        "action": "contract-roundtrip",
        "version": 0,
        "enabled": False,
        "evaluation_mode": "contract-roundtrip",
    },
    "/api/v1/agents/{agent_id}/prompts/{version}/apply": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "description": None,
        "is_executable": False,
        "input_schema_id": None,
        "input_schema_version": None,
        "output_schema_id": None,
        "output_schema_version": None,
        "prompt_template": "contract-roundtrip",
        "prompt_version_history": [],
        "model_backend_id": None,
        "connector_type_refs": [],
        "checks": None,
        "retry_policy": {},
        "token_budget": None,
        "max_input_length": None,
        "library_id": None,
        "prompt_always_visible": False,
        "required_environment_capabilities": [],
        "template_id": None,
        "agent_commands": None,
        "kind": "inline_llm",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "contract-roundtrip",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "diverged_from_source": False,
    },
    "/api/v1/agents/{agent_id}/prompts/rollback/{version}": {
        "agent": {
            "id": "00000000-0000-0000-0000-0000000000a1",
            "organisation_id": "00000000-0000-0000-0000-0000000000a1",
            "name": "contract-roundtrip",
            "description": None,
            "is_executable": False,
            "input_schema_id": None,
            "input_schema_version": None,
            "output_schema_id": None,
            "output_schema_version": None,
            "prompt_template": "contract-roundtrip",
            "prompt_version_history": [],
            "model_backend_id": None,
            "connector_type_refs": [],
            "checks": None,
            "retry_policy": {},
            "token_budget": None,
            "max_input_length": None,
            "library_id": None,
            "prompt_always_visible": False,
            "required_environment_capabilities": [],
            "template_id": None,
            "agent_commands": None,
            "kind": "inline_llm",
            "visibility": "org",
            "owner_team_id": None,
            "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            "created_by": "contract-roundtrip",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
            "diverged_from_source": False,
        },
        "message": "contract-roundtrip",
    },
    "/api/v1/agents/{agent_id}/prompts/{version}/optimize": {
        "suggested_prompt": "contract-roundtrip",
        "rationale": "contract-roundtrip",
        "analysis": "contract-roundtrip",
        "version": "1",
    },
    "post /api/v1/check-datasets": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "version": 0,
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "visibility": "contract-roundtrip",
    },
    "post /api/v1/check-suites": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "version": 0,
        "visibility": "contract-roundtrip",
    },
    "/api/v1/checks": {},
    "/api/v1/checks/compare": {},
    "/api/v1/checks/findings/{finding_id}/resolve": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "finding_id": "00000000-0000-0000-0000-0000000000a1",
        "finding_source": "contract-roundtrip",
        "check_id": "00000000-0000-0000-0000-0000000000a1",
        "resolution": "contract-roundtrip",
    },
    "/api/v1/checks/from-run": {},
    "/api/v1/checks/{check_id}/mute-policy/unmute": {"check_id": "00000000-0000-0000-0000-0000000000a1", "is_muted": False},
    "/api/v1/feedback/proposals/{record_id}/publish": {},
    "/api/v1/feedback/{record_id}/detect-gap": {},
    "/api/v1/guardrails/config/apply": {
        "applied": False,
        "hash": "contract-roundtrip-hash",
        "applied_at": "2026-01-02T03:04:05Z",
        "status": "contract-roundtrip",
    },
    "/api/v1/guardrails/config/drift/check": {"status": "contract-roundtrip"},
    "/api/v1/guardrails/config/import": {
        "imported": False,
        "hash": "contract-roundtrip-hash",
        "applied_at": "2026-01-02T03:04:05Z",
        "status": "contract-roundtrip",
    },
    "/api/v1/guardrails/config/propose": {"proposed": False, "hash": "contract-roundtrip-hash", "diff": [], "status": "contract-roundtrip"},
    "/api/v1/guardrails/config/reject": {"rejected": False, "status": "contract-roundtrip"},
    "/api/v1/pipelines/{pipeline_id}/quality-report": {"period": {}, "summary": {}, "week_over_week": {}, "trend": [], "check_breakdown": {}, "deliveries": []},
    "/api/v1/runs/{run_id}/guardrail-override": {"run_id": "00000000-0000-0000-0000-0000000000a1", "status": "contract-roundtrip", "action": "contract-roundtrip"},
    "/api/v1/lifecycle-maps": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/lifecycle-maps": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000a1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "contract-roundtrip",
                "description": None,
                "owner_team_id": None,
                "visibility": "org",
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "version": 1,
                "content_json": {},
                "archived_at": None,
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/lifecycle-maps": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/lifecycle-maps/import": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "post /api/v1/lifecycle-maps/import": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/libraries/{primitive_id}/create-lifecycle-map": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "post /api/v1/libraries/{primitive_id}/create-lifecycle-map": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "version": 1,
        "content_json": {},
        "archived_at": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/system-maps": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000a1",
                "organisation_id": "00000000-0000-0000-0000-0000000000a1",
                "name": "contract-roundtrip",
                "description": None,
                "owner_team_id": None,
                "visibility": "org",
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "default_map": False,
                "published_revision_id": None,
                "account_id": "00000000-0000-0000-0000-0000000000a1",
                "updated_by": None,
                "deleted_at": None,
                "deleted_by": None,
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "get /api/v1/system-maps": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000a1",
                "organisation_id": "00000000-0000-0000-0000-0000000000a1",
                "name": "contract-roundtrip",
                "description": None,
                "owner_team_id": None,
                "visibility": "org",
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "default_map": False,
                "published_revision_id": None,
                "account_id": "00000000-0000-0000-0000-0000000000a1",
                "updated_by": None,
                "deleted_at": None,
                "deleted_by": None,
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/system-maps": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "description": None,
        "owner_team_id": None,
        "visibility": "org",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "default_map": False,
        "published_revision_id": None,
        "account_id": "00000000-0000-0000-0000-0000000000a1",
        "updated_by": None,
        "deleted_at": None,
        "deleted_by": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/system-maps/discover": {
        "sources_inspected": [],
        "node_count": 0,
        "edge_count": 0,
        "inferred_nodes": [],
        "inferred_edges": [],
        "skipped": [],
        "warnings": [],
        "draft_map_id": "00000000-0000-0000-0000-0000000000a1",
        "draft_revision_id": "00000000-0000-0000-0000-0000000000a1",
        "draft_revision_number": 0,
        "published": False,
    },
    "/api/v1/system-maps/{map_id}/revisions": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "organisation_id": "00000000-0000-0000-0000-0000000000a1",
        "system_map_id": "00000000-0000-0000-0000-0000000000a1",
        "revision_number": 0,
        "status": "contract-roundtrip",
        "content_json": {},
        "published_at": None,
        "deleted_at": None,
        "deleted_by": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/variant-groups": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "pipeline_id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "description": None,
        "variants": [],
        "selection_strategy": "contract-roundtrip",
        "run_count": 0,
        "max_concurrent_runs": 0,
        "degraded_checks": False,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/checks/suites/{suite_id}/alerting": {
        "suite_id": "00000000-0000-0000-0000-0000000000a1",
        "baseline_window": None,
        "minimum_delta": None,
        "cooldown": None,
    },
    "/api/v1/variant-groups/{group_id}": {
        "id": "00000000-0000-0000-0000-0000000000a1",
        "pipeline_id": "00000000-0000-0000-0000-0000000000a1",
        "name": "contract-roundtrip",
        "description": None,
        "variants": [],
        "selection_strategy": "contract-roundtrip",
        "run_count": 0,
        "max_concurrent_runs": 0,
        "degraded_checks": False,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/agents": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-000000000051",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Roundtrip Agent",
                "description": None,
                "is_executable": True,
                "input_schema_id": "00000000-0000-0000-0000-000000000052",
                "input_schema_version": "latest",
                "output_schema_id": "00000000-0000-0000-0000-000000000053",
                "output_schema_version": "latest",
                "prompt_template": "You are a contract round-trip agent.",
                "prompt_version_history": [],
                "model_backend_id": "00000000-0000-0000-0000-000000000054",
                "connector_type_refs": [],
                "checks": None,
                "retry_policy": {},
                "token_budget": None,
                "max_input_length": None,
                "library_id": None,
                "prompt_always_visible": False,
                "required_environment_capabilities": [],
                "template_id": None,
                "agent_commands": None,
                "kind": "inline_llm",
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
                "diverged_from_source": False,
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/agents/{agent_id}/versions": {
        "id": "00000000-0000-0000-0000-000000000061",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "agent_id": "00000000-0000-0000-0000-000000000051",
        "version_no": 1,
        "status": "draft",
        "kind": "harness",
        "source": "authored",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/agents/{agent_id}/versions": {"items": [], "total": 0, "has_more": False},
    "/api/v1/agents/{agent_id}/versions/{version_id}": {
        "id": "00000000-0000-0000-0000-000000000061",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "agent_id": "00000000-0000-0000-0000-000000000051",
        "version_no": 1,
        "status": "draft",
        "kind": "harness",
        "source": "authored",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/agents/{agent_id}/versions/{version_id}/publish": {
        "id": "00000000-0000-0000-0000-000000000061",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "agent_id": "00000000-0000-0000-0000-000000000051",
        "version_no": 1,
        "status": "published",
        "kind": "harness",
        "source": "authored",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/agents/{agent_id}/versions/{version_id}/archive": {
        "id": "00000000-0000-0000-0000-000000000061",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "agent_id": "00000000-0000-0000-0000-000000000051",
        "version_no": 1,
        "status": "archived",
        "kind": "harness",
        "source": "authored",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/agents/{agent_id}/versions/{version_id}/preview": {
        "resolved_json": {},
        "resolved_digest": "a" * 64,
        "bundle_digest": "b" * 64,
        "provenance": {},
    },
    "/api/v1/agents/{agent_id}/export": {
        "agent_id": "00000000-0000-0000-0000-000000000051",
        "agent_version_id": "00000000-0000-0000-0000-000000000061",
        "version_no": 1,
        "format": "farna",
        "bundle_digest": "b" * 64,
        "files": [],
        "provenance": {
            "source": "authored",
            "agent_version": {"id": "00000000-0000-0000-0000-000000000061", "version": 1},
            "snippets": [{"id": "00000000-0000-0000-0000-000000000072", "version": 1}],
        },
        "snippets": [
            {
                "id": "00000000-0000-0000-0000-000000000072",
                "slug": "review-guidance",
                "kind": "guidance",
                "version": 1,
                "body": "Review changes carefully.\n",
                "body_sha256": "c" * 64,
                "config_json": {},
            }
        ],
    },
    "/api/v1/agent-versions/{version_id}/bundle": {
        "schemaVersion": 1,
        "agentId": "00000000-0000-0000-0000-000000000051",
        "agentVersionId": "00000000-0000-0000-0000-000000000061",
        "harness": "opencodev1",
        "personaId": "builder",
        "modelId": "gpt-4o-mini",
        "files": [{"path": "personas/builder.yaml", "content": "name: builder\n"}],
    },
    "/api/v1/pipeline-folders": {
        "id": "00000000-0000-0000-0000-000000000071",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Delivery",
        "parent_id": None,
        "sort_order": 0,
        "account_id": "00000000-0000-0000-0000-0000000000a1",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/pipeline-folders": [
        {
            "id": "00000000-0000-0000-0000-000000000071",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "name": "Delivery",
            "parent_id": None,
            "sort_order": 0,
            "account_id": "00000000-0000-0000-0000-0000000000a1",
            "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
        }
    ],
    "/api/v1/schema-folders": {
        "id": "00000000-0000-0000-0000-000000000071",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Events",
        "parent_id": None,
        "sort_order": 0,
        "account_id": "00000000-0000-0000-0000-0000000000a1",
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/schema-folders": [
        {
            "id": "00000000-0000-0000-0000-000000000071",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "name": "Events",
            "parent_id": None,
            "sort_order": 0,
            "account_id": "00000000-0000-0000-0000-0000000000a1",
            "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
        }
    ],
    "/api/v1/snippet-folders": {
        "id": "00000000-0000-0000-0000-000000000071",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Review guidance",
        "parent_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/snippet-folders": [
        {
            "id": "00000000-0000-0000-0000-000000000071",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "name": "Review guidance",
            "parent_id": None,
            "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
        }
    ],
    "/api/v1/snippet-folders/{folder_id}": {
        "id": "00000000-0000-0000-0000-000000000071",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Review guidance",
        "parent_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/snippets": {
        "id": "00000000-0000-0000-0000-000000000081",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "folder_id": None,
        "name": "House style",
        "slug": "house-style",
        "kind": "role",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "tags": [],
        "latest_version": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/snippets": {
        "items": [],
        "total": 0,
        "next_cursor": None,
        "has_more": False,
    },
    "/api/v1/snippets/{snippet_id}": {
        "id": "00000000-0000-0000-0000-000000000081",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "folder_id": None,
        "name": "House style",
        "slug": "house-style",
        "kind": "role",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "tags": [],
        "latest_version": None,
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/snippets/{snippet_id}/tags": {
        "snippet_id": "00000000-0000-0000-0000-000000000081",
        "tags": [],
    },
    "/api/v1/snippets/{snippet_id}/versions": {
        "id": "00000000-0000-0000-0000-000000000082",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "snippet_id": "00000000-0000-0000-0000-000000000081",
        "version_no": 1,
        "body": "Review the diff first.\n",
        "body_sha256": "a" * 64,
        "config_json": {},
        "created_by": None,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/snippets/{snippet_id}/versions": {
        "items": [],
        "total": 0,
        "next_cursor": None,
        "has_more": False,
    },
    "post /api/v1/snippets/{snippet_id}/versions": {
        "id": "00000000-0000-0000-0000-000000000082",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "snippet_id": "00000000-0000-0000-0000-000000000081",
        "version_no": 1,
        "body": "Review the diff first.\n",
        "body_sha256": "a" * 64,
        "config_json": {},
        "created_by": None,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/snippets/{snippet_id}/versions/{version}": {
        "id": "00000000-0000-0000-0000-000000000082",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "snippet_id": "00000000-0000-0000-0000-000000000081",
        "version_no": 1,
        "body": "Review the diff first.\n",
        "body_sha256": "a" * 64,
        "config_json": {},
        "created_by": None,
        "created_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/tags": {
        "id": "00000000-0000-0000-0000-000000000091",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "python",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "get /api/v1/tags": [
        {
            "id": "00000000-0000-0000-0000-000000000091",
            "organisation_id": "00000000-0000-0000-0000-000000000001",
            "name": "python",
            "created_at": "2026-01-02T03:04:05Z",
            "updated_at": "2026-01-02T03:04:05Z",
        }
    ],
    # FAR-3668 contract-only samples for the handlers it changed.
    "get /api/v1/composite-templates": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000c1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Template",
                "description": None,
                "sub_pipeline_graph_json": {"nodes": [], "edges": []},
                "parameter_ports_json": [],
                "input_schema_id": None,
                "output_schema_id": None,
                "parameter_schema_id": None,
                "version": "1.0.0",
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "/api/v1/composite-templates/{template_id}": {
        "id": "00000000-0000-0000-0000-0000000000c1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Template",
        "description": None,
        "sub_pipeline_graph_json": {"nodes": [], "edges": []},
        "parameter_ports_json": [],
        "input_schema_id": None,
        "output_schema_id": None,
        "parameter_schema_id": None,
        "version": "1.0.0",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/runs/{run_id}/work-items/enrichment": {"items": []},
    "/api/v1/runs/{run_id}/schema-enforcement": {},
    "/api/v1/runs/{run_id}/tool-events": {
        "status": "accepted",
        "call_id": "call-1",
        "seq": 1,
        "provenance": "reported",
        "witnessed_via": "opencode@1.2.3/plugin@abc123",
        "stream_unavailable": False,
    },
    "/api/v1/schemas": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000d1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Schema",
                "description": None,
                "abstract_name": None,
                "folder_id": None,
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
                "deprecated": False,
                "deprecated_at": None,
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/schemas": {
        "id": "00000000-0000-0000-0000-0000000000d1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Schema",
        "description": None,
        "abstract_name": None,
        "folder_id": None,
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "deprecated": False,
        "deprecated_at": None,
    },
    "/api/v1/schemas/{schema_id}": {
        "id": "00000000-0000-0000-0000-0000000000d1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Schema",
        "description": None,
        "abstract_name": None,
        "folder_id": None,
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "deprecated": False,
        "deprecated_at": None,
    },
    "/api/v1/schemas/{schema_id}/versions": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "schema_id": "00000000-0000-0000-0000-0000000000d1",
                "version": "1.0.0",
                "version_number": 1,
                "definition_json": {"type": "object"},
                "published": False,
                "created_by": "00000000-0000-0000-0000-000000000002",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/schemas/{schema_id}/versions": {
        "id": "00000000-0000-0000-0000-0000000000e1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "schema_id": "00000000-0000-0000-0000-0000000000d1",
        "version": "1.0.0",
        "version_number": 1,
        "definition_json": {"type": "object"},
        "published": False,
        "created_by": "00000000-0000-0000-0000-000000000002",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    # FAR-2042 judge-backend registry payloads. GET and POST share
    # ``/api/v1/judge-backends`` with different response shapes, so each
    # declares a qualified ``"<method> <path>"`` key; the bare path key carries
    # the list shape for the path-keyed contract checks.
    "/api/v1/judge-backends": {"items": [_JUDGE_BACKEND_RESPONSE_SAMPLE], "total": 1},
    "get /api/v1/judge-backends": {"items": [_JUDGE_BACKEND_RESPONSE_SAMPLE], "total": 1},
    "post /api/v1/judge-backends": _JUDGE_BACKEND_RESPONSE_SAMPLE,
    "/api/v1/judge-backends/{backend_id}": _JUDGE_BACKEND_RESPONSE_SAMPLE,
    "/api/v1/judge-backends/{backend_id}/probe": {"ok": True, "detail": "linked model backend 'stub' is active"},
    "/api/v1/judge-backends/{backend_id}/activate": _JUDGE_BACKEND_RESPONSE_SAMPLE,
    # FAR-3679 definition workspace containment samples.
    "get /api/v1/external-agents": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract External Agent",
                "runtime_kind": "opencode",
                "host_descriptor": None,
                "status": "active",
                "discovery_provenance": "manual",
                "first_seen": None,
                "last_seen": None,
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/external-agents": {
        "id": "00000000-0000-0000-0000-0000000000e1",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract External Agent",
        "runtime_kind": "opencode",
        "host_descriptor": None,
        "status": "active",
        "discovery_provenance": "manual",
        "first_seen": None,
        "last_seen": None,
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/external-agents": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e1",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract External Agent",
                "runtime_kind": "opencode",
                "host_descriptor": None,
                "status": "active",
                "discovery_provenance": "manual",
                "first_seen": None,
                "last_seen": None,
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "get /api/v1/mcp-servers": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e2",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract MCP Server",
                "transport": "http",
                "endpoint": "https://mcp.example.com/sse",
                "command": None,
                "declared_scopes": [],
                "owner_account_id": None,
                "has_credentials": False,
                "tools_json": [],
                "tools_hash": None,
                "approval_status": "unapproved",
                "approved_by": None,
                "approved_at": None,
                "approved_hash": None,
                "last_observed_at": None,
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/mcp-servers": {
        "id": "00000000-0000-0000-0000-0000000000e2",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract MCP Server",
        "transport": "http",
        "endpoint": "https://mcp.example.com/sse",
        "command": None,
        "declared_scopes": [],
        "owner_account_id": None,
        "has_credentials": False,
        "tools_json": [],
        "tools_hash": None,
        "approval_status": "unapproved",
        "approved_by": None,
        "approved_at": None,
        "approved_hash": None,
        "last_observed_at": None,
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
    },
    "/api/v1/mcp-servers": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e2",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract MCP Server",
                "transport": "http",
                "endpoint": "https://mcp.example.com/sse",
                "command": None,
                "declared_scopes": [],
                "owner_account_id": None,
                "has_credentials": False,
                "tools_json": [],
                "tools_hash": None,
                "approval_status": "unapproved",
                "approved_by": None,
                "approved_at": None,
                "approved_hash": None,
                "last_observed_at": None,
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "get /api/v1/parameter-schemas": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e3",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Parameter Schema",
                "description": None,
                "version": 1,
                "parameters": [],
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
                "account_id": "00000000-0000-0000-0000-000000000002",
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
    "post /api/v1/parameter-schemas": {
        "id": "00000000-0000-0000-0000-0000000000e3",
        "organisation_id": "00000000-0000-0000-0000-000000000001",
        "name": "Contract Parameter Schema",
        "description": None,
        "version": 1,
        "parameters": [],
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-01-02T03:04:05Z",
        "account_id": "00000000-0000-0000-0000-000000000002",
        "visibility": "org",
        "owner_team_id": None,
        "workspace_id": "00000000-0000-0000-0000-0000000000c1",
    },
    "/api/v1/parameter-schemas": {
        "items": [
            {
                "id": "00000000-0000-0000-0000-0000000000e3",
                "organisation_id": "00000000-0000-0000-0000-000000000001",
                "name": "Contract Parameter Schema",
                "description": None,
                "version": 1,
                "parameters": [],
                "created_at": "2026-01-02T03:04:05Z",
                "updated_at": "2026-01-02T03:04:05Z",
                "account_id": "00000000-0000-0000-0000-000000000002",
                "visibility": "org",
                "owner_team_id": None,
                "workspace_id": "00000000-0000-0000-0000-0000000000c1",
            }
        ],
        "total": 1,
        "page": 1,
        "page_size": 20,
    },
}


def _sample_payload(sample: dict[str, Any]) -> dict[str, Any]:
    """The representative payload for *sample*.

    Keyed by ``"<method> <path>"`` when that is present, so a path that hosts a
    write route and a differently-shaped read route can sample both; otherwise
    it falls back to the bare ``path`` key (the historical shape).
    """
    qualified = SAMPLE_PAYLOADS.get(f"{sample['method']} {sample['path']}")
    return qualified if qualified is not None else SAMPLE_PAYLOADS[sample["path"]]


@pytest_asyncio.fixture
async def write_org(db_engine: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """A fresh org + admin user + exactly one model backend.

    The sampled write routes materialise a companion agent, and the handler
    refuses with 422 unless the org has exactly one model backend. A fresh org
    keeps that prerequisite deterministic and never perturbs the shared
    session ``test_org`` (whose backend count other tests rely on).
    """
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, '{}'::json)"),
            {"id": str(org_id), "name": "Contract Roundtrip Org", "slug": f"contract-{org_id.hex[:8]}"},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)"),
            {"id": str(account_id), "email": f"contract-roundtrip-{org_id.hex[:8]}@example.com", "name": "Contract Roundtrip User"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'admin')"),
            {"mid": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO model_backends (id, organisation_id, name, display_name, provider, model_id, credentials_ciphertext, account_id, default_params, cost_tracking, visibility, tier, workspace_id) VALUES (:id, :oid, 'stub', 'Stub', 'openai', 'gpt-4', decode('636970686572','hex'), :uid, '{}'::json, 'enabled', 'org', 'native', test_default_workspace(:oid))",  # noqa: E501
            ),
            {"id": str(_write_org_backend_id(org_id)), "oid": str(org_id), "uid": str(account_id)},
        )
    return org_id, account_id


@pytest.fixture(autouse=True)
def _stub_run_dispatch() -> Generator[None, None, None]:
    """Stub background dispatch so triggering/rerunning a run needs no Redis/SAQ."""
    with patch("farna.api.routes.runs.dispatch_run", new_callable=AsyncMock):
        yield


@pytest_asyncio.fixture
async def rerun_source_run(
    request: pytest.FixtureRequest,
    _stub_run_dispatch: None,
    db_engine: Any,
    integration_client: AsyncClient,
    write_org: tuple[uuid.UUID, uuid.UUID],
) -> uuid.UUID | None:
    """A real terminal run in ``write_org`` for the rerun sample, else ``None``.

    The rerun route needs a source run pinned to a real snapshot, so the
    fixture materialises a pipeline with a runnable one-node graph, triggers a
    run through the REAL endpoint (which creates the snapshot), and marks it
    terminal so it may be re-run. It only does so for the rerun sample; every
    other sample gets ``None``.
    """
    callspec = getattr(request.node, "callspec", None)
    sample = callspec.params.get("sample") if callspec is not None else None
    if not sample or sample.get("path") != _RERUN_ROUTE_PATH:
        return None

    org_id, account_id = write_org
    pipeline_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        from tests.helpers.run_binding import insert_local_profile

        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=account_id)
        await conn.execute(
            text(
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                    "profile_id, workspace_id) VALUES (:id, :oid, :name, :uid, 50, 120, 300, '{}'::json, (:graph)::json, 'manual_ap"
                    "proval', 'org', :profile, test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": f"contract-rerun-{pipeline_id.hex[:8]}",
                "uid": str(account_id),
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "profile": str(profile_id),
            },
        )

    headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    triggered = await integration_client.post("/api/v1/runs", json={"pipeline_id": str(pipeline_id)}, headers=headers)
    assert triggered.status_code == 202, triggered.text
    run_id = uuid.UUID(triggered.json()["run_id"])

    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text("UPDATE runs SET status = 'complete', completed_at = now() WHERE id = :id"),
            {"id": str(run_id)},
        )
    return run_id


_TS_PROP_RE = re.compile(r"([A-Za-z_$][\w$]*)(\?)?:")


# ---------------------------------------------------------------------------
# OpenAPI side
# ---------------------------------------------------------------------------
def _resolve_ref(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    """Follow ``$ref`` (one hop is enough for a response model)."""
    ref = node.get("$ref")
    if not ref:
        return node
    target: Any = schema
    for part in ref.lstrip("#/").split("/"):
        target = target[part]
    return target


def _json_type_matches(expected: str, value: Any) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def wire_mismatches(schema: dict[str, Any], node: dict[str, Any], value: Any, pointer: str = "") -> list[str]:
    """Every way *value* disagrees with *node*, as ``pointer: message`` lines.

    Checks: declared type, required keys present, no undeclared keys, and the
    same rules recursively for object properties and array items. ``anyOf`` /
    ``oneOf`` pass when any branch accepts the value.
    """
    node = _resolve_ref(schema, node)
    pointer = pointer or "response"

    for combinator in ("anyOf", "oneOf"):
        branches = node.get(combinator)
        if branches:
            if any(not wire_mismatches(schema, branch, value, pointer) for branch in branches):
                return []
            return [f"{pointer}: matches none of the declared {combinator} branches"]

    problems: list[str] = []
    expected = node.get("type")
    if isinstance(expected, list):
        if not any(_json_type_matches(kind, value) for kind in expected):
            problems.append(f"{pointer}: {type(value).__name__} is none of {expected}")
            return problems
        expected = next(kind for kind in expected if _json_type_matches(kind, value))

    if expected is not None and not _json_type_matches(expected, value):
        problems.append(f"{pointer}: expected {expected}, got {type(value).__name__}")
        return problems

    if expected == "object" and isinstance(value, dict):
        properties: dict[str, Any] = node.get("properties", {})
        required = node.get("required", [])
        for key in required:
            if key not in value:
                problems.append(f"{pointer}.{key}: required by the contract, missing from the response")
        if node.get("additionalProperties") in (None, False):
            for key in sorted(set(value) - set(properties)):
                problems.append(f"{pointer}.{key}: present in the response, undeclared by the contract")
        for key in sorted(set(value) & set(properties)):
            problems.extend(wire_mismatches(schema, properties[key], value[key], f"{pointer}.{key}"))

    if expected == "array" and isinstance(value, list):
        items = node.get("items", {})
        for index, item in enumerate(value):
            problems.extend(wire_mismatches(schema, items, item, f"{pointer}[{index}]"))

    return problems


# ---------------------------------------------------------------------------
# Generated frontend type side
# ---------------------------------------------------------------------------
def _ts_operation_response_type(text: str, operation_id: str) -> str | None:
    """The named ``components["schemas"][...]`` type used by *operation_id*'s success response.

    The search starts at the operation's ``responses:`` block, not at the
    operation itself: a write operation declares its request body first, and
    that body's ``application/json`` ref would otherwise be mistaken for the
    response type. Statuses iterate in ascending order, so the first content
    under ``responses:`` is the 2xx success model.
    """
    start = text.find(f"    {operation_id}: {{")
    if start < 0:
        return None
    # Bound the search to this operation's own block. Every operation is a key
    # at exactly one level of indentation (4 spaces); the next line at that
    # indentation (a new operation key or the closing brace) ends this block, so
    # a short ``responses`` section can never bleed into a following operation.
    block_end = re.search(r"\n    (?=\S)", text[start + 1 :])
    end = start + 1 + block_end.start() if block_end else len(text)
    window = text[start:end]
    # Anchor on the ``responses`` section: a POST operation declares its
    # ``requestBody`` content type BEFORE ``responses``, so an unanchored search
    # would return the request schema (e.g. ``JourneySelfReportRequest``) rather
    # than the 200 response schema. The first JSON content type after
    # ``responses:`` is the 200 body.
    responses_start = window.find("responses: {")
    if responses_start < 0:
        return None
    response_window = window[responses_start:]
    success_match = re.search(r"\n\s{12}2\d\d: \{(?P<body>.*?)(?=\n\s{12}\d{3}: \{|\n\s{8}\},)", response_window, re.DOTALL)
    response_window = success_match.group("body") if success_match else response_window
    match = re.search(r'"application/json": components\["schemas"\]\["([^"]+)"\]', response_window)
    if match:
        return match.group(1)
    if '"application/json": {' in response_window:
        return INLINE_RESPONSE_TYPE
    # A handler returning ``Any`` (rather than ``dict[str, Any]``) publishes a
    # bare ``unknown`` response. Like the inline object above it is a free-form
    # JSON body with no named schema, so it is validated the same way: as an
    # inline response whose shape the deterministic check can pin.
    if re.search(r'"application/json":\s*unknown\b', response_window):
        return INLINE_RESPONSE_TYPE
    return None


def _ts_inline_response_expression(text: str, operation_id: str) -> str:
    """Return the literal inline response type expression for *operation_id*.

    A route that returns ``dict[str, Any]`` (e.g. ``test_trigger``) publishes an
    inline ``{ [key: string]: unknown; }`` object rather than a named schema.
    ``frontend_wire_mismatches`` treats a bare ``{...}`` expression as a
    free-form object, so sampling such a route proves its status/shape without
    demanding a named model the generator never emits.
    """
    start = text.find(f"    {operation_id}: {{")
    if start < 0:
        return "{}"
    block_end = re.search(r"\n    (?=\S)", text[start + 1 :])
    end = start + 1 + block_end.start() if block_end else len(text)
    window = text[start:end]
    responses_start = window.find("responses: {")
    if responses_start < 0:
        return "{}"
    success_match = re.search(r"\n\s{12}2\d\d: \{(?P<body>.*?)(?=\n\s{12}\d{3}: \{|\n\s{8}\},)", window[responses_start:], re.DOTALL)
    response_window = success_match.group("body") if success_match else window[responses_start:]
    marker = response_window.find('"application/json": ')
    if marker < 0:
        return "{}"
    brace = response_window.find("{", marker)
    if brace < 0:
        return "{}"
    depth = 0
    for index in range(brace, len(response_window)):
        char = response_window[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return response_window[brace : index + 1]
    return "{}"


def _ts_type_body(text: str, type_name: str) -> str | None:
    """Return one generated schema type body, using balanced braces."""
    marker = f"        {type_name}: {{"
    start = text.find(marker)
    if start < 0:
        return None
    opening = text.find("{", start)
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[opening + 1 : index]
    return None


def _ts_interface_props(text: str, type_name: str) -> dict[str, tuple[bool, str]]:
    """Return top-level generated properties and their recursive TS types.

    ``openapi-typescript`` emits nested response models as named schema refs.
    The parser deliberately accepts only the deterministic property-line shape
    emitted by that generator; unsupported syntax is omitted and therefore
    cannot create a false positive in the contract gate.
    """
    body = _ts_type_body(text, type_name)
    if body is None:
        return {}
    props: dict[str, tuple[bool, str]] = {}
    for line in body.splitlines():
        if not line.startswith(" " * 12) or line.startswith(" " * 13):
            continue
        match = re.match(r"\s{12}([A-Za-z_$][\w$]*)(\?)?:\s*(.*)$", line)
        if not match:
            continue
        name, optional, raw_type = match.group(1), match.group(2) == "?", match.group(3).strip()
        # An inline object (`settings?: {`) is emitted across several lines; its
        # nested properties are 16-space indented and are not part of this type.
        # Treat the whole inline object as opaque rather than parsing it.
        if raw_type.startswith("{") and not raw_type.rstrip().endswith("}"):
            props[name] = (optional, "{...}")
            continue
        props[name] = (optional, raw_type.rstrip().rstrip(";").strip())
    return props


def _ts_property_types(text: str, type_name: str) -> dict[str, bool]:
    """Compatibility view used by the focused negative test."""
    return {name: optional for name, (optional, _type) in _ts_interface_props(text, type_name).items()}


def _ts_named_leaf_type(text: str, type_name: str) -> str | None:
    """Return a named schema's non-object (leaf) type expression, or ``None``.

    ``openapi-typescript`` emits object schemas as ``Name: { ... }`` blocks and
    leaf schemas (string enums, primitives) as a single ``Name: <expr>;`` line.
    Object blocks are handled by :func:`_ts_interface_props`; this returns the
    leaf expression so a property typed as an enum ref validates against its
    members instead of being mistaken for an object with no properties.
    """
    marker = f"        {type_name}: "
    start = text.find(marker)
    if start < 0:
        return None
    value_start = start + len(marker)
    if text[value_start] == "{":
        return None
    line_end = text.find("\n", value_start)
    if line_end < 0:
        return None
    return text[value_start:line_end].strip().rstrip(";").strip() or None


def _ts_ref_name(type_expr: str) -> str | None:
    match = re.fullmatch(r'components\["schemas"\]\["([^"]+)"\]', type_expr.strip())
    return match.group(1) if match else None


def _split_ts_union(type_expr: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in type_expr:
        if char in "<{[":
            depth += 1
        elif char in ">}]":
            depth -= 1
        if char == "|" and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current).strip())
    return parts


def _ts_literal_value(type_expr: str) -> tuple[bool, Any]:
    """Return ``(True, value)`` for a TS literal type, else ``(False, None)``.

    ``openapi-typescript`` emits an enum as a union of quoted string literals
    (``"pending" | "running" | ...``) and a ``const`` as a ``true``/``false`` or
    numeric literal. Those branches constrain the value; treating them as
    unconstrained primitives let any payload satisfy an enum.
    """
    if len(type_expr) >= 2 and type_expr[0] == type_expr[-1] and type_expr[0] in {'"', "'"}:
        return True, type_expr[1:-1]
    if type_expr in {"true", "false"}:
        return True, type_expr == "true"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", type_expr):
        return True, float(type_expr) if "." in type_expr else int(type_expr)
    return False, None


def _ts_value_matches_primitive(type_expr: str, value: Any) -> bool:
    type_expr = type_expr.strip().replace(" | undefined", "")
    if type_expr in {"unknown", "any", "never"}:
        return type_expr != "never"
    if type_expr in {"string", "number", "boolean"}:
        return {"string": isinstance(value, str), "number": isinstance(value, (int, float)) and not isinstance(value, bool), "boolean": isinstance(value, bool)}[type_expr]
    if type_expr in {"null", "undefined"}:
        return value is None
    is_literal, literal = _ts_literal_value(type_expr)
    if is_literal:
        return type(value) is type(literal) and value == literal
    return True


def frontend_wire_mismatches(text: str, type_name: str, value: Any, pointer: str = "response") -> list[str]:
    """Check a live JSON value against generated frontend types recursively."""
    expressions = _split_ts_union(type_name)
    if len(expressions) > 1:
        if any(not frontend_wire_mismatches(text, expression, value, pointer) for expression in expressions):
            return []
        return [f"{pointer}: matches none of generated frontend type branches ({type_name})"]

    expression = expressions[0].strip()
    if expression.endswith("[]"):
        if not isinstance(value, list):
            return [f"{pointer}: expected array, got {type(value).__name__}"]
        return [problem for index, item in enumerate(value) for problem in frontend_wire_mismatches(text, expression[:-2], item, f"{pointer}[{index}]")]
    array_match = re.fullmatch(r"Array<(.+)>", expression)
    if array_match:
        if not isinstance(value, list):
            return [f"{pointer}: expected array, got {type(value).__name__}"]
        return [problem for index, item in enumerate(value) for problem in frontend_wire_mismatches(text, array_match.group(1), item, f"{pointer}[{index}]")]

    ref = _ts_ref_name(expression)
    if ref:
        props = _ts_interface_props(text, ref)
        if props:
            if not isinstance(value, dict):
                return [f"{pointer}: expected object for {ref}, got {type(value).__name__}"]
            problems: list[str] = []
            for key, (optional, child_type) in props.items():
                if not optional and key not in value:
                    problems.append(f"{pointer}.{key}: required by generated frontend type, missing from response")
            for key in sorted(set(value) - set(props)):
                problems.append(f"{pointer}.{key}: present in response, undeclared by generated frontend type {ref}")
            for key in sorted(set(value) & set(props)):
                problems.extend(frontend_wire_mismatches(text, props[key][1], value[key], f"{pointer}.{key}"))
            return problems
        leaf_type = _ts_named_leaf_type(text, ref)
        if leaf_type is None:
            return [f"{pointer}: generated frontend type {ref} is missing or has no properties"]
        return frontend_wire_mismatches(text, leaf_type, value, pointer)

    if expression.startswith("{") and expression.endswith("}"):
        return []
    return [] if _ts_value_matches_primitive(expression, value) else [f"{pointer}: expected generated frontend type {expression}, got {type(value).__name__}"]


def _frontend_schema_text() -> str:
    return _SCHEMA_TS.read_text(encoding="utf-8")


def _openapi_response_schema(
    app_schema: dict[str, Any],
    path: str,
    method: str,
    status: str | int | None = "200",
) -> dict[str, Any]:
    operation = app_schema["paths"][path][method]
    responses = operation["responses"]
    # A mutation route may declare 201 (create/install) or 202 (accepted) rather
    # than 200. Honour an explicit caller-supplied status when the route
    # declares it, otherwise take the first 2xx JSON response, preferring 200
    # when present.
    if status is not None:
        content = responses.get(str(status), {}).get("content", {}).get("application/json")
        if content:
            return content["schema"]
    codes = ["200", *sorted(code for code in responses if code.startswith("2") and code != "200")]
    for code in codes:
        content = responses.get(code, {}).get("content", {}).get("application/json")
        if content:
            return content["schema"]
    raise KeyError(f"{method.upper()} {path}: no 2xx application/json response")


# ---------------------------------------------------------------------------
# Inventory and ratchet
# ---------------------------------------------------------------------------
@dataclass(frozen=True, order=True)
class ApiRoute:
    """One OpenAPI operation and the module/function that defines its handler."""

    method: str  # lowercase, as it appears in the OpenAPI document
    path: str
    module: str  # ``farna.api.routes.foo``, or "" when it cannot be resolved
    handler: str = ""  # the handler function name, or "" when unresolvable

    @property
    def route_id(self) -> str:
        return f"{self.method} {self.path}"

    @property
    def handler_ref(self) -> str:
        return f"{self.module or '<unknown>'}.{self.handler or '<unknown>'}"


def _endpoint_map(routes: Any) -> dict[tuple[str, str], tuple[str, str]]:
    """``{(method, path): (module, handler_name)}`` from the live route table.

    FastAPI 0.12x wraps included routers in a lazy ``_IncludedRouter`` whose
    real routes live on ``original_router``; recursing covers that and any
    future nesting.
    """
    from fastapi.routing import APIRoute

    found: dict[tuple[str, str], tuple[str, str]] = {}

    def walk(items: Any) -> None:
        for route in items:
            if isinstance(route, APIRoute):
                endpoint = route.endpoint
                module = getattr(endpoint, "__module__", "") or ""
                handler = getattr(endpoint, "__name__", "") or ""
                # ``route.path`` keeps the Starlette converter (``{slug:path}``)
                # while the OpenAPI document names the same route as ``{slug}``;
                # keying on ``path`` therefore missed every ``{param:path}``
                # route (the four registry operations resolved to an empty
                # handler and could never be flagged when changed).
                # ``path_format`` is Starlette's converter-free spelling, the one
                # that matches the published schema.
                path = getattr(route, "path_format", route.path)
                for method in route.methods:
                    found[(method.lower(), path)] = (module, handler)
            elif hasattr(route, "original_router"):
                walk(route.original_router.routes)
            elif hasattr(route, "routes"):
                walk(route.routes)

    walk(routes)
    return found


def api_inventory() -> list[ApiRoute]:
    """Every operation the app publishes, each mapped to its handler."""
    from farna.api.main import app

    app_schema = app.openapi()
    endpoints = _endpoint_map(app.routes)
    routes: list[ApiRoute] = []
    for path, operations in app_schema["paths"].items():
        for method in operations:
            if method.lower() not in _OPENAPI_METHODS:
                continue
            module, handler = endpoints.get((method.lower(), path), ("", ""))
            routes.append(ApiRoute(method=method.lower(), path=path, module=module, handler=handler))
    return sorted(routes)


#: Routes that are machine-only and gated OUT of the generated frontend client.
#: SCIM 2.0 is mounted only when ``FARNA_CONTROL_SCIM_ENABLED`` is set, so it is
#: absent from ``schema.ts`` (the generator leaves the feature off). It has no
#: frontend type, so it cannot have a SAMPLED / CONTRACT / SHAPED round-trip
#: case - every one of those requires a generated frontend response type. These
#: routes are therefore a documented, structurally-guarded exemption rather than
#: a silent gap: ``test_machine_only_routes_are_absent_from_the_frontend_schema``
#: fails if any of them ever appears in ``schema.ts`` (forcing a real case) or
#: if a non-SCIM route is added here. The OAuth token endpoint that issues the
#: SCIM access token is gated the same way.
MACHINE_ONLY_ROUTES: frozenset[str] = frozenset(
    {
        "delete /scim/v2/Groups/{group_id}",
        "delete /scim/v2/Users/{user_id}",
        "get /scim/v2/Groups",
        "get /scim/v2/Groups/{group_id}",
        "get /scim/v2/ResourceTypes",
        "get /scim/v2/ResourceTypes/{resource_type_id}",
        "get /scim/v2/Schemas",
        "get /scim/v2/Schemas/{schema_id}",
        "get /scim/v2/ServiceProviderConfig",
        "get /scim/v2/Users",
        "get /scim/v2/Users/{user_id}",
        "patch /scim/v2/Groups/{group_id}",
        "patch /scim/v2/Users/{user_id}",
        "post /scim/v2/Groups",
        "post /scim/oauth/token",
        "post /scim/v2/Users",
        "put /scim/v2/Groups/{group_id}",
        "put /scim/v2/Users/{user_id}",
    }
)


def _covered_route_ids() -> set[str]:
    """Route ids the ratchet treats as covered (live, contract-only, refusal, shaped, machine-only)."""
    declared = {f"{sample['method'].lower()} {sample['path']}" for sample in (*ALL_SAMPLED_ROUTES, *REFUSAL_SAMPLED_ROUTES, *SHAPED_SAMPLED_ROUTES)}
    return declared | set(MACHINE_ONLY_ROUTES)


def _load_roundtrip_baseline() -> set[str]:
    payload = json.loads(_ROUNDTRIP_BASELINE.read_text(encoding="utf-8"))
    return set(payload["uncovered_routes"])


def ratchet_findings(
    inventory: list[ApiRoute],
    covered: set[str],
    baseline: set[str],
    changed_handlers: set[tuple[str, str]],
) -> list[str]:
    """Routes the round-trip gate must reject.

    Two distinct failures, both named precisely:

    * a route whose HANDLER changed or was added this PR has no case - the
      baseline cannot excuse it, because the baseline exists only for routes
      that predate the mechanism and are untouched (this is the finding that
      module-level granularity could not express);
    * a route with no case that is neither baselined nor changed - an inventory
      entry nobody declared (e.g. someone deleted a baseline entry).

    Pure by design: the negative tests drive it with synthetic data, so the rule
    is proven even when a local run changes no API file.
    """
    findings: list[str] = []
    for route in inventory:
        if route.route_id in covered:
            continue
        if (route.module, route.handler) in changed_handlers:
            findings.append(f"{route.route_id} (handler {route.handler_ref} changed or added): no round-trip case")
        elif route.route_id in baseline:
            continue
        else:
            findings.append(f"{route.route_id} (handler {route.handler_ref} unchanged): no round-trip case and not in {_ROUNDTRIP_BASELINE.name}")
    return findings


def changed_api_files() -> list[str]:
    """The repo-relative API source paths this PR touched (CI-provided)."""
    raw = os.environ.get(CHANGED_API_FILES_ENV, "")
    files: list[str] = []
    for line in raw.replace(",", "\n").splitlines():
        path = line.strip()
        if not path.startswith(API_SOURCE_PREFIX) or not path.endswith(".py"):
            continue
        if path not in files:
            files.append(path)
    return files


def _module_for_file(path: str) -> str:
    """``backend/src/farna/api/routes/foo.py`` -> ``farna.api.routes.foo``."""
    relative = path[len("backend/src/") : -len(".py")]
    parts = relative.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def changed_api_modules() -> set[str]:
    """The handler modules this PR touched, from the CI-provided file list."""
    return {_module_for_file(path) for path in changed_api_files()}


# ---------------------------------------------------------------------------
# Diff -> changed handlers
# ---------------------------------------------------------------------------
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$")


def diff_line_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """New-file changed line ranges per repo-relative path, from a ``-U0`` diff.

    With ``--unified=0`` each hunk is exactly the added/changed region, so the
    ranges are precise. A pure deletion (``+c,0``) removes lines *after* new
    line ``c``; recording both ``c`` and ``c+1`` keeps the enclosing handler in
    scope without flagging an unrelated one.
    """
    ranges: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        file_match = _DIFF_FILE_RE.match(line)
        if file_match:
            current = file_match.group(1)
            ranges.setdefault(current, [])
            continue
        if line.startswith("+++ /dev/null"):
            current = None
            continue
        hunk = _HUNK_RE.match(line)
        if hunk is None or current is None:
            continue
        start = int(hunk.group(1))
        count = int(hunk.group(2) or 1)
        if count == 0:
            ranges[current].append((start, start))
            ranges[current].append((start + 1, start + 1))
        else:
            ranges[current].append((start, start + count - 1))
    return {path: spans for path, spans in ranges.items() if spans}


def _function_spans(source: str) -> list[tuple[str, int, int]]:
    """``(name, first_line, last_line)`` for every function in *source*.

    Decorators are part of the definition: a change to ``@router.post(...)``
    changes the route even though the ``def`` line is untouched. Nested
    definitions are included so a handler that is a closure is still resolvable;
    a duplicate name only over-approximates, which is the safe direction.
    """
    tree = ast.parse(source)
    spans: list[tuple[str, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            start = min([decorator.lineno for decorator in node.decorator_list] + [node.lineno])
            spans.append((node.name, start, node.end_lineno or node.lineno))
    return spans


def handlers_touched_by(diff_text: str, sources: dict[str, str]) -> set[tuple[str, str]]:
    """``(module, handler)`` for every handler the diff changed or added.

    *sources* maps a repo-relative API path to its NEW file content. A path that
    appears in the diff with no parsed hunk (a mode-only change, or a diff shape
    this parser does not understand) fails closed: every handler in that file is
    treated as changed, so the gate demands a case rather than silently passing.
    """
    ranges = diff_line_ranges(diff_text)
    touched: set[tuple[str, str]] = set()
    for path, source in sources.items():
        spans = _function_spans(source)
        path_ranges = ranges.get(path)
        if not path_ranges:
            touched.update((_module_for_file(path), name) for name, _start, _end in spans)
            continue
        module = _module_for_file(path)
        for name, start, end in spans:
            if any(span_start <= end and span_end >= start for span_start, span_end in path_ranges):
                touched.add((module, name))
    return touched


def _git_diff(base_ref: str, paths: list[str]) -> str:
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell; base ref is CI-provided and paths are repo-relative
        ["git", "diff", "--unified=0", "--no-color", base_ref, "HEAD", "--", *paths],  # noqa: S607 - git on PATH, as every other repo check does
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert completed.returncode == 0, f"git diff {base_ref} HEAD failed, so the contract ratchet cannot tell which handler changed: {completed.stderr.strip() or completed.stdout.strip()}"
    return completed.stdout


def changed_handlers() -> set[tuple[str, str]]:
    """The ``(module, handler)`` pairs this PR changed or added.

    Derived from the diff, not from the changed-file list: a file-level signal
    would demand a case for every route in a large module and is what made the
    original ratchet inert against a 682-route baseline.
    """
    files = changed_api_files()
    if not files:
        return set()
    base_ref = os.environ.get(BASE_REF_ENV, "").strip()
    assert base_ref, f"{CHANGED_API_FILES_ENV} names changed API files but {BASE_REF_ENV} is unset: without the base revision the ratchet cannot derive which HANDLER changed, and falling back to module granularity is the inert gate this control replaced. CI must pass the same base ref it diffed."
    sources = {path: (_REPO_ROOT / path).read_text(encoding="utf-8") for path in files if (_REPO_ROOT / path).exists()}
    return handlers_touched_by(_git_diff(base_ref, files), sources)


# ---------------------------------------------------------------------------
# Non-network tests: the sample is real and the checker catches the defect class
# ---------------------------------------------------------------------------
def test_sampled_routes_have_a_generated_frontend_type() -> None:
    """Each sampled route must still resolve to a named generated frontend type."""
    from farna.api.main import app

    app_schema = app.openapi()
    text = _frontend_schema_text()

    problems: list[str] = []
    for sample in ALL_SAMPLED_ROUTES:
        operation = app_schema["paths"].get(sample["path"], {}).get(sample["method"])
        if operation is None:
            problems.append(f"{sample['method'].upper()} {sample['path']}: route missing from the OpenAPI schema")
            continue
        if operation.get("operationId") != sample["operation_id"]:
            problems.append(
                f"{sample['method'].upper()} {sample['path']}: operationId is {operation.get('operationId')!r}, the sample expects {sample['operation_id']!r}",
            )
            continue
        response_type = _ts_operation_response_type(text, sample["operation_id"])
        if response_type is None:
            problems.append(
                f"{sample['operation_id']}: no response type in {_SCHEMA_TS.name} (regenerate it with the pinned generator)",
            )

    assert not problems, "\n".join(problems)


def test_checker_catches_camelcase_snake_case_mismatch() -> None:
    """The negative case: a renamed wire key must be reported, not accepted.

    ``farna__api__routes__auth__MeResponse`` declares ``display_name``. A
    response that carries ``displayName`` instead is exactly the drift a
    mocked test cannot see, and it must fail both the OpenAPI check (missing
    required key + undeclared key) and the generated-type check.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    node = _openapi_response_schema(app_schema, "/api/v1/auth/me", "get")

    good = {
        "id": str(uuid.uuid4()),
        "email": "someone@example.com",
        "display_name": "Someone",
        "org_role": "admin",
        "active": True,
        "created_at": "2026-01-02T03:04:05Z",
        "is_system_admin": False,
        "must_change_password": False,
    }
    assert not wire_mismatches(app_schema, node, good)

    camel_cased = dict(good)
    camel_cased["displayName"] = camel_cased.pop("display_name")
    problems = wire_mismatches(app_schema, node, camel_cased)
    assert any("required by the contract, missing from the response" in problem for problem in problems), problems
    assert any("displayName" in problem and "undeclared by the contract" in problem for problem in problems), problems

    type_name = _ts_operation_response_type(_frontend_schema_text(), "me_api_v1_auth_me_get")
    assert type_name is not None
    props = _ts_property_types(_frontend_schema_text(), type_name)
    assert "display_name" in props
    assert "displayName" not in props


def _write_sample_missing_its_body(sample: dict[str, Any], operation: dict[str, Any]) -> bool:
    """Whether a live write sample omits the body its CONTRACT says the call sends.

    The requirement is derived from the OpenAPI operation, not from an optional
    sample key: an operation that declares a ``requestBody`` needs a
    representative ``request_json``, while one whose contract declares none
    (``requestBody?: never``) legitimately sends no body (for example the
    from-template POST, which seeds its row via ``seed_template``). Factored out
    of the loop so ``test_the_write_payload_guard_is_contract_driven`` can pin
    both directions without a database.
    """
    return sample["method"] != "get" and "requestBody" in operation and not sample.get("request_json")


def test_sampled_routes_validate_a_representative_payload() -> None:
    """The checker accepts a well-formed payload for every sampled schema.

    This keeps the live test honest: if the checker were too strict it would
    fail here first, without a database.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    problems = []
    for sample in ALL_SAMPLED_ROUTES:
        path = sample["path"]
        payload = _sample_payload(sample)
        node = _openapi_response_schema(app_schema, path, sample["method"], sample.get("expected_status", sample.get("status", "200")))
        problems.extend(f"{sample['method'].upper()} {path}: {problem}" for problem in wire_mismatches(app_schema, node, payload))
    for sample in SAMPLED_ROUTES:
        # Every entry in this set is called live, so a non-GET one must carry the
        # body that call sends. The requirement comes from the CONTRACT, not from
        # an optional sample key: an operation that declares a request body needs
        # a representative ``request_json``, while one whose contract declares
        # none (``requestBody?: never``) legitimately sends no body (for example
        # the ``seed_template`` POST, or the rerun route, which copies the source
        # payload server-side and so declares no request body). The predicate is
        # factored out so the regression test below can prove it rejects a seeded
        # write that omits a body its contract declares - the previous guard keyed
        # on ``request_json``/``seed_template``, so a seeded write against an
        # operation with a ``requestBody`` slipped through.
        operation = app_schema["paths"][sample["path"]][sample["method"]]
        if _write_sample_missing_its_body(sample, operation):
            problems.append(f"{sample['path']}: the contract declares a request body, so the live sample needs a representative request payload")
    assert not problems, "\n".join(problems)


def test_refusal_sampled_routes_declare_their_refusal_status() -> None:
    """A refusal route's round-trip case: it still refuses and serves no 2xx body.

    These routes always raise a non-2xx refusal, so they have no response model
    and no named generated frontend type to round-trip. The deterministic case
    pins the parts of the contract that exist: the operation is present with its
    declared operationId, it still declares the documented refusal status, and it
    declares NO success (2xx) response. If a refusal route ever grows a success
    body, this fails and forces it into ``SAMPLED_ROUTES``/``CONTRACT_SAMPLED_ROUTES``
    so the new body is actually round-tripped.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    problems: list[str] = []
    for sample in REFUSAL_SAMPLED_ROUTES:
        label = f"{sample['method'].upper()} {sample['path']}"
        operation = app_schema["paths"].get(sample["path"], {}).get(sample["method"])
        if operation is None:
            problems.append(f"{label}: route missing from the OpenAPI schema")
            continue
        if operation.get("operationId") != sample["operation_id"]:
            problems.append(f"{label}: operationId is {operation.get('operationId')!r}, the sample expects {sample['operation_id']!r}")
            continue
        responses = operation.get("responses", {})
        if sample["refusal_status"] not in responses:
            problems.append(f"{label}: refuses with {sample['refusal_status']} but that status is not declared")
        success = sorted(code for code in responses if code.startswith("2"))
        if success:
            problems.append(f"{label}: now declares a success response {success}; give it a full round-trip case in SAMPLED_ROUTES or CONTRACT_SAMPLED_ROUTES")

    assert not problems, "\n".join(problems)


def test_the_write_payload_guard_is_contract_driven() -> None:
    """The live-write payload guard is driven by the operation's contract.

    A synthetic seeded live write against an operation that declares a
    ``requestBody`` must be REJECTED: the old guard keyed on ``seed_template``
    (and ``request_json``), so this case passed while the operation's declared
    body was never sent. A bodyless write operation must be ACCEPTED, and a
    write that carries ``request_json`` or a GET is never flagged - so neither
    reverting to the sample-key guard nor over-tightening to "every write needs
    a body" keeps this test green.
    """
    declares_body = {"requestBody": {"required": True, "content": {"application/json": {}}}}
    declares_no_body = {"responses": {"201": {"description": "Created"}}}

    seeded_without_body = {"path": "/api/v1/widgets", "method": "post", "seed_template": True}
    assert _write_sample_missing_its_body(seeded_without_body, declares_body)

    bodyless_write = {"path": "/api/v1/pipelines/from-template/{template_id}", "method": "post", "seed_template": True}
    assert not _write_sample_missing_its_body(bodyless_write, declares_no_body)

    write_with_body = {"path": "/api/v1/widgets", "method": "post", "request_json": {"name": "Widget"}}
    assert not _write_sample_missing_its_body(write_with_body, declares_body)

    read = {"path": "/api/v1/me", "method": "get"}
    assert not _write_sample_missing_its_body(read, declares_body)


def test_the_two_sample_sets_are_not_conflated() -> None:
    """A contract-only sample must never claim a live call, and vice versa.

    ``SAMPLED_ROUTES`` entries are ALL called live; ``CONTRACT_SAMPLED_ROUTES``
    entries are validated deterministically only - the live test parametrizes
    the former. Filing a route in both, or giving a contract-only entry a key a
    live call needs (a body, a path to fill, an expected status, a seeded row),
    would report coverage the harness does not provide. The mirror-image mistake
    - a live write entry with no request payload - is caught by
    ``test_sampled_routes_validate_a_representative_payload``.
    """
    live_ids = {f"{sample['method'].lower()} {sample['path']}" for sample in SAMPLED_ROUTES}
    contract_only_ids = {f"{sample['method'].lower()} {sample['path']}" for sample in CONTRACT_SAMPLED_ROUTES}

    assert not live_ids & contract_only_ids, f"listed in both sample sets: {sorted(live_ids & contract_only_ids)}"

    live_call_keys = ("request_path", "request_json", "expected_status", "seed_template")
    claims = sorted(f"{sample['method'].upper()} {sample['path']} declares {key}" for sample in CONTRACT_SAMPLED_ROUTES for key in live_call_keys if key in sample)
    assert not claims, "CONTRACT_SAMPLED_ROUTES entries are never called live, so they must not declare live-call keys:\n  " + "\n  ".join(claims)

    unvalidated = sorted(sample["path"] for sample in CONTRACT_SAMPLED_ROUTES if sample["path"] not in SAMPLE_PAYLOADS)
    assert not unvalidated, "a contract-only sample with no SAMPLE_PAYLOADS entry has no deterministic check either:\n  " + "\n  ".join(unvalidated)


def test_openapi_checker_reaches_nested_array_items() -> None:
    """A nested mismatch inside an array item is reported with its pointer.

    The OpenAPI checker was recursive from the start; this pins that a nested
    element (not just a top-level key) is validated, so the sampled route's
    nested models cannot drift unnoticed.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    node = _openapi_response_schema(app_schema, "/api/v1/me", "get")
    broken = json.loads(json.dumps(SAMPLE_PAYLOADS["/api/v1/me"]))
    broken["team_memberships"][0]["team_role"] = 7

    problems = wire_mismatches(app_schema, node, broken)
    assert any("team_memberships[0].team_role" in problem for problem in problems), problems


def test_generated_frontend_types_accept_the_sample_payloads() -> None:
    """The generated frontend types accept the same payloads, recursively.

    This is the deterministic half of the live check: every sampled route is
    resolved from its operationId to a named schema type and the payload is
    validated against that type, including nested named refs and arrays. No
    database and no network are involved.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    text = _frontend_schema_text()
    problems: list[str] = []
    for sample in ALL_SAMPLED_ROUTES:
        type_name = _ts_operation_response_type(text, sample["operation_id"])
        if type_name is None:
            problems.append(f"{sample['operation_id']}: no response type in {_SCHEMA_TS.name}")
            continue
        if type_name == INLINE_RESPONSE_TYPE:
            expression = _ts_inline_response_expression(text, sample["operation_id"])
            problems.extend(f"{sample['operation_id']}: {problem}" for problem in frontend_wire_mismatches(text, expression, SAMPLE_PAYLOADS[sample["path"]]))
            continue
        # A list route's generated response type is ``components["schemas"][X][]``;
        # ``_ts_operation_response_type`` returns the element name, so re-apply
        # the array wrapper the OpenAPI response declares.
        node = _openapi_response_schema(app_schema, sample["path"], sample["method"])
        expr = f'components["schemas"]["{type_name}"]'
        if node.get("type") == "array":
            expr += "[]"
        problems.extend(f"{sample['operation_id']}: {problem}" for problem in frontend_wire_mismatches(text, expr, _sample_payload(sample)))
    assert not problems, "\n".join(problems)


def test_generated_frontend_type_check_reaches_nested_properties() -> None:
    """A nested wire mismatch is reported, not just a top-level key mismatch.

    Top-level-only checking was the original hole: a nested model could rename
    or retype a field and the sampled route still passed. The synthetic schema
    mirrors the generator's exact indentation so the test is deterministic.
    """
    text = (
        "        Parent: {\n"
        '            child: components["schemas"]["Child"];\n'
        '            optional_child?: components["schemas"]["Child"] | null;\n'
        "        };\n"
        "        Child: {\n"
        "            id: string;\n"
        '            nested: components["schemas"]["Grandchild"];\n'
        "        };\n"
        "        Grandchild: {\n"
        "            value: number;\n"
        "        };\n"
    )
    parent = 'components["schemas"]["Parent"]'
    good = {"child": {"id": "x", "nested": {"value": 3}}}
    assert not frontend_wire_mismatches(text, parent, good)

    bad_nested_type = {"child": {"id": "x", "nested": {"value": "three"}}}
    problems = frontend_wire_mismatches(text, parent, bad_nested_type)
    assert any("child.nested.value" in problem and "number" in problem for problem in problems), problems

    missing_nested_key = {"child": {"nested": {"value": 3}}}
    problems = frontend_wire_mismatches(text, parent, missing_nested_key)
    assert any("child.id" in problem and "required" in problem for problem in problems), problems

    undeclared_nested_key = {"child": {"id": "x", "nested": {"value": 3}, "extra": True}}
    problems = frontend_wire_mismatches(text, parent, undeclared_nested_key)
    assert any("child.extra" in problem and "undeclared" in problem for problem in problems), problems

    # The optional branch accepts null.
    assert not frontend_wire_mismatches(text, parent, {"child": {"id": "x", "nested": {"value": 3}}, "optional_child": None})


def test_generated_frontend_type_check_resolves_leaf_enum_refs() -> None:
    """A property typed as an enum ref validates, not "has no properties".

    ``openapi-typescript`` emits string enums as a leaf ``Name: "a" | "b";``
    line, not an object block. A populated ``seam_coverage`` list made the live
    round-trip fail because each statement's ``state``/``provenance`` is such a
    leaf enum ref and the parser treated a non-object ref as an object with no
    properties. The parser must resolve the leaf and validate against it.
    """
    text = '        Holder: {\n            state: components["schemas"]["LeafEnum"];\n            nested: components["schemas"]["Inner"];\n        };\n        LeafEnum: "on" | "off";\n        Inner: {\n            count: number;\n        };\n'
    holder = 'components["schemas"]["Holder"]'
    assert not frontend_wire_mismatches(text, holder, {"state": "on", "nested": {"count": 1}})

    # A quoted literal is a constraint, not an unconstrained primitive: an
    # invalid enum member must be reported, not silently accepted.
    problems = frontend_wire_mismatches(text, holder, {"state": "banana", "nested": {"count": 1}})
    assert any("state" in problem and "matches none" in problem for problem in problems), problems

    # A non-string cannot satisfy a quoted string literal enum either.
    problems = frontend_wire_mismatches(text, holder, {"state": 3, "nested": {"count": 1}})
    assert any("state" in problem and "matches none" in problem for problem in problems), problems

    # The nested object behind the leaf sibling is still validated.
    problems = frontend_wire_mismatches(text, holder, {"state": "off", "nested": {"count": "many"}})
    assert any("nested.count" in problem and "number" in problem for problem in problems), problems

    # A ref that resolves to neither an object block nor a leaf line is reported,
    # so a stale/removed named type never silently passes.
    missing_text = '        Holder: {\n            ghost: components["schemas"]["Ghost"];\n        };\n'
    problems = frontend_wire_mismatches(missing_text, holder, {"ghost": "x"})
    assert any("Ghost" in problem and "missing or has no properties" in problem for problem in problems), problems

    # An object schema with no properties is an object, not a leaf: report it.
    empty_text = '        Holder: {\n            empty: components["schemas"]["Empty"];\n        };\n        Empty: {\n        };\n'
    problems = frontend_wire_mismatches(empty_text, holder, {"empty": {}})
    assert any("Empty" in problem and "missing or has no properties" in problem for problem in problems), problems


def test_generated_frontend_type_check_rejects_invalid_enum_members() -> None:
    """A live value outside an enum's generated members is a wire mismatch.

    The generated schema declares ``AnalyticsStatus`` as a quoted literal
    union. Before the literal check, every branch of that union matched any
    value, so an invalid status (``"banana"`` or a number) passed silently and
    the contract gate could not catch an enum drift.
    """
    text = _frontend_schema_text()
    status = 'components["schemas"]["AnalyticsStatus"]'

    assert not frontend_wire_mismatches(text, status, "complete")

    problems = frontend_wire_mismatches(text, status, "banana")
    assert problems, "an invalid enum member must be reported"
    assert "matches none" in problems[0], problems

    problems = frontend_wire_mismatches(text, status, 7)
    assert problems, "a non-string must not satisfy a string literal enum"
    assert "matches none" in problems[0], problems


# ---------------------------------------------------------------------------
# Ratchet: a changed route cannot dodge the round-trip by not being sampled
# ---------------------------------------------------------------------------
def test_roundtrip_baseline_only_lists_real_uncovered_routes() -> None:
    """The baseline names real routes, none of which is already covered."""
    inventory = api_inventory()
    by_id = {route.route_id for route in inventory}
    covered = _covered_route_ids()
    baseline = _load_roundtrip_baseline()

    unknown = sorted(baseline - by_id)
    assert not unknown, f"{_ROUNDTRIP_BASELINE.name} names routes that no longer exist in the OpenAPI document - remove them (shrink-only):\n  " + "\n  ".join(unknown)

    now_covered = sorted(baseline & covered)
    assert not now_covered, f"{_ROUNDTRIP_BASELINE.name} still lists routes that now have a round-trip case - remove them:\n  " + "\n  ".join(now_covered)

    uncovered = sorted(by_id - covered)
    assert baseline <= set(uncovered), "baseline entries must be routes without a case"


def test_ratchet_flags_an_uncovered_changed_handler() -> None:
    """The predicate: changed handler + no case == failure (baseline or not).

    Synthetic data on purpose - this proves the rule on every run, including a
    local one where no API file changed.
    """
    inventory = [
        ApiRoute("get", "/api/v1/touched", "farna.api.routes.touched", "touched_route"),
        ApiRoute("get", "/api/v1/touched/baselined", "farna.api.routes.touched", "baselined_route"),
        ApiRoute("get", "/api/v1/untouched", "farna.api.routes.untouched", "untouched_route"),
    ]
    covered = {"get /api/v1/untouched"}
    baseline = {"get /api/v1/touched", "get /api/v1/touched/baselined"}

    changed = {("farna.api.routes.touched", "touched_route")}
    findings = ratchet_findings(inventory, covered, baseline, changed)
    assert findings == ["get /api/v1/touched (handler farna.api.routes.touched.touched_route changed or added): no round-trip case"]

    # Nothing changed: the same inventory is fully accounted for by cases and
    # baseline entries, so an unchanged PR is not blocked by the inventory.
    assert not ratchet_findings(inventory, covered, baseline, set())


def test_an_undeclared_uncovered_route_is_flagged() -> None:
    """A route with no case that is neither changed nor baselined is still named.

    Otherwise deleting a baseline entry for an unchanged route would silently
    drop it from the control.
    """
    inventory = [ApiRoute("get", "/api/v1/undeclared", "farna.api.routes.x", "x_route")]

    findings = ratchet_findings(inventory, set(), set(), set())

    assert findings == ["get /api/v1/undeclared (handler farna.api.routes.x.x_route unchanged): no round-trip case and not in contract_roundtrip_baseline.json"]


def test_a_changed_handler_is_not_excused_by_the_baseline() -> None:
    """Finding: 682 of 685 routes were baselined, so module-level gating was inert.

    Once the ratchet resolves the diff to a HANDLER, a one-line change to the
    function behind a baselined route must fail. This is the test that would
    have caught the inert gate.
    """
    inventory = [ApiRoute("get", "/api/v1/old", "farna.api.routes.old", "old_route")]
    baseline = {"get /api/v1/old"}

    findings = ratchet_findings(inventory, set(), baseline, {("farna.api.routes.old", "old_route")})

    assert findings == ["get /api/v1/old (handler farna.api.routes.old.old_route changed or added): no round-trip case"]


def test_an_unrelated_sampled_route_does_not_cover_a_changed_route() -> None:
    """A green sample must not vouch for a different route in the same module."""
    inventory = [
        ApiRoute("get", "/api/v1/touched", "farna.api.routes.touched", "touched_route"),
        ApiRoute("get", "/api/v1/touched/sampled", "farna.api.routes.touched", "sampled_route"),
    ]
    covered = {"get /api/v1/touched/sampled"}
    findings = ratchet_findings(inventory, covered, set(), {("farna.api.routes.touched", "touched_route")})

    assert findings == ["get /api/v1/touched (handler farna.api.routes.touched.touched_route changed or added): no round-trip case"]


def test_an_unchanged_baselined_route_is_tolerated() -> None:
    """The baseline covers only routes that predate the mechanism, handler by handler."""
    inventory = [
        ApiRoute("get", "/api/v1/touched", "farna.api.routes.touched", "touched_route"),
        ApiRoute("get", "/api/v1/touched/other", "farna.api.routes.touched", "other_route"),
    ]
    baseline = {"get /api/v1/touched", "get /api/v1/touched/other"}
    changed = {("farna.api.routes.touched", "other_route")}

    findings = ratchet_findings(inventory, set(), baseline, changed)

    assert findings == ["get /api/v1/touched/other (handler farna.api.routes.touched.other_route changed or added): no round-trip case"]


def test_changed_api_modules_reads_the_ci_file_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI passes repo-relative source paths; only API handler modules count."""
    monkeypatch.setenv(
        CHANGED_API_FILES_ENV,
        "backend/src/farna/api/routes/agents.py\nbackend/src/farna/api/routes/__init__.py\nfrontend/src/lib/api/schema.ts\nbackend/src/farna/core/engine.py\n",
    )

    modules = changed_api_modules()

    assert modules == {"farna.api.routes.agents", "farna.api.routes"}


def test_changed_handlers_are_derived_from_the_diff() -> None:
    """A hunk is resolved to the handler that encloses it, from the NEW file.

    This is the mechanism that makes the gate precise: a change to
    ``route_b``'s body (a one-line ``return``) must name ``route_b`` only, so a
    sibling route in the same file is not dragged in and a baselined route is
    not silently excused.
    """
    source = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get('/a')\nasync def route_a():\n    return 1\n\n\n@router.get('/b')\nasync def route_b():\n    return 2\n"
    diff = "diff --git a/backend/src/farna/api/routes/demo.py b/backend/src/farna/api/routes/demo.py\nindex 1111111..2222222 100644\n--- a/backend/src/farna/api/routes/demo.py\n+++ b/backend/src/farna/api/routes/demo.py\n@@ -13 +13 @@\n-    return 2\n+    return 3\n"

    touched = handlers_touched_by(diff, {"backend/src/farna/api/routes/demo.py": source})

    assert touched == {("farna.api.routes.demo", "route_b")}


def test_a_whole_new_handler_is_derived_from_an_added_file() -> None:
    """An added route's handler is ``+`` lines only, and must still be caught."""
    source = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.post('/a')\nasync def create_a():\n    return 1\n"
    diff = (
        "diff --git a/backend/src/farna/api/routes/demo.py b/backend/src/farna/api/routes/demo.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/backend/src/farna/api/routes/demo.py\n"
        "@@ -0,0 +1,8 @@\n"
        "+from fastapi import APIRouter\n"
        "+\n"
        "+router = APIRouter()\n"
        "+\n"
        "+\n"
        "+@router.post('/a')\n"
        "+async def create_a():\n"
        "+    return 1\n"
    )

    touched = handlers_touched_by(diff, {"backend/src/farna/api/routes/demo.py": source})

    assert touched == {("farna.api.routes.demo", "create_a")}


def test_a_decorator_only_change_names_the_handler() -> None:
    """Rotating the verb in ``@router.post`` is a route change, not a no-op.

    ``--unified=0`` reports the decorator line; the function's span starts at
    its first decorator, so a decorator-only hunk must resolve to the handler.
    """
    source = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.put('/a')\nasync def replace_a():\n    return 1\n"
    diff = "diff --git a/backend/src/farna/api/routes/demo.py b/backend/src/farna/api/routes/demo.py\n--- a/backend/src/farna/api/routes/demo.py\n+++ b/backend/src/farna/api/routes/demo.py\n@@ -6 +6 @@\n-@router.post('/a')\n+@router.put('/a')\n"

    touched = handlers_touched_by(diff, {"backend/src/farna/api/routes/demo.py": source})

    assert touched == {("farna.api.routes.demo", "replace_a")}


def test_a_change_outside_every_handler_names_none() -> None:
    """A module-level import edit must not demand a case for its routes."""
    source = "import json\n\nfrom fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get('/a')\nasync def route_a():\n    return 1\n"
    diff = "diff --git a/backend/src/farna/api/routes/demo.py b/backend/src/farna/api/routes/demo.py\n--- a/backend/src/farna/api/routes/demo.py\n+++ b/backend/src/farna/api/routes/demo.py\n@@ -1,0 +2 @@\n+import json\n"

    assert not handlers_touched_by(diff, {"backend/src/farna/api/routes/demo.py": source})


def test_a_converter_path_route_is_flagged_when_its_handler_changes() -> None:
    """A ``{param:path}`` route must resolve to its handler, not to an empty one.

    Starlette keeps the converter in ``route.path`` (``{slug:path}``) while the
    OpenAPI document - which ``api_inventory`` iterates - spells the same route
    ``{slug}``. Keying the endpoint map on ``route.path`` therefore left every
    converter route with an EMPTY handler, so a change to the registry handler
    could never be flagged. ``path_format`` is the converter-free spelling.
    """
    path = "backend/src/farna/api/routes/registry.py"
    source = (_REPO_ROOT / path).read_text(encoding="utf-8")
    def_line = next(lineno for lineno, line in enumerate(source.splitlines(), start=1) if line.lstrip().startswith("async def get_registry_primitive_endpoint("))

    # A one-line touch inside the handler, the shape ``--unified=0`` reports.
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{def_line} +{def_line} @@\n-async def get_registry_primitive_endpoint(\n+async def get_registry_primitive_endpoint(  # touched\n"

    changed = handlers_touched_by(diff, {path: source})
    assert ("farna.api.routes.registry", "get_registry_primitive_endpoint") in changed

    findings = ratchet_findings(
        api_inventory(),
        _covered_route_ids(),
        _load_roundtrip_baseline(),
        changed,
    )

    assert ("get /api/v1/registry/primitives/{slug} (handler farna.api.routes.registry.get_registry_primitive_endpoint changed or added): no round-trip case") in findings


def test_an_unparsable_diff_fails_closed_for_that_file() -> None:
    """No hunk (mode-only change, unknown diff shape) must not mean "nothing changed"."""
    source = "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get('/a')\nasync def route_a():\n    return 1\n"
    diff = "diff --git a/backend/src/farna/api/routes/demo.py b/backend/src/farna/api/routes/demo.py\nold mode 100644\nnew mode 100755\n"

    touched = handlers_touched_by(diff, {"backend/src/farna/api/routes/demo.py": source})

    assert touched == {("farna.api.routes.demo", "route_a")}


def test_changed_handlers_requires_a_base_ref_when_files_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a base ref the ratchet cannot know which handler changed: fail closed."""
    monkeypatch.setenv(CHANGED_API_FILES_ENV, "backend/src/farna/api/routes/agents.py")
    monkeypatch.delenv(BASE_REF_ENV, raising=False)

    with pytest.raises(AssertionError, match=BASE_REF_ENV):
        changed_handlers()


def test_changed_api_routes_are_covered_or_baselined() -> None:
    """Gate: every route whose handler changed or was added has a round-trip case."""
    if not changed_api_files():
        pytest.skip(f"no {CHANGED_API_FILES_ENV} supplied - no API file changed, so there is nothing to ratchet")

    findings = ratchet_findings(api_inventory(), _covered_route_ids(), _load_roundtrip_baseline(), changed_handlers())
    message = "A route whose handler changed or was added has no contract round-trip case:\n  " + "\n  ".join(findings)
    message += "\nAdd it to SAMPLED_ROUTES (a live case with a real payload), CONTRACT_SAMPLED_ROUTES (deterministic-only), or REFUSAL_SAMPLED_ROUTES (a route that always refuses and serves no success body). The baseline only covers routes that predate the mechanism and were not changed in this PR."
    assert not findings, message


def test_machine_only_routes_are_absent_from_the_frontend_schema() -> None:
    """The machine-only exemption must stay honest and narrow.

    Every exempted route must be a real SCIM route (so the exemption cannot
    silently absorb an unrelated route) and must be ABSENT from the generated
    frontend schema ``schema.ts`` (the generator leaves SCIM off). If SCIM is
    ever advertised to the frontend client, its operation appears in
    ``schema.ts`` and this test fails - forcing a real round-trip case instead
    of leaving a stale exemption.
    """
    from farna.api.main import app

    app_schema = app.openapi()
    ts_text = _frontend_schema_text()
    inventory = {route.route_id for route in api_inventory()}
    problems: list[str] = []
    for route_id in sorted(MACHINE_ONLY_ROUTES):
        if " /scim/v2/" not in route_id and route_id != "post /scim/oauth/token":
            problems.append(f"{route_id}: machine-only exemption is only for SCIM routes")
            continue
        if route_id not in inventory:
            problems.append(f"{route_id}: machine-only route is not in the live inventory")
            continue
        method, path = route_id.split(" ", 1)
        operation_id = app_schema["paths"][path][method]["operationId"]
        if _ts_operation_response_type(ts_text, operation_id) is not None:
            problems.append(f"{route_id}: now has a generated frontend type; give it a real round-trip case and drop the exemption")
    assert not problems, "\n".join(problems)


# ---------------------------------------------------------------------------
# Live round-trip
# ---------------------------------------------------------------------------
def _token(org_id: uuid.UUID, user_id: uuid.UUID, *, is_system_admin: bool = False) -> str:
    return create_access_token(
        subject=f"user-{user_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(user_id),
        org_role="admin",
        is_system_admin=is_system_admin,
        client_kind="browser",
    )


async def _seed_feature_flag_catalog(engine: Any) -> None:
    """Materialise the boot-seed feature-flag catalog in the integration DB.

    ``integration_client`` builds the ASGI app without its startup lifespan, so
    ``_seed_tier_catalog`` never runs; the instance-availability route writes a
    catalog row and a live round-trip therefore needs the rows present. Mirrors
    the boot seed: tiers are insert-only and flags reconcile the code columns
    WITHOUT overwriting the per-install ``is_active`` kill switch.
    """
    from farna.core.seed_data.catalog import FLAGS, TIERS

    async with engine.begin() as conn:
        for tier in TIERS:
            await conn.execute(
                text("INSERT INTO tier_catalog (tier_id, label, rank, requires_license, description) VALUES (:tier_id, :label, :rank, :requires_license, :description) ON CONFLICT (tier_id) DO NOTHING"),
                tier,
            )
        for flag in FLAGS:
            params = {
                **flag,
                "depends_on": json.dumps(flag["depends_on"]) if flag["depends_on"] is not None else None,
            }
            await conn.execute(
                text("INSERT INTO feature_flag_catalog (name, description, tier_id, depends_on, is_active) VALUES (:name, :description, :tier_id, :depends_on, true) ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description, tier_id = EXCLUDED.tier_id, depends_on = EXCLUDED.depends_on"),
                params,
            )


async def _seed_template_primitive(engine: Any, org_id: uuid.UUID, account_id: uuid.UUID) -> uuid.UUID:
    """Commit a ``pipeline_template`` primitive the instantiate routes can materialise.

    The two changed POST routes both load a template by id, so the live case
    needs a real row. An empty content graph is a valid template (zero agents,
    zero edges) and keeps the response deterministic.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.db.models.library_primitive import LibraryPrimitive

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        primitive = LibraryPrimitive(
            organisation_id=org_id,
            source="local",
            primitive_type="pipeline_template",
            name="Round-trip Template",
            slug=f"roundtrip-{uuid.uuid4().hex}",
            author="tester",
            version="1.0.0",
            content_json={},
            account_id=account_id,
        )
        session.add(primitive)
        await session.commit()
        return primitive.id


@pytest.fixture
def accepting_run_dispatch() -> Generator[None, None, None]:
    """Stub run dispatch (no Redis/SAQ here) with the accepted-job result.

    Node recovery unpacks the dispatch result, so a bare mock is not enough.
    """
    with patch("farna.api.routes.runs.dispatch_run", new=AsyncMock(return_value=("enqueued", "contract-job"))):
        yield


async def _seed_tier_backend_mapping_install(
    url: str,
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
) -> str:
    """Seed a published risk-tiered collection install for the live PATCH."""
    from farna.core.library import risk_tiered_review
    from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG

    collection = _BUILTIN_BY_SLUG[("library_collection", risk_tiered_review.COLLECTION_SLUG)]
    collection_id = uuid.uuid4()
    install_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO library_primitives "
                "(id, organisation_id, source, primitive_type, name, slug, author, version, tags, content_json, visibility, tier, status, manifest_pins) "
                "VALUES (:id, :oid, 'local', 'library_collection', :name, :slug, :author, :version, '[]'::json, :content, 'org', 'native', 'published', :pins)"
            ),
            {
                "id": str(collection_id),
                "oid": str(org_id),
                "name": collection.name,
                "slug": f"{collection.slug}-{uuid.uuid4().hex[:8]}",
                "author": collection.author,
                "version": collection.version,
                "content": json.dumps(collection.content_json),
                "pins": json.dumps(collection.content_json.get("manifest_pins") or []),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO collection_install (install_id, collection_id, collection_version, organisation_id, status, registry_sourced, agents_granted, resolved_manifest, connector_checklist, created_by) VALUES (:iid, :cid, :version, :oid, 'installed', false, false, :manifest, '[]'::json, :uid)"
            ),
            {
                "iid": str(install_id),
                "cid": str(collection_id),
                "version": collection.version,
                "oid": str(org_id),
                "manifest": json.dumps({risk_tiered_review.INSTALL_CONFIG_KEY: {risk_tiered_review.TIER_LIGHT: "old-light"}}),
                "uid": str(account_id),
            },
        )
    return url.replace("{primitive_id}", str(collection_id)).replace("{install_id}", str(install_id))


_TRIGGER_CONFIG_SEEDS = {"polling_trigger": "polling", "ongoing_trigger": "ongoing"}


async def _seed_minimal_pipeline(
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    name_prefix: str,
) -> uuid.UUID:
    """Seed a runnable pipeline carrying the minimal manual node."""
    pipeline_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        from tests.helpers.run_binding import insert_local_profile

        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=account_id)
        await conn.execute(
            text(
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                    "profile_id, workspace_id) VALUES (:id, :oid, :name, :uid, 50, 120, 300, '{}'::json, (:graph)::json, 'manual_ap"
                    "proval', 'org', :profile, test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": f"{name_prefix}-{pipeline_id.hex[:8]}",
                "uid": str(account_id),
                "graph": json.dumps(_MINIMAL_GRAPH_NODES),
                "profile": str(profile_id),
            },
        )
    return pipeline_id


async def _seed_webhook_trigger(
    url: str,
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    trigger_type: str = "webhook",
) -> str:
    """Seed a runnable pipeline + an HMAC-protected webhook trigger.

    The pipeline carries the minimal manual node ``create_snapshot_from_live_graph``
    needs; the trigger stores the sample's HMAC secret so the signed delivery
    authenticates. Returns the sample URL with ``{trigger_id}`` filled in.
    """
    pipeline_id = await _seed_minimal_pipeline(db_engine, org_id, account_id, name_prefix="contract-webhook")
    trigger_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO triggers (id, organisation_id, pipeline_id, name, trigger_type, active, max_concurrent_runs, config_json, account_id, run_kind, daily_spend_limit) VALUES (:id, :oid, :pid, :name, :trigger_type, true, 1, (:config)::jsonb, :uid, 'run', :spend_limit)",
            ),
            {
                "id": str(trigger_id),
                "oid": str(org_id),
                "pid": str(pipeline_id),
                "name": f"contract-webhook-{trigger_id.hex[:8]}",
                "trigger_type": trigger_type,
                "spend_limit": 5 if trigger_type == "ongoing" else None,
                "config": json.dumps({"hmac_secret": _WEBHOOK_HMAC_SECRET}),
                "uid": str(account_id),
            },
        )
    return url.replace("{trigger_id}", str(trigger_id)).replace("{pipeline_id}", str(pipeline_id))


async def _seed_observability_alert_create(
    url: str,
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
) -> tuple[str, str]:
    """Seed a runnable pipeline + Sentry connector for the live trigger-create sample.

    Returns the URL with ``{pipeline_id}`` filled and the connector's id string
    (injected into the sample's ``config_json.connector_instance_id``).
    """
    pipeline_id = await _seed_minimal_pipeline(db_engine, org_id, account_id, name_prefix="contract-obs-alert")
    connector_id = uuid.uuid4()
    credentials = {
        "token": "contract-sentry-token",
        "webhook_signing_secret": "contract-sentry-client-secret",
    }
    ciphertext = Fernet(get_settings().fernet_key.encode()).encrypt(json.dumps(credentials).encode("utf-8"))
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO connector_instances (id, organisation_id, name, connector_type_id, account_id, credentials_ciphertext, config_json, allowed_operations, status, visibility, workspace_id) VALUES (:id, :oid, :name, :ctype, :aid, :cred, (:config)::json, '[]'::json, 'active', 'org', test_default_workspace(:oid))",  # noqa: E501
            ),
            {
                "id": str(connector_id),
                "oid": str(org_id),
                "name": f"contract-obs-sentry-{connector_id.hex[:8]}",
                "ctype": "sentry",
                "aid": str(account_id),
                "cred": ciphertext,
                "config": json.dumps({"organization": "contract", "base_url": "https://sentry.io"}),
            },
        )
    return url.replace("{pipeline_id}", str(pipeline_id)), str(connector_id)


async def _seed_run_start(
    seed: str,
    url: str,
    client: AsyncClient,
    db_engine: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    headers: dict[str, str],
) -> str:
    """Create the rows a run-start sample's path names, and fill the path in.

    Only the pipeline (and the failed status a recovery needs) is written
    directly. The run, its snapshot, the variant group and the source batch all
    come from the real API, so each row has the shape production gives it.
    """
    pipeline_id = uuid.uuid4()
    name = f"contract-run-start-{pipeline_id.hex[:8]}"
    async with db_engine.connect() as conn, conn.begin():
        from tests.helpers.run_binding import insert_local_profile

        profile_id = await insert_local_profile(conn, org_id=org_id, account_id=account_id)
        await conn.execute(
            text(
                (
                    "INSERT INTO pipelines (id, organisation_id, name, account_id, max_concurrent_runs, lock_wait_timeout_seconds, "
                    "node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility, environment_"
                    "profile_id, workspace_id) VALUES (:id, :oid, :name, :uid, 50, 120, 300, '{}'::json, (:graph)::json, 'manual_ap"
                    "proval', 'org', :profile, test_default_workspace(:oid))"
                ),
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": name,
                "uid": str(account_id),
                "graph": json.dumps([{"id": _RUN_START_NODE_ID, "node_type": "manual", "position": {"x": 0, "y": 0}}]),
                "profile": str(profile_id),
            },
        )

    triggered = await client.post("/api/v1/runs", json={"pipeline_id": str(pipeline_id)}, headers=headers)
    assert triggered.status_code == 202, f"seed POST /api/v1/runs -> {triggered.status_code}: {triggered.text}"
    run_id = triggered.json()["run_id"]
    if seed in {"run", "detection_only_run", "run_attempt", "agent_activity_run"}:
        if seed == "detection_only_run":
            from sqlalchemy.ext.asyncio import async_sessionmaker

            from farna.db.crud.detection_only import record_hook_output_for_run

            factory = async_sessionmaker(db_engine, expire_on_commit=False)
            async with factory() as session, session.begin():
                record_hook_output_for_run(
                    session,
                    run_id=uuid.UUID(run_id),
                    hook_name="pre-commit",
                    output={"violations": 1},
                    author="harness-runner",
                    summary="Hook reported one finding.",
                )
        if seed == "agent_activity_run":
            from sqlalchemy.ext.asyncio import async_sessionmaker

            from farna.db.crud.observation_capture import capture_record

            factory = async_sessionmaker(db_engine, expire_on_commit=False)
            async with factory() as session, session.begin():
                capture_record(
                    session,
                    run_id=uuid.UUID(run_id),
                    record_class="configuration_snapshot",
                    payload={
                        "snapshot_id": str(uuid.uuid4()),
                        "pipeline_id": str(pipeline_id),
                        "contract_version": "1",
                        "provenance": "observed",
                        "configuration": {"trigger_type": "manual"},
                    },
                )
                capture_record(
                    session,
                    run_id=uuid.UUID(run_id),
                    record_class="approval",
                    payload={
                        "approval_id": "approval-1",
                        "decision": "approved",
                        "provenance": "attested",
                    },
                )
        if seed == "run_attempt":
            from sqlalchemy.ext.asyncio import async_sessionmaker

            from farna.db.crud.run_attempts import close_attempt, start_attempt

            factory = async_sessionmaker(db_engine, expire_on_commit=False)
            async with factory() as session, session.begin():
                await start_attempt(session, uuid.UUID(run_id), model_used="contract-model")
                await close_attempt(
                    session,
                    uuid.UUID(run_id),
                    terminal_reason="stall",
                    error_code="executor_stalled",
                )
        return url.replace("{run_id}", run_id)
    if seed == "failed_run":
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(text("UPDATE runs SET status = 'failed', completed_at = now() WHERE id = :id"), {"id": run_id})
        return url.replace("{run_id}", run_id).replace("{node_id}", _RUN_START_NODE_ID)

    async with db_engine.connect() as conn:
        snapshot_id = (await conn.execute(text("SELECT snapshot_id FROM runs WHERE id = :id"), {"id": run_id})).scalar_one()
    group = await client.post(
        "/api/v1/variant-groups",
        json={
            "pipeline_id": str(pipeline_id),
            "name": name,
            "variants": [{"snapshot_id": str(snapshot_id), "name": "baseline"}],
            # The quota counts the pipeline's pending runs, the seed run included.
            "max_concurrent_runs": 50,
        },
        headers=headers,
    )
    assert group.status_code == 201, f"seed POST /api/v1/variant-groups -> {group.status_code}: {group.text}"
    group_id = group.json()["id"]
    if seed == "deleted_variant_group":
        deleted = await client.delete(f"/api/v1/variant-groups/{group_id}", headers=headers)
        assert deleted.status_code == 204, f"seed DELETE variant group -> {deleted.status_code}: {deleted.text}"
    if seed in {"variant_group", "deleted_variant_group"}:
        return url.replace("{group_id}", group_id)

    assert seed == "variant_batch", f"unknown seed {seed!r}"
    fired = await client.post(f"/api/v1/variant-groups/{group_id}/batch-run", json={"input_payload": {}}, headers=headers)
    assert fired.status_code == 200, f"seed batch-run -> {fired.status_code}: {fired.text}"
    return url.replace("{batch_id}", fired.json()["batch_id"])


async def _seed_login_account(db_engine: Any, account_id: uuid.UUID) -> str:
    """Give the fresh write-org account a real password for the login sample."""
    from farna.auth.passwords import hash_password

    async with db_engine.connect() as conn, conn.begin():
        email = (await conn.execute(text("SELECT email FROM accounts WHERE id = :id"), {"id": str(account_id)})).scalar_one()
        await conn.execute(
            text("UPDATE accounts SET password_hash = :hash WHERE id = :id"),
            {"hash": hash_password(_REFRESH_SESSION_PASSWORD), "id": str(account_id)},
        )
    return str(email)


async def _seed_refresh_session(client: AsyncClient, db_engine: Any, account_id: uuid.UUID) -> None:
    """Log in through the real API to mint a genuine refresh cookie.

    The refresh route reads its only credential from the httpOnly cookie a real
    password login issues, so the live case cannot forge it. The ``write_org``
    account is seeded with a literal ``'hash'`` placeholder that cannot
    authenticate, so stamp a real bcrypt hash first, then log in and set the
    issued cookie on the client (the recommended path; per-request ``cookies=``
    is deprecated) for the refresh call to carry.
    """
    from farna.api.routes.auth import REFRESH_COOKIE

    email = await _seed_login_account(db_engine, account_id)
    login = await client.post("/api/v1/auth/login", json={"email": email, "password": _REFRESH_SESSION_PASSWORD})
    assert login.status_code == 200, f"seed POST /api/v1/auth/login -> {login.status_code}: {login.text}"
    refresh_token = login.cookies.get(REFRESH_COOKIE)
    assert refresh_token, f"login did not set the {REFRESH_COOKIE} cookie"
    client.cookies.set(REFRESH_COOKIE, refresh_token)


@pytest.mark.parametrize("sample", SAMPLED_ROUTES, ids=[route["operation_id"] for route in SAMPLED_ROUTES])
async def test_live_response_matches_openapi_and_generated_type(
    sample: dict[str, Any],
    accepting_run_dispatch: None,
    integration_client: AsyncClient,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
    db_engine: Any,
    write_org: tuple[uuid.UUID, uuid.UUID],
    rerun_source_run: uuid.UUID | None,
) -> None:
    """Call the real endpoint and check the live body against both contracts."""
    from farna.api.main import app

    url = sample.get("request_path", sample["path"])
    if rerun_source_run is not None:
        url = sample["request_path"].format(run_id=rerun_source_run)
    # A write sample needs a real, freshly materialised row and therefore its
    # own seeded org with the one model backend the companion agent requires;
    # the read samples run against the shared ``test_org``.
    if sample["method"] == "get":
        org_id, account_id = test_org, test_user
    else:
        org_id, account_id = write_org

    if sample.get("seed_catalog"):
        await _seed_feature_flag_catalog(db_engine)
    if sample.get("seed_template"):
        template_id = await _seed_template_primitive(db_engine, org_id, account_id)
        url = sample["path"].replace("{primitive_id}", str(template_id)).replace("{template_id}", str(template_id))

    headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=bool(sample.get('system_admin')))}"}
    if "{profile_id}" in url:
        # A write route whose path names an existing row needs one. Create it
        # through the same real API in the same fresh org, so the seeding path
        # is exercised too and nothing leaks into the shared test org.
        seeded = await integration_client.post(
            "/api/v1/environment-profiles",
            json={
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
                "name": f"contract-roundtrip-{uuid.uuid4().hex[:8]}",
                "provider_type": "local_docker",
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/environment-profiles -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{profile_id}", seeded.json()["id"])
    if "{folder_id}" in url:
        # The delete route targets one allowlisted workspace folder. Seed it
        # through the real add route in the same fresh org (recording the
        # existing repo root as a folder); the delete only removes that
        # allowlist entry and never touches the directory.
        seeded_folder = await integration_client.post(
            "/api/v1/runners/workspaces",
            json={"path": str(_REPO_ROOT), "name": f"contract-roundtrip-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded_folder.status_code == 201, f"seed POST /api/v1/runners/workspaces -> {seeded_folder.status_code}: {seeded_folder.text}"
        url = url.replace("{folder_id}", seeded_folder.json()["id"])
    if "{workspace_id}" in url:
        seeded_workspace = await integration_client.post(
            "/api/v1/workspaces",
            json={"name": f"contract-workspace-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded_workspace.status_code == 201, f"seed POST /api/v1/workspaces -> {seeded_workspace.status_code}: {seeded_workspace.text}"
        url = url.replace("{workspace_id}", seeded_workspace.json()["id"])
    request_json = sample.get("request_json")
    if sample["path"] == "/api/v1/libraries/{primitive_id}/onboarding-pipeline" and request_json is not None:
        request_json = {**request_json, "model_backend_id": str(_write_org_backend_id(org_id))}
    if sample["path"] == "/api/v1/environment-profiles" and sample["method"] == "post" and request_json is not None:
        request_json = {**request_json, "workspace_id": str(await default_workspace_id(db_engine, org_id))}
    if sample.get("seed") == "tier_backend_mapping":
        # Seed a published risk-tiered collection install whose stored mapping is
        # PARTIAL (light bound only), so the response's readiness verdict must
        # flip to runnable only because this PATCH completed it.
        url = await _seed_tier_backend_mapping_install(url, db_engine, org_id, account_id)
    elif sample.get("seed") == "webhook_trigger":
        url = await _seed_webhook_trigger(url, db_engine, org_id, account_id)
    elif sample.get("seed") == "observability_alert_create":
        url, connector_instance_id = await _seed_observability_alert_create(url, db_engine, org_id, account_id)
        request_json = {
            **(request_json or {}),
            "config_json": {"connector_instance_id": connector_instance_id},
        }
    elif sample.get("seed") in _TRIGGER_CONFIG_SEEDS:
        url = await _seed_webhook_trigger(url, db_engine, org_id, account_id, _TRIGGER_CONFIG_SEEDS[sample["seed"]])
    elif sample.get("seed") == "refresh_session":
        # The refresh credential is the httpOnly cookie a real password login
        # mints; log in through the same API so the client carries that cookie.
        await _seed_refresh_session(integration_client, db_engine, account_id)
    elif sample.get("seed") == "login_session":
        # The login route authenticates against the stored bcrypt hash; the
        # fresh write_org account has a non-loggable placeholder, so stamp a
        # real password and target that account's actual email in the body.
        request_json = {**(request_json or {}), "email": await _seed_login_account(db_engine, account_id)}
    elif sample.get("seed") == "clone_pipeline":
        seeded_workspace = await integration_client.post(
            "/api/v1/workspaces",
            json={"name": f"contract-workspace-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded_workspace.status_code == 201, f"seed POST /api/v1/workspaces -> {seeded_workspace.status_code}: {seeded_workspace.text}"
        seeded_pipeline = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": seeded_workspace.json()["id"], "name": f"contract-source-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded_pipeline.status_code == 201, f"seed POST /api/v1/pipelines -> {seeded_pipeline.status_code}: {seeded_pipeline.text}"
        url = url.replace("{pipeline_id}", seeded_pipeline.json()["id"])
        request_json = {**(request_json or {}), "workspace_id": seeded_workspace.json()["id"]}
    elif "seed" in sample:
        url = await _seed_run_start(sample["seed"], url, integration_client, db_engine, org_id, account_id, headers)
    params = sample.get("params")
    if sample.get("seed_params_run"):
        # The sample names the row it targets in a QUERY parameter (the evidence
        # pack is scoped to one run). Seed a real run and inject its id into a
        # COPY of the params - the shared ``SAMPLED_ROUTES`` dict is reused
        # across parametrised items, so it must never be mutated.
        seeded_run_id = await _seed_run_start("run", "{run_id}", integration_client, db_engine, org_id, account_id, headers)
        params = {**(params or {}), "run_id": seeded_run_id}
    if sample.get("sign_webhook"):
        # The delivery must be HMAC-signed over the exact raw bytes. Background
        # dispatch is stubbed so no Redis/SAQ is needed.
        raw_body = json.dumps(sample["request_json"]).encode()
        timestamp = str(int(time.time()))
        signature = "sha256=" + hmac.new(_WEBHOOK_HMAC_SECRET.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
        with patch("farna.api.routes.webhooks.dispatch_run", new=AsyncMock(return_value=("enqueued", "contract-job"))):
            response = await integration_client.request(
                sample["method"].upper(),
                url,
                content=raw_body,
                headers={
                    **headers,
                    "Content-Type": "application/json",
                    "X-Farna-Control-Timestamp": timestamp,
                    "X-Farna-Control-Webhook-Secret": signature,
                },
            )
    elif sample["method"] == "get":
        response = await integration_client.get(url, headers=headers, params=params)
    else:
        # A sample that declares no request body (``no_request_body``) or carries
        # no ``request_json`` sends no body; everything else sends its payload.
        request_kwargs = {} if sample.get("no_request_body") or request_json is None else {"json": request_json}
        response = await integration_client.request(sample["method"].upper(), url, headers=headers, **request_kwargs)
    expected_status = sample.get("expected_status", 200)
    assert response.status_code == expected_status, f"{sample['method'].upper()} {url} -> {response.status_code}: {response.text}"

    body = response.json()
    app_schema = app.openapi()

    problems = wire_mismatches(app_schema, _openapi_response_schema(app_schema, sample["path"], sample["method"], str(expected_status)), body)
    assert not problems, f"{sample['method'].upper()} {sample['path']} disagrees with the OpenAPI schema:\n  " + "\n  ".join(problems) + "\n\nLive body: " + json.dumps(body, indent=2, sort_keys=True)

    text = _frontend_schema_text()
    type_name = _ts_operation_response_type(text, sample["operation_id"])
    assert type_name is not None, f"{sample['operation_id']} has no generated frontend type"
    if type_name == INLINE_RESPONSE_TYPE:
        # A free-form (``dict[str, Any]``) response has no named generated model;
        # the inline expression is still checked, so the route's wire shape is
        # validated rather than skipped.
        frontend_expr = _ts_inline_response_expression(text, sample["operation_id"])
    else:
        props = _ts_interface_props(text, type_name)
        assert props, f"{type_name} has no top-level properties in the generated frontend type"
        frontend_expr = f'components["schemas"]["{type_name}"]'
        openapi_node = _openapi_response_schema(app_schema, sample["path"], sample["method"], str(expected_status))
        if openapi_node.get("type") == "array":
            frontend_expr += "[]"
    frontend_problems = frontend_wire_mismatches(text, frontend_expr, body)
    assert not frontend_problems, f"live body disagrees with generated frontend type {type_name}:\n  " + "\n  ".join(frontend_problems)

    if sample.get("seed") == "tier_backend_mapping":
        # The one thing the wire-shape checks cannot assert is SEMANTICS: the
        # route must persist the supplied mapping and reflect it in readiness.
        expected_mapping = sample["request_json"]["tier_backend_mapping"]
        assert body["resolved_manifest"]["tier_backend_mapping"] == expected_mapping
        assert body["runnable"] is True
        assert body["readiness"] == {"runnable": True, "unmet": []}

    if sample["path"] == "/api/v1/libraries/{primitive_id}/onboarding-pipeline":
        agent_ids = [entity["entity_id"] for entity in body["installed_entities"] if entity["entity_type"] == "agent"]
        assert agent_ids, "onboarding install returned no agent entities"
        async with db_engine.connect() as conn:
            for agent_id in agent_ids:
                bound_backend = (await conn.execute(sqlalchemy.text("SELECT model_backend_id FROM agents WHERE id = :id"), {"id": agent_id})).scalar_one()
                assert str(bound_backend) == str(_write_org_backend_id(org_id))

    if sample["path"] == "/api/v1/admin/audit/evidence-pack":
        # A real run now backs the sample, so the pack must carry that run's
        # signed delivery record as an extra file (FAR-2814) - a SEMANTIC claim
        # the wire/OpenAPI checks cannot assert.
        assert body["manifest"]["run_record_file"] == "run-record.json"
        assert "run-record.json" in body["files"]

    if sample["path"] == "/api/v1/admin/audit/verify":
        assert isinstance(body.get("continuity"), dict), body
        assert body["continuity"]["status"] in {"verified", "lapse_detected", "broken_chain", "unverified"}, body
        assert "expected_activity" in body["continuity"], body

    if sample["path"] == "/api/v1/auth/login":
        # The login success body is inline ``unknown`` (the handler returns a
        # JSONResponse), so the generic wire checks accept anything. The minted
        # browser token pair and httpOnly refresh cookie ARE the round-trip
        # (FAR-3496 wrapped the handler in the durable per-account lockout):
        # assert the access token decodes for the account that logged in and
        # the httpOnly refresh cookie is still issued.
        from farna.api.routes.auth import REFRESH_COOKIE

        access_token = body.get("access_token")
        assert isinstance(access_token, str), f"login body carries no access_token: {body!r}"
        assert access_token.count(".") == 2, f"access_token is not a JWT: {access_token!r}"
        assert body.get("token_type") == "bearer", body
        assert body.get("requires_bootstrap") is False, body
        assert body.get("must_change_password") is False, body
        principal = decode_principal(access_token, _VALID_32)
        assert principal.account_id == account_id, f"login token is for {principal.account_id}, not {account_id}"
        assert principal.is_system_admin is False, "the sample account is not a system admin"
        assert response.cookies.get(REFRESH_COOKIE), "login did not set the refresh cookie"

    if sample["path"] == "/api/v1/auth/refresh":
        # The route's success body is inline ``unknown`` in the contract, so the
        # generic wire checks above accept anything. The rotated access token IS
        # the round-trip (FAR-3094): assert its shape and that it decodes to a
        # real access token for the account that logged in, carrying the LIVE
        # ``is_system_admin`` flag rather than a stale refresh-token claim.
        access_token = body.get("access_token")
        assert isinstance(access_token, str), f"refresh body carries no access_token: {body!r}"
        assert access_token.count(".") == 2, f"access_token is not a JWT: {access_token!r}"
        assert body.get("token_type") == "bearer", body
        principal = decode_principal(access_token, _VALID_32)
        assert principal.account_id == account_id, f"rotated token is for {principal.account_id}, not {account_id}"
        assert principal.is_system_admin is False, "the sample account is not a system admin"

    if sample["path"] == "/api/v1/runs/{run_id}/attempts":
        # FAR-3057 SEMANTIC round-trip: the seeded legacy raw spelling
        # (``executor_stalled``) is presented as its canonical dotted code.
        assert body["total"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["attempt_index"] == 0
        assert body["items"][0]["terminal_reason"] == "stall"
        assert body["items"][0]["error_code"] == "agent.stall"

    if sample["path"] == "/api/v1/runs/{run_id}/authored-values":
        assert body["provenance"] == "run_snapshot"
        assert body["snapshot_id"]
        assert body["snapshot_version"] >= 1
        assert isinstance(body["nodes"], dict)

    if sample["path"] == "/api/v1/runs/{run_id}/detection-only-outputs":
        # FLOOR-03 SEMANTIC round-trip: the live response labels detection-only
        # with reported provenance and attaches no prevention claim.
        assert body["label"] == "detection-only"
        assert body["provenance_class"] == "reported"
        assert body["detection_only"] is True
        assert body["outputs"]
        item = body["outputs"][0]
        assert item["label"] == "detection-only"
        assert item["provenance_class"] == "reported"
        assert item["detection_only"] is True
        assert item["author"] == "harness-runner"
        assert item["source_kind"] == "in_harness_hook"
        assert not find_prevention_claims(json.dumps(body))

    if sample["path"] == "/api/v1/runs/{run_id}/agent-activity":
        assert body["capture_scope"] == "metadata_and_configuration"
        assert body["capture_degraded"] is False
        assert body["capability_deltas_unavailable"] is False
        assert body["degraded_capture_count"] == 0
        assert body["configuration_snapshots"]
        assert body["configuration_snapshots"][0]["provenance"] == "observed"
        assert body["approvals"]
        assert body["approvals"][0]["fields"]["decision"] == "approved"
        assert "raw_reasoning" not in json.dumps(body)
        assert "See every internals" not in json.dumps(body)


async def test_live_valid_invite_token_reports_the_invited_identity(
    integration_client: AsyncClient,
    db_engine: Any,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    """The probe's ``valid`` wire shape, from a REAL seeded invitation.

    The unit tests mock the session, so they cannot prove the live body: that the
    verdict, the invited email and the inviting organisation's name all survive
    the bootstrap-scoped reads and the ``exclude_none`` serialisation, and that
    probing left the invitation redeemable (it is READ-ONLY). The terminal
    states' wire shape is the live ``SAMPLED_ROUTES`` case for the same path; the
    unusable one is pinned exactly here too, because "no identity leak" is a
    claim about ABSENT keys that a schema check cannot make.
    """
    from farna.db.crud.invitations import hash_invitation_token

    token = f"contract-roundtrip-live-invite-{uuid.uuid4().hex}"
    invitation_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        org_name = (await conn.execute(text("SELECT name FROM organisations WHERE id = :id"), {"id": str(test_org)})).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO invitations (id, organisation_id, email, display_name, org_role, token_hash, invited_by, expires_at) VALUES (:id, :oid, :email, :name, 'runner', :hash, :by, :exp)",
            ),
            {
                "id": str(invitation_id),
                "oid": str(test_org),
                "email": "live-invite@example.com",
                "name": "Live Invite",
                "hash": hash_invitation_token(token),
                "by": str(test_user),
                "exp": datetime.now(UTC) + timedelta(hours=1),
            },
        )

    response = await integration_client.post("/api/v1/auth/accept-invite/validate", json={"token": token})

    assert response.status_code == 200, response.text
    assert response.json() == {"state": "valid", "email": "live-invite@example.com", "organisation_name": org_name}

    # The probe must not have consumed what it only inspected.
    async with db_engine.connect() as conn:
        consumed_at = (await conn.execute(text("SELECT consumed_at FROM invitations WHERE id = :id"), {"id": str(invitation_id)})).scalar_one()
    assert consumed_at is None, "the read-only probe consumed the invitation it inspected"

    unusable = await integration_client.post("/api/v1/auth/accept-invite/validate", json={"token": f"unusable-{uuid.uuid4().hex}"})
    assert unusable.status_code == 200, unusable.text
    assert unusable.json() == {"state": "not_found"}, "an unusable token must not disclose the invited identity"


async def test_workspace_contract_refusals(
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    write_org: tuple[uuid.UUID, uuid.UUID],
) -> None:
    """Pin the workspace contract's refusal arms through the real ASGI app."""
    org_id, account_id = write_org
    headers = {"Authorization": f"Bearer {_token(org_id, account_id)}"}
    workspace = await integration_client.post(
        "/api/v1/workspaces",
        json={"name": f"contract-refusal-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    assert workspace.status_code == 201, workspace.text
    workspace_id = workspace.json()["id"]
    pipeline = await integration_client.post(
        "/api/v1/pipelines",
        json={"workspace_id": workspace_id, "name": f"contract-refusal-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    assert pipeline.status_code == 201, pipeline.text

    missing_workspace = await integration_client.post(
        f"/api/v1/pipelines/{pipeline.json()['id']}/clone",
        json={"name": "Copy without a workspace"},
        headers=headers,
    )
    assert missing_workspace.status_code == 422, missing_workspace.text
    assert missing_workspace.json()["code"] == "workspace_required"

    missing = await integration_client.get(f"/api/v1/workspaces/{uuid.uuid4()}", headers=headers)
    assert missing.status_code == 404, missing.text
    missing_delete = await integration_client.delete(f"/api/v1/workspaces/{uuid.uuid4()}", headers=headers)
    assert missing_delete.status_code == 404, missing_delete.text

    team = await integration_client.post(
        "/api/v1/admin/teams",
        json={"name": f"contract-team-{uuid.uuid4().hex[:8]}"},
        headers=headers,
    )
    assert team.status_code == 201, team.text
    private_workspace = uuid.uuid4()
    operator_id = uuid.uuid4()
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO workspaces (id, organisation_id, name, visibility, owner_team_id) VALUES (:id, :oid, :name, 'team', :team)",
            ),
            {"id": str(private_workspace), "oid": str(org_id), "name": f"private-{private_workspace.hex[:8]}", "team": team.json()["id"]},
        )
        await conn.execute(
            text(
                "INSERT INTO accounts (id, email, display_name, password_hash, auth_provider, active) VALUES (:id, :email, :name, 'hash', 'local', true)",
            ),
            {"id": str(operator_id), "email": f"contract-operator-{operator_id.hex[:8]}@example.com", "name": "Contract Operator"},
        )
        await conn.execute(
            text(
                "INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:mid, :aid, :oid, 'operator')",
            ),
            {"mid": str(uuid.uuid4()), "aid": str(operator_id), "oid": str(org_id)},
        )
    operator_token = create_access_token(
        subject=f"user-{operator_id.hex[:8]}",
        secret_key=_VALID_32,
        organisation_id=str(org_id),
        account_id=str(operator_id),
        org_role="operator",
        is_system_admin=False,
        client_kind="browser",
    )
    forbidden = await integration_client.get(
        f"/api/v1/workspaces/{private_workspace}",
        headers={"Authorization": f"Bearer {operator_token}"},
    )
    assert forbidden.status_code == 404, forbidden.text


async def test_verification_key_not_configured_is_a_rendered_problem_detail(
    integration_client: AsyncClient,
    test_org: uuid.UUID,
    test_user: uuid.UUID,
) -> None:
    """The unconfigured-key 404 is checked as the wire body the app actually sends.

    Regression for FAR-2992: the route raises ``HTTPException(404, detail={...})``
    but the unit test calls the handler directly, so it never proves the body the
    ASGI app emits. This case goes through the real app and the registered
    exception handler and pins the RFC 9457 shape (and the machine-readable
    ``code``) a client parses for a stable "no signing key configured" state -
    not an outage, and not a caller error.
    """
    headers = {"Authorization": f"Bearer {_token(test_org, test_user)}"}
    failing = patch(
        "farna.api.routes.audit.configured_public_key_pem",
        side_effect=EvidenceSigningError("No evidence signing key configured — set FARNA_CONTROL_EVIDENCE_SIGNING_KEY."),
    )
    with failing:
        response = await integration_client.get("/api/v1/admin/audit/verification-key", headers=headers)

    assert response.status_code == 404, response.text
    body = response.json()
    assert body["status"] == 404
    assert body["type"] == "urn:problem:modulo:not_found"
    assert body["code"] == "evidence_signing_not_configured"
    assert "signing key is configured" in body["detail"]


# ---------------------------------------------------------------------------
# Shaped responses: lists, empty 204 bodies, event streams and binary downloads
# (FAR-2923, FAR-2922)
# ---------------------------------------------------------------------------
# The cases above all describe a single JSON object. These shapes need their
# own rules:
#
# * ``list``: the generated frontend type keeps its array, the response is a
#   non-empty JSON array (an empty one would check no item at all) and every
#   item is checked against both contracts.
# * ``empty``: both contracts declare a 204 with no content, and the live
#   response has that status and a zero-length body.
# * ``stream``: both contracts declare ``text/event-stream`` and nothing else,
#   the live response carries that content type, and every frame is one declared
#   ``event:`` line plus one ``data:`` JSON object with exactly the declared
#   keys. The live case never calls a model: ``fake_stream_model`` replaces it.
# * ``binary``: both contracts declare only the sample's ``media_type`` (for
#   example ``application/zip``), OpenAPI types it as ``string``/``binary`` and
#   the generated frontend type maps it to ``string``; the live response carries
#   that content type and a non-empty body beginning with ``binary_magic_hex``
#   when declared.
#
# A sample declares ``path``, ``method``, ``operation_id`` and
# ``response_shape``; ``request_path`` and ``request_json`` as above (POST, PUT
# and PATCH need a body); ``expected_status`` (default 200, always 204 for
# ``empty``); and a representative ``sample_response`` for ``list`` (a list) and
# ``stream`` (the raw event text). A ``stream`` sample also declares
# ``stream_events`` (``{event: {data key: JSON type}}``),
# ``stream_required_events`` (each must appear) and ``stream_terminal_event``
# (appears exactly once, last).
SHAPED_SAMPLED_ROUTES: tuple[dict[str, Any], ...] = (
    {
        # FAR-2993 gated ``delete_user_skill`` behind the assistant flag (the
        # handler changed). It answers 204 with no body, so it is a shaped
        # ``empty`` case rather than a JSON-payload contract sample. The live
        # case seeds a real skill through the same API first (``seed``).
        "path": "/api/v1/me/assistant/skills/{skill_id}",
        "request_path": "/api/v1/me/assistant/skills/{skill_id}",
        "method": "delete",
        "operation_id": "delete_user_skill_api_v1_me_assistant_skills__skill_id__delete",
        "response_shape": "empty",
        "seed": "user_skill",
    },
    {
        # FAR-3177 changed this admin DELETE handler; it answers 204 with no
        # body, so it is a shaped ``empty`` case. The live case seeds the row
        # through the same real API first (``seed``).
        "path": "/api/v1/admin/publishers/{publisher_id}",
        "request_path": "/api/v1/admin/publishers/{publisher_id}",
        "method": "delete",
        "operation_id": "admin_delete_publisher_api_v1_admin_publishers__publisher_id__delete",
        "response_shape": "empty",
        "seed": "admin_publisher",
    },
    {
        # FAR-3177 changed this admin DELETE handler; it answers 204 with no
        # body, so it is a shaped ``empty`` case. The live case seeds the row
        # through the same real API first (``seed``).
        "path": "/api/v1/admin/teams/{team_id}",
        "request_path": "/api/v1/admin/teams/{team_id}",
        "method": "delete",
        "operation_id": "admin_delete_team_api_v1_admin_teams__team_id__delete",
        "response_shape": "empty",
        "seed": "admin_team",
    },
    {
        # FAR-3177 changed this admin DELETE handler; it answers 204 with no
        # body, so it is a shaped ``empty`` case. The live case seeds the row
        # through the same real API first (``seed``).
        "path": "/api/v1/admin/users/invitations/{invitation_id}",
        "request_path": "/api/v1/admin/users/invitations/{invitation_id}",
        "method": "delete",
        "operation_id": "admin_revoke_invitation_api_v1_admin_users_invitations__invitation_id__delete",
        "response_shape": "empty",
        "seed": "admin_invitation",
    },
    # The check rename sweep (FAR-3306/FAR-3307) changed these DELETE
    # handlers; each answers 204 with no body, so they are shaped ``empty``
    # cases and the live case seeds the row through the same real API first.
    {
        "path": "/api/v1/check-datasets/{dataset_id}",
        "request_path": "/api/v1/check-datasets/{dataset_id}",
        "method": "delete",
        "operation_id": "delete_check_dataset_api_v1_check_datasets__dataset_id__delete",
        "response_shape": "empty",
        "seed": "check_dataset",
    },
    {
        "path": "/api/v1/check-suites/{suite_id}",
        "request_path": "/api/v1/check-suites/{suite_id}",
        "method": "delete",
        "operation_id": "delete_check_suite_api_v1_check_suites__suite_id__delete",
        "response_shape": "empty",
        "seed": "check_suite",
    },
    {
        "path": "/api/v1/checks/{check_id}",
        "request_path": "/api/v1/checks/{check_id}",
        "method": "delete",
        "operation_id": "delete_check_definition_api_v1_checks__check_id__delete",
        "response_shape": "empty",
        "seed": "check_definition",
    },
    {
        "path": "/api/v1/checks/{check_id}/policy-gate",
        "request_path": "/api/v1/checks/{check_id}/policy-gate",
        "method": "delete",
        "operation_id": "delete_policy_gate_api_v1_checks__check_id__policy_gate_delete",
        "response_shape": "empty",
        "seed": "check_policy_gate",
    },
    {
        # FAR-3462 removed the retired per-node reference scan from this
        # delete handler; it answers 204 with no body, so it is a shaped
        # ``empty`` case. The live case seeds the row through the same real
        # API first (``seed``).
        "path": "/api/v1/node-categories/{category_id}",
        "request_path": "/api/v1/node-categories/{category_id}",
        "method": "delete",
        "operation_id": "delete_node_category_endpoint_api_v1_node_categories__category_id__delete",
        "response_shape": "empty",
        "seed": "node_category",
    },
    {
        # FAR-3512 extended the reference scan to graph nodes, composite
        # templates and snapshot pins; the handler still answers 204 with no
        # body, so it is a shaped ``empty`` case seeded through the same API.
        "path": "/api/v1/environment-profiles/{profile_id}",
        "request_path": "/api/v1/environment-profiles/{profile_id}",
        "method": "delete",
        "operation_id": "delete_profile_api_v1_environment_profiles__profile_id__delete",
        "response_shape": "empty",
        "seed": "environment_profile",
    },
    {
        "path": "/api/v1/admin/orgs/{org_id}/members/{account_id}",
        "request_path": "/api/v1/admin/orgs/{org_id}/members/{account_id}",
        "method": "delete",
        "operation_id": "admin_delete_org_member_api_v1_admin_orgs__org_id__members__account_id__delete",
        "response_shape": "empty",
        "seed": "org_member",
        "system_admin": True,
    },
    {
        "path": "/api/v1/snippets/{snippet_id}",
        "request_path": "/api/v1/snippets/{snippet_id}",
        "method": "delete",
        "operation_id": "delete_snippet_endpoint_api_v1_snippets__snippet_id__delete",
        "response_shape": "empty",
        "seed": "snippet",
    },
    {
        "path": "/api/v1/snippet-folders/{folder_id}",
        "request_path": "/api/v1/snippet-folders/{folder_id}",
        "method": "delete",
        "operation_id": "delete_snippet_folder_endpoint_api_v1_snippet_folders__folder_id__delete",
        "response_shape": "empty",
        "seed": "snippet_folder",
    },
    {
        "path": "/api/v1/tags/{tag_id}",
        "request_path": "/api/v1/tags/{tag_id}",
        "method": "delete",
        "operation_id": "delete_tag_endpoint_api_v1_tags__tag_id__delete",
        "response_shape": "empty",
        "seed": "tag",
    },
    {
        # The directory-check connection DELETE answers 204 with no body. The
        # live case saves a connection through the real PUT first.
        "path": "/api/v1/admin/directory-check/connection",
        "request_path": "/api/v1/admin/directory-check/connection",
        "method": "delete",
        "operation_id": "delete_directory_connection_api_v1_admin_directory_check_connection_delete",
        "response_shape": "empty",
        "seed": "directory_connection",
    },
    {
        # FAR-2922 added the release-scoped signed evidence pack download. The
        # success body is binary zip bytes rather than a JSON document, so it is
        # a shaped ``binary`` case. The live case seeds a signed
        # ``release_evidence_records`` row in the fresh write_org and downloads
        # that row's stored pack.
        "path": "/api/v1/compliance/release-evidence/{release_id}/pack",
        "method": "get",
        "operation_id": "get_release_evidence_pack_endpoint_api_v1_compliance_release_evidence__release_id__pack_get",
        "response_shape": "binary",
        "media_type": "application/zip",
        "binary_magic_hex": "504b0304",
        "seed": "release_evidence_pack",
    },
    {
        "path": "/api/v1/workspaces/{workspace_id}",
        "request_path": "/api/v1/workspaces/{workspace_id}",
        "method": "delete",
        "operation_id": "delete_workspace_endpoint_api_v1_workspaces__workspace_id__delete",
        "response_shape": "empty",
        "seed": "workspace",
    },
    {
        # FAR-2042 added the judge-backend registry DELETE (a provenance-
        # preserving disable). It answers 204 with no body, so it is a shaped
        # ``empty`` case; the live case enables the org-scoped typed_judge
        # override for the fresh write_org and seeds the row through the same
        # real API first.
        "path": "/api/v1/judge-backends/{backend_id}",
        "request_path": "/api/v1/judge-backends/{backend_id}",
        "method": "delete",
        "operation_id": "delete_judge_backend_endpoint_api_v1_judge_backends__backend_id__delete",
        "response_shape": "empty",
        "seed": "judge_backend",
    },
)

_EVENT_STREAM = "text/event-stream"
_JSON = "application/json"
_TS_LIST_RE = re.compile(r'components\["schemas"\]\["[^"]+"\]\[\]')
_TS_CONTENT_LINE_RE = re.compile(r'^\s*"([^"]+/[^"]+)": (.+);$', re.MULTILINE)


def _ts_block(text: str, header_pattern: str) -> str | None:
    """The brace-balanced body opened by the first line matching *header_pattern*."""
    header = re.search(header_pattern, text, re.MULTILINE)
    if header is None:
        return None
    opening = header.end() - 1
    depth = 0
    for index in range(opening, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[opening + 1 : index]
    return None


def _ts_response_content(text: str, operation_id: str, status_code: int) -> dict[str, str] | None:
    """``{media type: generated type}`` for exactly one status of one operation.

    ``{}`` means the generated type declares ``content?: never``. ``None`` means
    the operation or status is absent, or its content has a shape this parser
    does not understand, so a caller can never mistake that for "no content".
    Unlike :func:`_ts_operation_response_type` this never reads past the named
    status block, so a 204 is not described by the 422 error that follows it.
    """
    operation = _ts_block(text, rf"^    {re.escape(operation_id)}: \{{")
    if operation is None:
        return None
    responses = _ts_block(operation, r"^\s*responses: \{")
    if responses is None:
        return None
    response = _ts_block(responses, rf"^\s*{status_code}: \{{")
    if response is None:
        return None
    if re.search(r"^\s*content\?: never;$", response, re.MULTILINE):
        return {}
    content = _ts_block(response, r"^\s*content: \{")
    if content is None:
        return None
    return dict(_TS_CONTENT_LINE_RE.findall(content)) or None


def _shaped_status(sample: dict[str, Any]) -> int:
    return int(sample.get("expected_status", 204 if sample["response_shape"] == "empty" else 200))


def _list_contract_mismatches(app_schema: dict[str, Any], declared: dict[str, Any], generated: dict[str, str]) -> list[str]:
    problems: list[str] = []
    node = _resolve_ref(app_schema, declared.get(_JSON, {}).get("schema", {}))
    if node.get("type") != "array":
        problems.append(f"list: the OpenAPI success response is not a JSON array (type {node.get('type')!r})")
    expression = generated.get(_JSON, "")
    if not _TS_LIST_RE.fullmatch(expression):
        problems.append(f"list: the generated frontend type is not an array of a named schema ({expression!r})")
    return problems


def _stream_contract_mismatches(sample: dict[str, Any], declared: dict[str, Any], generated: dict[str, str]) -> list[str]:
    problems: list[str] = []
    if set(declared) != {_EVENT_STREAM}:
        problems.append(f"stream: the OpenAPI success response must declare only {_EVENT_STREAM}, it declares {sorted(declared)}")
    if set(generated) != {_EVENT_STREAM}:
        problems.append(f"stream: the generated frontend type must declare only {_EVENT_STREAM}, it declares {sorted(generated)}")
    events = sample.get("stream_events", {})
    terminal = sample.get("stream_terminal_event")
    if terminal not in events:
        problems.append(f"stream: stream_terminal_event {terminal!r} is not one of the declared stream_events")
    unknown = sorted(set(sample.get("stream_required_events", ())) - set(events))
    if unknown:
        problems.append(f"stream: stream_required_events names undeclared events {unknown}")
    return problems


def _binary_contract_mismatches(sample: dict[str, Any], declared: dict[str, Any], generated: dict[str, str]) -> list[str]:
    problems: list[str] = []
    media_type = sample.get("media_type")
    if not isinstance(media_type, str) or not media_type:
        return ["binary: the sample must declare its media_type"]
    if set(declared) != {media_type}:
        problems.append(f"binary: the OpenAPI success response must declare only {media_type}, it declares {sorted(declared)}")
    node = declared.get(media_type, {}).get("schema", {})
    if node.get("type") != "string" or node.get("format") != "binary":
        problems.append(f"binary: the OpenAPI {media_type} schema must be a binary string (string/binary), it declares {node!r}")
    if set(generated) != {media_type}:
        problems.append(f"binary: the generated frontend type must declare only {media_type}, it declares {sorted(generated)}")
    elif generated.get(media_type) != "string":
        problems.append(f"binary: the generated frontend type for {media_type} must be string, it is {generated.get(media_type)!r}")
    return problems


def shaped_contract_mismatches(sample: dict[str, Any], app_schema: dict[str, Any], ts_text: str) -> list[str]:
    """Every way a shaped sample disagrees with what the two contracts declare."""
    shape = sample.get("response_shape")
    if shape not in {"list", "empty", "stream", "binary"}:
        return [f"unknown response_shape {shape!r}"]
    method = sample["method"]
    operation = app_schema["paths"].get(sample["path"], {}).get(method)
    if operation is None:
        return ["route missing from the OpenAPI schema"]
    if operation.get("operationId") != sample["operation_id"]:
        return [f"operationId is {operation.get('operationId')!r}, the sample expects {sample['operation_id']!r}"]

    status_code = _shaped_status(sample)
    if (shape == "empty") != (status_code == 204) or not 200 <= status_code < 300:
        return [f"{shape}: expected_status {status_code} does not fit this shape"]
    response = operation["responses"].get(str(status_code))
    if response is None:
        return [f"the OpenAPI schema declares no {status_code} response"]
    generated = _ts_response_content(ts_text, sample["operation_id"], status_code)
    if generated is None:
        return [f"no readable generated frontend type for the {status_code} response"]
    declared = response.get("content", {})

    problems: list[str] = []
    if method in {"post", "put", "patch"} and not sample.get("request_json"):
        problems.append("a sampled write route needs a representative request payload")
    if shape == "list":
        problems.extend(_list_contract_mismatches(app_schema, declared, generated))
    elif shape == "stream":
        problems.extend(_stream_contract_mismatches(sample, declared, generated))
    elif shape == "binary":
        problems.extend(_binary_contract_mismatches(sample, declared, generated))
    else:
        if declared:
            problems.append(f"empty: the OpenAPI 204 response declares content {sorted(declared)}")
        if generated:
            problems.append(f"empty: the generated frontend type declares content {sorted(generated)}")
    return problems


def _event_data_mismatches(pointer: str, declared: dict[str, str], raw: str) -> list[str]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return [f"{pointer}: data is not valid JSON ({raw!r})"]
    if not isinstance(data, dict):
        return [f"{pointer}: data is not a JSON object ({raw!r})"]
    if set(data) != set(declared):
        return [f"{pointer}: data keys {sorted(data)} differ from the declared keys {sorted(declared)}"]
    return [f"{pointer}.{key}: expected {kind}, got {type(data[key]).__name__}" for key, kind in declared.items() if not _json_type_matches(kind, data[key])]


def sse_mismatches(sample: dict[str, Any], body: str) -> list[str]:
    """Every way an event-stream body breaks the sample's declared event format."""
    if not body:
        return ["the stream carried no events"]
    if not body.endswith("\n\n"):
        return ["the final event is not terminated by a blank line"]
    problems: list[str] = []
    names: list[str] = []
    for index, frame in enumerate(body[:-2].split("\n\n")):
        pointer = f"event[{index}]"
        lines = frame.split("\n")
        if len(lines) != 2 or not lines[0].startswith("event: ") or not lines[1].startswith("data: "):
            problems.append(f"{pointer}: not one 'event:' line followed by one 'data:' line ({frame!r})")
            continue
        name = lines[0].removeprefix("event: ")
        names.append(name)
        declared = sample["stream_events"].get(name)
        if declared is None:
            problems.append(f"{pointer}: undeclared event {name!r} ({lines[1]})")
            continue
        problems.extend(_event_data_mismatches(f"{pointer} {name}", declared, lines[1].removeprefix("data: ")))
    problems.extend(f"required event {required!r} never appeared" for required in sample.get("stream_required_events", ()) if required not in names)
    terminal = sample["stream_terminal_event"]
    if names.count(terminal) != 1 or names[-1] != terminal:
        problems.append(f"the stream must end with exactly one {terminal!r} event, got {names}")
    return problems


def _binary_response_mismatches(sample: dict[str, Any], response: Any) -> list[str]:
    problems: list[str] = []
    if not response.content:
        problems.append("binary: the body is empty")
    magic_hex = sample.get("binary_magic_hex")
    if magic_hex:
        magic = bytes.fromhex(magic_hex)
        if not response.content.startswith(magic):
            problems.append(f"binary: the body does not start with the declared magic {magic_hex}")
    return problems


def shaped_response_mismatches(sample: dict[str, Any], response: Any, app_schema: dict[str, Any], ts_text: str) -> list[str]:
    """Every way an ``httpx.Response`` disagrees with a shaped sample's contract.

    The live case and the database-free self-tests both go through here.
    """
    status_code = _shaped_status(sample)
    if response.status_code != status_code:
        return [f"expected status {status_code}, got {response.status_code}: {response.text}"]
    shape = sample["response_shape"]
    if shape == "empty":
        return [f"empty: the 204 response carried a body ({response.content!r})"] if response.content else []

    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if shape == "binary":
        expected_media_type = str(sample.get("media_type", ""))
    elif shape == "stream":
        expected_media_type = _EVENT_STREAM
    else:
        expected_media_type = _JSON
    if media_type != expected_media_type:
        return [f"{shape}: expected content type {expected_media_type}, got {media_type!r}"]
    if shape == "stream":
        return sse_mismatches(sample, response.text)
    if shape == "binary":
        return _binary_response_mismatches(sample, response)

    try:
        body = response.json()
    except json.JSONDecodeError:
        return [f"list: the body is not valid JSON ({response.text!r})"]
    if not isinstance(body, list):
        return [f"list: expected a JSON array, got {type(body).__name__}"]
    if not body:
        return ["list: the array is empty, so no item was checked; the case needs at least one row"]
    node = app_schema["paths"][sample["path"]][sample["method"]]["responses"][str(status_code)]["content"][_JSON]["schema"]
    expression = (_ts_response_content(ts_text, sample["operation_id"], status_code) or {}).get(_JSON)
    if expression is None:
        return ["list: no generated frontend type for the response"]
    return [*wire_mismatches(app_schema, node, body), *frontend_wire_mismatches(ts_text, expression, body)]


def _representative_response(sample: dict[str, Any]) -> Any:
    from httpx import Response

    status_code = _shaped_status(sample)
    if sample["response_shape"] == "list":
        return Response(status_code, json=sample["sample_response"])
    if sample["response_shape"] == "stream":
        return Response(status_code, content=sample["sample_response"].encode(), headers={"content-type": f"{_EVENT_STREAM}; charset=utf-8"})
    if sample["response_shape"] == "binary":
        magic = bytes.fromhex(sample.get("binary_magic_hex", ""))
        return Response(status_code, content=magic + b"contract-roundtrip", headers={"content-type": sample["media_type"]})
    return Response(status_code)


def test_shaped_samples_match_their_declared_contract() -> None:
    """Every shaped sample fits both contracts, checked without a database."""
    from farna.api.main import app

    app_schema = app.openapi()
    ts_text = _frontend_schema_text()
    problems: list[str] = []
    for sample in SHAPED_SAMPLED_ROUTES:
        found = shaped_contract_mismatches(sample, app_schema, ts_text)
        if not found:
            found = shaped_response_mismatches(sample, _representative_response(sample), app_schema, ts_text)
        problems.extend(f"{sample['method'].upper()} {sample['path']}: {problem}" for problem in found)
    assert not problems, "\n".join(problems)


# Self-tests on synthetic contracts that mirror the generator's indentation.
_SHAPE_TS = """export interface components {
    schemas: {
        Item: {
            id: string;
            count: number;
        };
        ProblemDetail: {
            detail: string;
        };
    };
}
export interface operations {
    list_items: {
        responses: {
            /** @description Successful Response */
            200: {
                content: {
                    "application/json": components["schemas"]["Item"][];
                };
            };
        };
    };
    delete_item: {
        responses: {
            /** @description Successful Response */
            204: {
                content?: never;
            };
            /** @description Validation Error */
            422: {
                content: {
                    "application/json": components["schemas"]["ProblemDetail"];
                };
            };
        };
    };
    stream_items: {
        requestBody: {
            content: {
                "application/json": components["schemas"]["Item"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                content: {
                    "text/event-stream": string;
                };
            };
        };
    };
    download_pack: {
        responses: {
            /** @description Successful Response */
            200: {
                content: {
                    "application/zip": string;
                };
            };
        };
    };
}
"""

_ITEM_REF = {"$ref": "#/components/schemas/Item"}
_BINARY_MEDIA_TYPE = "application/zip"
_BINARY_MAGIC_HEX = "504b0304"
_BINARY_SHAPE: dict[str, Any] = {
    "path": "/items/pack",
    "method": "get",
    "operation_id": "download_pack",
    "response_shape": "binary",
    "media_type": _BINARY_MEDIA_TYPE,
    "binary_magic_hex": _BINARY_MAGIC_HEX,
}


def _shape_app_schema() -> dict[str, Any]:
    return {
        "paths": {
            "/items": {"get": {"operationId": "list_items", "responses": {"200": {"content": {_JSON: {"schema": {"type": "array", "items": _ITEM_REF}}}}}}},
            "/items/{item_id}": {"delete": {"operationId": "delete_item", "responses": {"204": {"description": "Successful Response"}}}},
            "/items/stream": {"post": {"operationId": "stream_items", "responses": {"200": {"content": {_EVENT_STREAM: {"schema": {"type": "string"}}}}}}},
            "/items/pack": {"get": {"operationId": "download_pack", "responses": {"200": {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}}}},
        },
        "components": {"schemas": {"Item": {"type": "object", "required": ["id", "count"], "properties": {"id": {"type": "string"}, "count": {"type": "integer"}}}}},
    }


_LIST_SHAPE: dict[str, Any] = {"path": "/items", "method": "get", "operation_id": "list_items", "response_shape": "list", "sample_response": [{"id": "a", "count": 1}]}
_EMPTY_SHAPE: dict[str, Any] = {"path": "/items/{item_id}", "method": "delete", "operation_id": "delete_item", "response_shape": "empty"}
_TOKEN_FRAME = 'event: token\ndata: {"token": "a"}\n\n'
_DONE_FRAME = 'event: done\ndata: {"message_id": "m"}\n\n'
_STREAM_SHAPE: dict[str, Any] = {
    "path": "/items/stream",
    "method": "post",
    "operation_id": "stream_items",
    "response_shape": "stream",
    "request_json": {"id": "a", "count": 1},
    "stream_events": {"token": {"token": "string"}, "done": {"message_id": "string"}},
    "stream_required_events": ("token",),
    "stream_terminal_event": "done",
    "sample_response": _TOKEN_FRAME + _DONE_FRAME,
}


@pytest.mark.parametrize("sample", [_LIST_SHAPE, _EMPTY_SHAPE, _STREAM_SHAPE, _BINARY_SHAPE], ids=["list", "empty", "stream", "binary"])
def test_shape_rules_accept_a_right_response(sample: dict[str, Any]) -> None:
    schema = _shape_app_schema()
    assert not shaped_contract_mismatches(sample, schema, _SHAPE_TS)
    assert not shaped_response_mismatches(sample, _representative_response(sample), schema, _SHAPE_TS)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ([{"id": "a", "count": 1}, {"id": "b", "count": "2"}], "response[1].count: expected integer"),
        ([{"id": "a", "count": 1}, {"id": "b", "count": "2"}], "response[1].count: expected generated frontend type number"),
        ([{"id": "a"}], "response[0].count: required by generated frontend type"),
        ([{"id": "a", "count": 1, "extra": True}], "response[0].extra: present in the response"),
        ({"id": "a", "count": 1}, "expected a JSON array"),
        ([], "the array is empty"),
    ],
    ids=["item-type-openapi", "item-type-frontend", "missing-key", "undeclared-key", "not-a-list", "no-items"],
)
def test_list_rule_rejects_a_wrong_response(body: Any, expected: str) -> None:
    from httpx import Response

    problems = shaped_response_mismatches(_LIST_SHAPE, Response(200, json=body), _shape_app_schema(), _SHAPE_TS)
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("status_code", "body", "expected"),
    [(204, b"{}", "carried a body"), (204, b" ", "carried a body"), (200, b"", "expected status 204, got 200")],
    ids=["json-body", "whitespace-body", "wrong-status"],
)
def test_empty_rule_rejects_a_wrong_response(status_code: int, body: bytes, expected: str) -> None:
    from httpx import Response

    problems = shaped_response_mismatches(_EMPTY_SHAPE, Response(status_code, content=body), _shape_app_schema(), _SHAPE_TS)
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("application/json", _TOKEN_FRAME + _DONE_FRAME, "expected content type text/event-stream"),
        (_EVENT_STREAM, "", "carried no events"),
        (_EVENT_STREAM, _TOKEN_FRAME + _DONE_FRAME.rstrip("\n"), "not terminated by a blank line"),
        (_EVENT_STREAM, 'data: {"token": "a"}\n\n' + _DONE_FRAME, "not one 'event:' line"),
        (_EVENT_STREAM, "event: token\ndata: not-json\n\n" + _DONE_FRAME, "data is not valid JSON"),
        (_EVENT_STREAM, 'event: token\ndata: ["a"]\n\n' + _DONE_FRAME, "data is not a JSON object"),
        (_EVENT_STREAM, 'event: token\ndata: {"text": "a"}\n\n' + _DONE_FRAME, "differ from the declared keys"),
        (_EVENT_STREAM, 'event: token\ndata: {"token": 7}\n\n' + _DONE_FRAME, "token: expected string, got int"),
        (_EVENT_STREAM, _TOKEN_FRAME + 'event: error\ndata: {"detail": "x"}\n\n' + _DONE_FRAME, "undeclared event 'error'"),
        (_EVENT_STREAM, _DONE_FRAME, "required event 'token' never appeared"),
        (_EVENT_STREAM, _TOKEN_FRAME, "must end with exactly one 'done' event"),
        (_EVENT_STREAM, _DONE_FRAME + _TOKEN_FRAME, "must end with exactly one 'done' event"),
        (_EVENT_STREAM, _TOKEN_FRAME + _DONE_FRAME + _DONE_FRAME, "must end with exactly one 'done' event"),
    ],
    ids=["content-type", "no-events", "unterminated", "no-event-line", "bad-json", "not-object", "wrong-key", "wrong-type", "error-event", "missing-required", "no-terminal", "terminal-not-last", "terminal-twice"],
)
def test_stream_rule_rejects_a_wrong_response(content_type: str, body: str, expected: str) -> None:
    from httpx import Response

    response = Response(200, content=body.encode(), headers={"content-type": content_type})
    problems = shaped_response_mismatches(_STREAM_SHAPE, response, _shape_app_schema(), _SHAPE_TS)
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("application/json", b"{}", "expected content type application/zip"),
        (_BINARY_MEDIA_TYPE, b"", "binary: the body is empty"),
        (_BINARY_MEDIA_TYPE, b"not-a-zip", "does not start with the declared magic"),
    ],
    ids=["content-type", "empty-body", "wrong-magic"],
)
def test_binary_rule_rejects_a_wrong_response(content_type: str, body: bytes, expected: str) -> None:
    from httpx import Response

    response = Response(200, content=body, headers={"content-type": content_type})
    problems = shaped_response_mismatches(_BINARY_SHAPE, response, _shape_app_schema(), _SHAPE_TS)
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("sample", "old", "new", "expected"),
    [
        (_LIST_SHAPE, '["Item"][];', '["Item"];', "not an array of a named schema"),
        (_EMPTY_SHAPE, "content?: never;", 'content: {\n                    "application/json": unknown;\n                };', "frontend type declares content"),
        (_STREAM_SHAPE, '"text/event-stream": string;', '"application/json": unknown;', "frontend type must declare only"),
        (_BINARY_SHAPE, '"application/zip": string;', '"application/json": unknown;', "frontend type must declare only"),
        (_BINARY_SHAPE, '"application/zip": string;', '"application/zip": number;', "must be string"),
    ],
    ids=["list", "empty", "stream", "binary-wrong-media-type", "binary-wrong-type"],
)
def test_shape_rules_reject_a_wrong_generated_type(sample: dict[str, Any], old: str, new: str, expected: str) -> None:
    problems = shaped_contract_mismatches(sample, _shape_app_schema(), _SHAPE_TS.replace(old, new))
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("sample", "status_code", "content", "expected"),
    [
        (_LIST_SHAPE, "200", {_JSON: {"schema": _ITEM_REF}}, "not a JSON array"),
        (_EMPTY_SHAPE, "204", {_JSON: {"schema": _ITEM_REF}}, "204 response declares content"),
        (_STREAM_SHAPE, "200", {_JSON: {"schema": {}}}, "OpenAPI success response must declare only"),
        (_BINARY_SHAPE, "200", {_JSON: {"schema": _ITEM_REF}}, "OpenAPI success response must declare only"),
        (_BINARY_SHAPE, "200", {_BINARY_MEDIA_TYPE: {"schema": {"type": "string"}}}, "must be a binary string"),
    ],
    ids=["list", "empty", "stream", "binary-wrong-media-type", "binary-not-binary-schema"],
)
def test_shape_rules_reject_a_wrong_openapi_declaration(sample: dict[str, Any], status_code: str, content: dict[str, Any], expected: str) -> None:
    schema = _shape_app_schema()
    schema["paths"][sample["path"]][sample["method"]]["responses"][status_code]["content"] = content
    problems = shaped_contract_mismatches(sample, schema, _SHAPE_TS)
    assert any(expected in problem for problem in problems), problems


def test_shape_rules_read_the_real_generated_contract() -> None:
    """The parsers work on the real generator output, not only on synthetic text."""
    from farna.api.main import app

    app_schema = app.openapi()
    ts_text = _frontend_schema_text()
    listing = {"path": "/api/v1/me/assistant/skills", "method": "get", "operation_id": "list_user_skills_api_v1_me_assistant_skills_get", "response_shape": "list"}
    deletion = {"path": "/api/v1/me/assistant/skills/{skill_id}", "method": "delete", "operation_id": "delete_user_skill_api_v1_me_assistant_skills__skill_id__delete", "response_shape": "empty"}
    pack = {
        "path": "/api/v1/compliance/release-evidence/{release_id}/pack",
        "method": "get",
        "operation_id": "get_release_evidence_pack_endpoint_api_v1_compliance_release_evidence__release_id__pack_get",
        "response_shape": "binary",
        "media_type": _BINARY_MEDIA_TYPE,
        "binary_magic_hex": _BINARY_MAGIC_HEX,
    }

    assert not shaped_contract_mismatches(listing, app_schema, ts_text)
    assert not shaped_contract_mismatches(deletion, app_schema, ts_text)
    assert not shaped_contract_mismatches(pack, app_schema, ts_text)
    assert _ts_response_content(ts_text, listing["operation_id"], 200) == {_JSON: 'components["schemas"]["SkillResponse"][]'}
    assert _ts_response_content(ts_text, pack["operation_id"], 200) == {_BINARY_MEDIA_TYPE: "string"}


class _FakeStreamModel:
    """Stands in for the chat model, so a live stream case never calls a provider."""

    supports_tools = False

    async def stream(self, messages: Any, tools: Any = None) -> Any:
        from langchain_core.messages import AIMessageChunk

        for token in ("contract ", "round-trip"):
            yield AIMessageChunk(content=token)


@pytest.fixture
def fake_stream_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the one place the streaming route builds a provider client."""
    from farna.api.routes import assistant

    monkeypatch.setattr(assistant, "_build_backend", lambda *_args, **_kwargs: _FakeStreamModel())


async def _seed_release_evidence_pack(db_engine: Any, org_id: uuid.UUID) -> uuid.UUID:
    """Insert one signed release-evidence record carrying a stored zip pack."""
    record_id = uuid.uuid4()
    pack = bytes.fromhex(_BINARY_MAGIC_HEX) + b"contract-roundtrip-release-pack"
    async with db_engine.connect() as conn, conn.begin():
        await conn.execute(
            text(
                "INSERT INTO release_evidence_records (id, organisation_id, from_ref, to_ref, head_sha, outcome, "
                "detail, policy, signer_identity, commit_shas, tickets, run_count, pack_size, pack_zip) "
                "VALUES (:id, :oid, 'v0.1.0', 'v0.2.0', :head, 'signed', 'contract round-trip', 'refuse_author', "
                "'integration-test@example.com', '[]'::jsonb, '[]'::jsonb, 0, :size, :pack)",
            ),
            {"id": str(record_id), "oid": str(org_id), "head": "a" * 40, "size": len(pack), "pack": pack},
        )
    return record_id


@pytest.mark.parametrize("sample", SHAPED_SAMPLED_ROUTES, ids=[route["operation_id"] for route in SHAPED_SAMPLED_ROUTES])
async def test_live_shaped_response_matches_its_contract(
    sample: dict[str, Any],
    integration_client: AsyncClient,
    db_engine: AsyncEngine,
    write_org: tuple[uuid.UUID, uuid.UUID],
    fake_stream_model: None,
) -> None:
    """Call the real endpoint, in a fresh org, and check the live shaped response."""
    from farna.api.main import app

    org_id, account_id = write_org
    headers = {"Authorization": f"Bearer {_token(org_id, account_id, is_system_admin=bool(sample.get('system_admin')))}"}
    url = sample.get("request_path", sample["path"])
    if sample.get("seed") == "user_skill":
        # A 204 delete needs the row it deletes. Create it through the same real
        # API in the fresh org, so the seeding path is exercised too.
        seeded = await integration_client.post(
            "/api/v1/me/assistant/skills",
            json={"name": f"contract-roundtrip-{uuid.uuid4().hex[:8]}", "body": "contract round-trip"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/me/assistant/skills -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{skill_id}", seeded.json()["id"])
    elif sample.get("seed") == "admin_publisher":
        seeded = await integration_client.post(
            "/api/v1/admin/publishers",
            json={"name": f"contract-publisher-{uuid.uuid4().hex[:8]}", "public_key_hex": uuid.uuid4().hex + uuid.uuid4().hex},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/admin/publishers -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{publisher_id}", seeded.json()["id"])
    elif sample.get("seed") == "admin_team":
        seeded = await integration_client.post(
            "/api/v1/admin/teams",
            json={"name": f"contract-team-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/admin/teams -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{team_id}", seeded.json()["id"])
    elif sample.get("seed") == "admin_invitation":
        seeded = await integration_client.post(
            "/api/v1/admin/users/invite",
            json={"email": f"contract-invite-{uuid.uuid4().hex[:8]}@example.com", "display_name": "Contract Invite", "org_role": "runner"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/admin/users/invite -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{invitation_id}", seeded.json()["id"])
    elif sample.get("seed") == "check_dataset":
        seeded = await integration_client.post(
            "/api/v1/check-datasets",
            json={
                "name": f"contract-dataset-{uuid.uuid4().hex[:8]}",
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/check-datasets -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{dataset_id}", seeded.json()["id"])
    elif sample.get("seed") == "check_suite":
        seeded = await integration_client.post(
            "/api/v1/check-suites",
            json={
                "name": f"contract-suite-{uuid.uuid4().hex[:8]}",
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/check-suites -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{suite_id}", seeded.json()["id"])
    elif sample.get("seed") in {"check_definition", "check_policy_gate"}:
        seeded_pipeline = await integration_client.post(
            "/api/v1/pipelines",
            json={"workspace_id": str(await default_workspace_id(db_engine, org_id)), "name": f"contract-pipeline-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded_pipeline.status_code == 201, f"seed POST /api/v1/pipelines -> {seeded_pipeline.status_code}: {seeded_pipeline.text}"
        check_body = {
            "pipeline_id": seeded_pipeline.json()["id"],
            "name": f"contract-check-{uuid.uuid4().hex[:8]}",
            "check_type": "regex",
            "config_json": {"pattern": ".", "field": "content"},
        }
        if sample.get("seed") == "check_policy_gate":
            # A node-scoped check lands with a live PolicyGate, which is what
            # the delete sample removes.
            check_body["node_id"] = str(uuid.uuid4())
        seeded_check = await integration_client.post(
            "/api/v1/checks",
            json=check_body,
            headers=headers,
        )
        assert seeded_check.status_code == 201, f"seed POST /api/v1/checks -> {seeded_check.status_code}: {seeded_check.text}"
        check_id = seeded_check.json()["id"]
        url = url.replace("{check_id}", check_id)
    elif sample.get("seed") == "node_category":
        seeded = await integration_client.post(
            "/api/v1/node-categories",
            json={"name": f"contract-node-category-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/node-categories -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{category_id}", seeded.json()["id"])
    elif sample.get("seed") == "environment_profile":
        seeded = await integration_client.post(
            "/api/v1/environment-profiles",
            json={
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
                "name": f"contract-profile-{uuid.uuid4().hex[:8]}",
                "provider_type": "local_docker",
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/environment-profiles -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{profile_id}", seeded.json()["id"])
    elif sample.get("seed") == "workspace":
        seeded = await integration_client.post(
            "/api/v1/workspaces",
            json={"name": f"contract-workspace-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/workspaces -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{workspace_id}", seeded.json()["id"])
    elif sample.get("seed") == "org_member":
        seeded = await integration_client.post(
            f"/api/v1/admin/orgs/{org_id}/users",
            json={
                "email": f"contract-member-{uuid.uuid4().hex[:8]}@example.com",
                "display_name": "Contract Member",
                "password": f"Contract-{uuid.uuid4().hex}!Aa1",
                "org_role": "runner",
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/admin/orgs/{{org_id}}/users -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{org_id}", str(org_id)).replace("{account_id}", seeded.json()["id"])
    elif sample.get("seed") == "snippet":
        seeded = await integration_client.post(
            "/api/v1/snippets",
            json={
                "name": f"contract-snippet-{uuid.uuid4().hex[:8]}",
                "slug": f"contract-snippet-{uuid.uuid4().hex[:8]}",
                "kind": "role",
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/snippets -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{snippet_id}", seeded.json()["id"])
    elif sample.get("seed") == "snippet_folder":
        seeded = await integration_client.post(
            "/api/v1/snippet-folders",
            json={
                "name": f"contract-folder-{uuid.uuid4().hex[:8]}",
                "workspace_id": str(await default_workspace_id(db_engine, org_id)),
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/snippet-folders -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{folder_id}", seeded.json()["id"])
    elif sample.get("seed") == "tag":
        seeded = await integration_client.post(
            "/api/v1/tags",
            json={"name": f"contract-tag-{uuid.uuid4().hex[:8]}"},
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/tags -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{tag_id}", seeded.json()["id"])
    elif sample.get("seed") == "directory_connection":
        seeded = await integration_client.put(
            "/api/v1/admin/directory-check/connection",
            json={
                "provider": "entra",
                "tenant_id": str(uuid.uuid4()),
                "client_id": f"contract-{uuid.uuid4().hex[:8]}",
                "credential": "contract-client-secret",
            },
            headers=headers,
        )
        assert seeded.status_code == 200, f"seed PUT /api/v1/admin/directory-check/connection -> {seeded.status_code}: {seeded.text}"
    elif sample.get("seed") == "release_evidence_pack":
        record_id = await _seed_release_evidence_pack(db_engine, org_id)
        url = url.replace("{release_id}", str(record_id))
    elif sample.get("seed") == "judge_backend":
        # The registry routes are gated on the org-scoped ``typed_judge`` flag
        # (default off), so enable it on this test's fresh org only. The row is
        # seeded inactive (the create default), so no probe or network runs.
        async with db_engine.connect() as conn, conn.begin():
            await conn.execute(
                text("UPDATE organisations SET settings_json = CAST(:settings AS jsonb) WHERE id = :id"),
                {"id": str(org_id), "settings": json.dumps({"feature_overrides": {"typed_judge": True}})},
            )
        seeded = await integration_client.post(
            "/api/v1/judge-backends",
            json={
                "name": f"contract-judge-backend-{uuid.uuid4().hex[:8]}",
                "kind": "model_backend",
                "model_backend_id": str(_write_org_backend_id(org_id)),
            },
            headers=headers,
        )
        assert seeded.status_code == 201, f"seed POST /api/v1/judge-backends -> {seeded.status_code}: {seeded.text}"
        url = url.replace("{backend_id}", seeded.json()["id"])
    body = {"json": sample["request_json"]} if "request_json" in sample else {}
    response = await integration_client.request(sample["method"].upper(), url, headers=headers, **body)

    problems = shaped_response_mismatches(sample, response, app.openapi(), _frontend_schema_text())
    assert not problems, f"{sample['method'].upper()} {url} disagrees with its contract:\n  " + "\n  ".join(problems)
