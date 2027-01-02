import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

import anyio
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

from farna.api import dependencies
from farna.api.dependencies import (
    get_or_create_engine,
    get_or_create_session_factory,
    pg_connection_string,
    require_feature,
)
from farna.api.exception_handlers import (
    http_exception_handler,
    publish_validation_error_handler,
    sso_callback_error_handler,
    storage_exhausted_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from farna.api.mcp_server import build_mcp_asgi_app
from farna.api.middleware.auth_ordering import AuthenticationOrderMiddleware
from farna.api.middleware.catch_all import CatchAllMiddleware
from farna.api.middleware.correlation_id import CorrelationIdMiddleware
from farna.api.middleware.cors_logging import CorsLoggingMiddleware
from farna.api.middleware.csrf import CsrfMiddleware
from farna.api.middleware.deprecation_headers import DeprecationHeaderMiddleware
from farna.api.middleware.query_guard import RejectNullByteQueryMiddleware
from farna.api.middleware.query_param_strictness import StrictQueryParameterMiddleware
from farna.api.middleware.rate_limiter import (
    AuthRateLimitMiddleware,
    RateLimitMiddleware,
    ScimRateLimitMiddleware,
    ScimTokenOverrideMiddleware,
    shutdown_rate_limiters,
)
from farna.api.middleware.request_timeout import RequestTimeoutMiddleware
from farna.api.middleware.security_headers import SecurityHeadersMiddleware
from farna.api.middleware.sensitive_mask import router as sensitive_router
from farna.api.openapi import apply_error_response_schemas
from farna.api.routes.activity_reports import router as activity_reports_router
from farna.api.routes.admin import router as admin_router
from farna.api.routes.admin_assistant import router as admin_assistant_router
from farna.api.routes.admin_capacity import router as admin_capacity_router
from farna.api.routes.admin_dev_mode import router as admin_dev_mode_router
from farna.api.routes.admin_directory_check import router as admin_directory_check_router
from farna.api.routes.admin_email import router as admin_email_router
from farna.api.routes.admin_evidence_retention import router as admin_evidence_retention_router
from farna.api.routes.admin_feature_flags import router as admin_feature_flags_router
from farna.api.routes.admin_housekeeping import router as admin_housekeeping_router
from farna.api.routes.admin_license import router as admin_license_router
from farna.api.routes.admin_monitor_config import router as admin_monitor_config_router
from farna.api.routes.admin_notifications import router as admin_notifications_router
from farna.api.routes.admin_org_feature_flags import router as admin_org_feature_flags_router
from farna.api.routes.admin_org_mcp_authority import router as admin_org_mcp_authority_router
from farna.api.routes.admin_orgs import router as admin_orgs_router
from farna.api.routes.admin_rate_limits import router as admin_rate_limits_router
from farna.api.routes.admin_rotation import router as admin_rotation_router
from farna.api.routes.admin_run_retention import router as admin_run_retention_router
from farna.api.routes.admin_runtime_config import router as admin_runtime_config_router
from farna.api.routes.admin_scim_clients import router as admin_scim_clients_router
from farna.api.routes.admin_scim_sync import router as admin_scim_sync_router
from farna.api.routes.admin_sso import router as admin_sso_router
from farna.api.routes.admin_system_audit import router as admin_system_audit_router
from farna.api.routes.admin_system_config import router as admin_system_config_router
from farna.api.routes.admin_tiers import router as admin_tiers_router
from farna.api.routes.admin_triggers import router as admin_triggers_router
from farna.api.routes.admin_update_check import router as admin_update_check_router
from farna.api.routes.agent_activity import router as agent_activity_router
from farna.api.routes.agent_bundles import router as agent_bundles_router
from farna.api.routes.agent_catalogue import router as agent_catalogue_router
from farna.api.routes.agent_versions import router as agent_versions_router
from farna.api.routes.agents import router as agents_router
from farna.api.routes.air_gap import router as air_gap_router
from farna.api.routes.analytics import router as analytics_router
from farna.api.routes.api_keys import router as api_keys_router
from farna.api.routes.assistant import router as assistant_router
from farna.api.routes.audit import router as audit_router
from farna.api.routes.auth import router as auth_router
from farna.api.routes.checks import router as checks_router
from farna.api.routes.compliance import router as compliance_router
from farna.api.routes.composite_templates import router as composite_templates_router
from farna.api.routes.connectors import router as connectors_router
from farna.api.routes.contributions import router as contributions_router
from farna.api.routes.cost_components import router as cost_components_router
from farna.api.routes.costs import router as costs_router
from farna.api.routes.dashboard import router as dashboard_router
from farna.api.routes.deployment import router as deployment_router
from farna.api.routes.detection_only import router as detection_only_router
from farna.api.routes.determination import router as determination_router
from farna.api.routes.egress_broker import router as egress_broker_router
from farna.api.routes.environment_profiles import router as environment_profiles_router
from farna.api.routes.error_forwarder_config import router as error_forwarder_config_router
from farna.api.routes.error_notification_rules import router as error_notification_rules_router
from farna.api.routes.errors import router as errors_router
from farna.api.routes.events import router as events_router
from farna.api.routes.evidence import router as evidence_router
from farna.api.routes.external_agents import router as external_agents_router
from farna.api.routes.feedback import router as feedback_router
from farna.api.routes.guardrail_config import router as guardrail_config_router
from farna.api.routes.health import router as health_router
from farna.api.routes.hitl import router as hitl_router
from farna.api.routes.in_app_notifications import router as in_app_notifications_router
from farna.api.routes.judge_backends import router as judge_backends_router
from farna.api.routes.library import router as library_router
from farna.api.routes.lifecycle_maps import router as lifecycle_maps_router
from farna.api.routes.manifest import router as manifest_router
from farna.api.routes.mcp_oauth import router as mcp_oauth_router
from farna.api.routes.mcp_servers import router as mcp_servers_router
from farna.api.routes.mcp_setup import router as mcp_setup_router
from farna.api.routes.me import router as me_router
from farna.api.routes.metrics import router as metrics_router
from farna.api.routes.metrics_ingest import router as metrics_ingest_router
from farna.api.routes.model_backends import router as model_backends_router
from farna.api.routes.node_categories import router as node_categories_router
from farna.api.routes.notifications import router as notifications_router
from farna.api.routes.oauth_metadata import router as oauth_metadata_router
from farna.api.routes.observability import router as observability_router
from farna.api.routes.onboarding import router as onboarding_router
from farna.api.routes.onboarding_reference import router as onboarding_reference_router
from farna.api.routes.org_login import router as org_login_router
from farna.api.routes.org_settings import router as org_settings_router
from farna.api.routes.parameter_schemas import router as parameter_schemas_router
from farna.api.routes.pipeline_folders import router as pipeline_folders_router
from farna.api.routes.pipelines import router as pipelines_router
from farna.api.routes.plugins import router as plugins_router
from farna.api.routes.product_analytics import router as product_analytics_router
from farna.api.routes.product_analytics_identity import router as product_analytics_identity_router
from farna.api.routes.product_analytics_transparency import router as product_analytics_transparency_router
from farna.api.routes.registry import router as registry_router
from farna.api.routes.run_ws import router as run_ws_router
from farna.api.routes.runners import router as runners_router
from farna.api.routes.runs import router as runs_router
from farna.api.routes.schema_folders import router as schema_folders_router
from farna.api.routes.schemas import router as schemas_router
from farna.api.routes.scim import router as scim_router
from farna.api.routes.scim_oauth import router as scim_oauth_router
from farna.api.routes.service_accounts import router as service_accounts_router
from farna.api.routes.setup import router as setup_router
from farna.api.routes.slack import router as slack_router
from farna.api.routes.snippet_folders import router as snippet_folders_router
from farna.api.routes.snippets import router as snippets_router
from farna.api.routes.sso import router as sso_router
from farna.api.routes.stripe_webhook import router as stripe_webhook_router
from farna.api.routes.system_maps import published_router as system_maps_published_router
from farna.api.routes.system_maps import router as system_maps_router
from farna.api.routes.tags import router as tags_router
from farna.api.routes.teams import router as teams_router
from farna.api.routes.templates import router as templates_router
from farna.api.routes.tool_events import router as tool_events_router
from farna.api.routes.triggers import pipeline_triggers_router
from farna.api.routes.triggers import router as triggers_router
from farna.api.routes.variant_batches import router as variant_batches_router
from farna.api.routes.variants import router as variants_router
from farna.api.routes.viewmodel import router as viewmodel_router
from farna.api.routes.webhooks import router as webhooks_router
from farna.api.routes.workspace_rules import router as workspace_rules_router
from farna.api.routes.workspaces import router as workspaces_router
from farna.api.schemas.system_maps import PublishValidationErrorHTTP
from farna.api.scim.errors import install_scim_error_rendering
from farna.api.scim.refusal_audit import ScimRefusalAuditMiddleware
from farna.api.scim.rejected_writes import ScimRejectedWriteMiddleware
from farna.auth.sso import SsoCallbackError
from farna.core import boot_timing
from farna.core.events.event_bus import configure_event_bus
from farna.core.events.listeners import register_listeners
from farna.core.graceful_shutdown import ShutdownManager, ShutdownMiddleware
from farna.core.hitl_manager.expiry_job import ClaimExpiryJob
from farna.core.logging_config import configure_logging
from farna.core.model_call_capture import drain_model_call_captures
from farna.core.runtime_config.telemetry_bridge import is_telemetry_enabled
from farna.core.seed_data.catalog import FLAGS, TIERS
from farna.db.capacity import StorageExhaustedError
from farna.db.health_checks import db_is_at_migration_head, resolve_migration_script_location
from farna.db.seed import rehash_existing_user, seed_modulo_user, seed_modulo_users
from farna.db.session import engine as db_engine
from farna.launcher.env_contract import FRONTEND_DIST_ENV, SERVE_SPA_ENV, SYSTEM_DATABASE_URL_ENV, read_env
from farna.otel_bridge import setup_otel, shutdown_otel
from farna.settings import Settings, get_settings, resolve_instance_identity, validate_scim_boot_config

if TYPE_CHECKING:
    from farna.db.alignment import AlignmentReport

# Uptime tracking -- set at module import time, read by health endpoints.
logger = logging.getLogger(__name__)


class _TaskGroupSessionManager(Protocol):
    """MCPServer session-manager surface used by the application lifespan."""

    _task_group: anyio.abc.TaskGroup | None


_START_TIME = datetime.now(UTC)

# Graceful shutdown manager -- resources registered during lifespan startup.
_shutdown_manager = ShutdownManager()

# FAR-2850: the `farna-control start --detach` handshake must report ready only
# once the stack is USABLE -- migrations at head and the `farna_control_app`
# role created by ``_run_boot_guards_and_seeds`` (bootstrap_roles) -- never
# merely because uvicorn is about to be constructed. The in-process launcher
# (``farna.launcher.entry._serve_api``) registers a one-shot callback here
# before the server starts; the lifespan fires it at the very end of startup.
# Process-global is correct: there is one API app and one uvicorn server per
# launcher process, and the callback is cleared as it fires.
_startup_ready_callback: Callable[[], None] | None = None


def set_startup_ready_callback(callback: Callable[[], None] | None) -> None:
    """Register (or clear) the launcher's detached-readiness callback (FAR-2850)."""
    global _startup_ready_callback
    _startup_ready_callback = callback


def _signal_startup_ready() -> None:
    """Fire the one-shot startup-ready callback, if one is registered.

    Idempotent: the callback is cleared BEFORE it runs, so a second startup
    (or a test that enters the lifespan twice) cannot signal readiness twice.
    """
    global _startup_ready_callback
    callback, _startup_ready_callback = _startup_ready_callback, None
    if callback is not None:
        callback()


async def _verify_db_connectivity(settings: Settings) -> None:
    """Check database connectivity without preventing application startup."""
    engine = get_or_create_engine(settings)
    for attempt in range(1, 4):
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            logger.info("startup.db_connected")
            return
        except Exception as exc:
            logger.warning(
                "startup.db_connectivity_attempt_failed",
                extra={"attempt": attempt, "error": str(exc)},
                exc_info=True,
            )
            if attempt < 3:
                await asyncio.sleep(attempt * 2)
    logger.error("startup.db_unreachable")
    logger.warning("startup.continuing_without_db -- app will retry connections at runtime")


# Dedicated advisory-lock key (int4, int4) that serialises migration runs across
# machines/processes so _run_migrations never interleaves with the entrypoint's
# `alembic upgrade heads`.
_MIGRATION_LOCK_KEY = (72001, 1)
_MIGRATION_LOCK_POLL_ATTEMPTS = 240
_MIGRATION_LOCK_POLL_INTERVAL = 1.0
_MIGRATION_MAX_ATTEMPTS = 5
_MIGRATION_BACKOFF_SECONDS = 3


class _MigrationLockTimeoutError(Exception):
    """Raised when the migration advisory lock cannot be acquired in time."""


# Legacy role literal referenced only by the boot-time owner-rows guard. The
# semgrep rule `no-owner-as-org-role` bans the raw literal in role checks —
# using this constant keeps the guard explicit while keeping the literal out of
# comparison expressions.
_OWNER_ROLE_LEGACY = "owner"

# FAR-3349 / FAR-3132: the Helm chart sets this on every workload because its
# migration Job is the single migration owner (ADR 072 Decision 3). Matches the
# entrypoint's shell case (``1 | true | TRUE | yes``) so the two boot paths agree.
_SKIP_BOOT_MIGRATION_ENV = "FARNA_CONTROL_SKIP_BOOT_MIGRATION"
_SKIP_BOOT_MIGRATION_TRUTHY = frozenset({"1", "true", "TRUE", "yes"})


def _resolve_alembic_ini() -> Path:
    """Locate backend/alembic.ini robustly regardless of the process cwd."""
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "alembic.ini"
        if candidate.exists():
            return candidate
    return Path("alembic.ini")


@asynccontextmanager
async def _migration_advisory_lock(settings: Settings) -> AsyncIterator[bool]:
    """Hold a Postgres advisory lock for the duration of a migration run.

    Uses ``pg_try_advisory_lock`` in a polling loop (per AGENTS.md:
    ``pg_advisory_lock`` under ``asyncio.wait_for`` races server-side acquisition
    against the client timeout). The lock is connection-scoped and held open
    while the caller runs Alembic, so a concurrent migration from another
    machine/process cannot interleave.
    """
    engine = get_or_create_engine(settings)
    from farna.db.migrations.env import set_lock_held_by_caller

    async with engine.connect() as conn:
        acquired = False
        for _ in range(_MIGRATION_LOCK_POLL_ATTEMPTS):
            result = await conn.execute(
                text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                {"k1": _MIGRATION_LOCK_KEY[0], "k2": _MIGRATION_LOCK_KEY[1]},
            )
            if bool(result.scalar_one()):
                acquired = True
                break
            await asyncio.sleep(_MIGRATION_LOCK_POLL_INTERVAL)
        try:
            if acquired:
                # Tell env.py the lock is already held on a different (sync)
                # connection so the alembic run does not re-acquire the same
                # session-scoped key and self-deadlock.
                set_lock_held_by_caller(True)
            yield acquired
        finally:
            if acquired:
                set_lock_held_by_caller(False)
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:k1, :k2)"),
                    {"k1": _MIGRATION_LOCK_KEY[0], "k2": _MIGRATION_LOCK_KEY[1]},
                )


_ROLE_BOOTSTRAP_ENV_KEYS = (
    "DATABASE_ADMIN_URL",
    "FARNA_CONTROL_BREAK_GLASS_DATABASE_URL",
    SYSTEM_DATABASE_URL_ENV,
)


def _env_file_role_urls() -> dict[str, str]:
    from farna.db.migrations.env import load_env_file

    env_values: dict[str, str] = {}
    load_env_file(environ=env_values)
    return {key: env_values[key].strip() for key in _ROLE_BOOTSTRAP_ENV_KEYS if env_values.get(key, "").strip()}


def _database_admin_url(settings: Settings) -> str:
    admin_url = os.environ.get("DATABASE_ADMIN_URL", "").strip()
    if admin_url:
        return admin_url
    return _env_file_role_urls().get("DATABASE_ADMIN_URL", "") or settings.database_url


async def _run_bootstrap(settings: Settings) -> None:
    """Run bootstrap_role (roles + allow-list + break-glass grants) idempotently.

    The entrypoint already runs bootstrap before alembic; the lifespan path runs
    it BEFORE and AFTER alembic so the boundary survives every boot and is
    re-applied after the migration's grants land (ADR-047/018 amendment). The
    role URLs are read from the process environment or the env file (like
    env.py); a present-but-empty value counts as unset, and the admin URL falls
    back to the app URL when unset. Env-file values are exported for the
    duration of the bootstrap call and restored afterwards: the bootstrap reads
    them synchronously before its first await, and the lifespan boot phases run
    sequentially, so no concurrent reader observes the temporary values.

    The bootstrap emits explicit role attributes (LOGIN/NOLOGIN,
    BYPASSRLS/NOBYPASSRLS) so every boot drives the roles toward the asserted
    posture. A failed allow-list / role-posture assertion (bootstrap's
    ``_assert_role_posture``) therefore indicates genuine drift the bootstrap
    could not repair (or missing ``DATABASE_ADMIN_URL`` provisioning), and is
    logged as a WARNING (non-fatal) so a transient DB blip never blocks boot —
    it is re-attempted on the post-alembic run and on the next boot. The
    break-glass boundary remains enforced by the DDL migrations.
    """
    from farna.db.bootstrap_role import bootstrap_roles

    env_urls = _env_file_role_urls()
    admin_url = os.environ.get("DATABASE_ADMIN_URL", "").strip() or env_urls.get("DATABASE_ADMIN_URL", "") or settings.database_url
    previous_env = {key: os.environ.get(key) for key in env_urls}
    try:
        for key, value in env_urls.items():
            if not os.environ.get(key, "").strip():
                os.environ[key] = value
        with boot_timing.timing_phase("role_bootstrap"):
            try:
                await bootstrap_roles(admin_url, settings.database_url)
            except Exception as exc:
                if "Break-glass role posture assertion FAILED" in str(exc):
                    # Non-fatal until DATABASE_ADMIN_URL + non-superuser app role are
                    # provisioned on all envs (staging + prod both have superuser app
                    # roles from the legacy setup; the fatal assertion blocks every
                    # deploy). The DDL migrations still enforce the boundary.
                    logger.warning("startup.break_glass_role_posture_failed %s", exc)
                else:
                    logger.warning("startup.role_bootstrap_failed", exc_info=True)
    finally:
        for key, old_value in previous_env.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value


async def _run_break_glass_watchdog(settings: Settings) -> None:  # NOSONAR S7503 - async lifespan seam
    """Boot-time break-glass watchdog (deliverable B).

    The allow-list / role-posture assertions from ``bootstrap_role.py`` run
    inside ``_run_bootstrap`` (before AND after alembic); a posture failure is
    currently logged as a WARNING (non-fatal) until the non-superuser app role
    migration lands on all envs. This step runs the URL/secret-presence config
    checks, honouring ``FARNA_CONTROL_BREAK_GLASS_BOOT_FAILURE_MODE``, and publishes
    the advisory /healthz exposure.
    """
    from farna.api.routes.health import set_break_glass_watchdog
    from farna.settings import validate_break_glass_boot

    try:
        validate_break_glass_boot(settings)
    except RuntimeError as exc:
        set_break_glass_watchdog("failed", str(exc))
        logger.exception("infra_blocked=break_glass_config_failed")
        raise
    set_break_glass_watchdog("ok", "break-glass boot config assertions passed")
    logger.info("startup.break_glass_watchdog_ok")


async def _db_is_at_migration_head(settings: Settings) -> bool:
    """Thin wrapper over the promoted predicate (farna.db.health_checks).

    Kept as the boot-path/test seam (existing tests monkeypatch this name and
    the module-level ``get_or_create_engine`` seam); behaviour unchanged from
    the promoted ``db_is_at_migration_head`` (FAR-671).
    """
    return await db_is_at_migration_head(get_or_create_engine(settings))


def _boot_migration_owned_by_a_separate_step() -> bool:
    """True when a separate deployment step owns the schema (Helm migration Job).

    Mirrors the entrypoints' ``FARNA_CONTROL_SKIP_BOOT_MIGRATION`` guard. The
    Helm chart sets it on every workload, and the pod entrypoint already skips
    its migration; the in-process lifespan must honour the same skip or a Helm
    pod would migrate here after its entrypoint skipped (ADR 072 Decision 3,
    single migration owner).
    """
    return os.environ.get(_SKIP_BOOT_MIGRATION_ENV, "") in _SKIP_BOOT_MIGRATION_TRUTHY


async def _alignment_report(settings: Settings) -> "AlignmentReport | None":
    """Evaluate database/app release alignment in-process (ADR 072).

    Uses the shared ``farna.db.alignment`` module API directly (never a
    subprocess) with the same URL precedence as the boot paths:
    ``DATABASE_ADMIN_URL`` then the configured database URL.
    ``evaluate_alignment`` already fails open on unreadable state (``STATE_OK``
    with a warning message); any unexpected error here is also treated as
    "not ahead" so the migration runner reports the real fault (ADR 072
    Decision 6).
    """
    from farna.db.alignment import evaluate_alignment

    try:
        database_url = _database_admin_url(settings)
        return await asyncio.to_thread(evaluate_alignment, database_url)
    except Exception:
        logger.warning("startup.alignment_check_failed -- proceeding with the migration", exc_info=True)
        return None


async def _boot_migration_must_be_skipped(settings: Settings) -> bool:
    """True when this boot must not run migrations (external owner or DB ahead)."""
    if _boot_migration_owned_by_a_separate_step():
        logger.info(
            "startup.migrations_skipped_external_owner -- %s is set; a separate migration step owns this schema (ADR 072 Decision 3)",
            _SKIP_BOOT_MIGRATION_ENV,
        )
        return True

    from farna.db.alignment import STATE_AHEAD

    alignment_report = await _alignment_report(settings)
    if alignment_report is not None and alignment_report.state == STATE_AHEAD:
        logger.warning(
            "startup.migrations_skipped_database_ahead -- direction=%s releases_apart=%s: %s",
            alignment_report.skew.direction,
            alignment_report.skew.releases_apart,
            alignment_report.message,
        )
        return True
    return False


async def _run_migrations(settings: Settings) -> None:
    """Run Alembic migrations to head, with a bounded retry loop and FATAL exhaustion.

    This is the single authoritative migration runner (ADR 047). The entrypoint
    may have already applied migrations (``alembic upgrade heads`` is idempotent)
    but the advisory lock guarantees two migration runs never overlap. Transient
    DB errors are retried; on exhaustion this raises — it is called bare from
    the lifespan, so a persistent failure fails uvicorn boot and logs the
    ``infra_blocked=migration_failed`` key for the deploy-pipeline consumer.

    Skips the migration and serves (ADR 072 Decision 3): when a separate step
    owns the schema (``FARNA_CONTROL_SKIP_BOOT_MIGRATION``), or when the shared
    alignment report says the database is AHEAD of this image (a rollback or an
    N-1 image during a rolling upgrade).  Reaching ``alembic upgrade heads``
    against a database ahead of the image fails with "Can't locate revision
    identified by <N>" and crash-loops the pod; the alignment report logs the
    direction, release distance and recovery guidance before skipping.

    Fast-path: when the DB is already at the head revision the migration run is
    skipped entirely (no advisory lock, no alembic run) so boot is instant and
    machines never contend for the lock.

    The role bootstrap below runs on EVERY boot — warm boots included (it sits
    BEFORE the fast-path return, FAR-1519): it is the reconcile point for role
    credentials, so an upgrade-in-place that later adds
    ``FARNA_CONTROL_SYSTEM_DATABASE_URL`` repairs the ``farna_control_system`` password on
    the next restart instead of leaving readiness red until an operator runs
    ``python -m farna.db.bootstrap_role`` by hand. The fast-path still skips
    exactly what it exists to skip — the alembic run and the migration
    advisory lock: the bootstrap is idempotent (create-or-update + re-grant +
    re-assert), takes its OWN bounded, fail-open lock (FAR-1200), and does not
    touch the migration lock the fast-path avoids.
    """
    from alembic import command
    from alembic.config import Config

    from farna.db.migrations.env import _to_sync_url

    alembic_ini = _resolve_alembic_ini()
    last_error: Exception | None = None
    migrations_timer = boot_timing.PhaseTimer("migrations")

    # Bootstrap BEFORE migrations so the roles 0036 re-owns to / grants on
    # exist — and before the head fast-path so warm boots reconcile too.
    await _run_bootstrap(settings)

    # FAR-3349 / ADR 072 Decision 3: single migration owner. The Helm chart's
    # migration Job owns the schema and sets FARNA_CONTROL_SKIP_BOOT_MIGRATION
    # on every workload; the entrypoint already skipped, so the lifespan must
    # never migrate on the pod's behalf. A database AHEAD of this image (a
    # rollback, or an N-1 image during a rolling upgrade) must also skip the
    # migration it does not own and serve the existing schema. Migrate as
    # before when at head or behind; unreadable state fails open in
    # evaluate_alignment (STATE_OK), so the migration runner reports the real
    # fault (ADR 072 Decision 6).
    if await _boot_migration_must_be_skipped(settings):
        migrations_timer.finish()
        return

    if await _db_is_at_migration_head(settings):
        logger.info("startup.migrations_already_at_head -- skipping migration run")
        migrations_timer.finish()
        return

    for attempt in range(1, _MIGRATION_MAX_ATTEMPTS + 1):
        try:
            async with _migration_advisory_lock(settings) as acquired:
                if not acquired:
                    raise _MigrationLockTimeoutError("Timed out waiting for the migration advisory lock")
                config = Config(str(alembic_ini))
                config.set_main_option("script_location", str(resolve_migration_script_location(alembic_ini)))
                # Keep the app's structured logging intact — env.py skips
                # fileConfig when config_file_name is None.
                config.config_file_name = None
                config.set_main_option("sqlalchemy.url", _to_sync_url(settings.database_url))
                await asyncio.to_thread(command.upgrade, config, "heads")
            logger.info("startup.migrations_complete")
            break
        except asyncio.CancelledError:
            raise
        except (SQLAlchemyError, _MigrationLockTimeoutError) as exc:
            last_error = exc
            logger.warning(
                "startup.migrations_retry",
                extra={"attempt": attempt, "max_attempts": _MIGRATION_MAX_ATTEMPTS, "error": str(exc)},
                exc_info=True,
            )
            if attempt < _MIGRATION_MAX_ATTEMPTS:
                await asyncio.sleep(_MIGRATION_BACKOFF_SECONDS * attempt)
        except Exception as exc:
            logger.exception(
                "infra_blocked=migration_failed",
                extra={"attempt": attempt, "error": str(exc)},
            )
            last_error = exc
            break

    migrations_timer.finish()

    if last_error is None:
        # Re-apply the allow-list + grants AFTER alembic on the same boot.
        await _run_bootstrap(settings)
        return

    logger.error(
        "infra_blocked=migration_failed",
        extra={"attempts": _MIGRATION_MAX_ATTEMPTS, "error": str(last_error)},
        exc_info=last_error is not None,
    )
    fatal_error = RuntimeError("FATAL: database migrations failed after retries")
    raise fatal_error from last_error


async def _assert_single_alembic_head(settings: Settings) -> None:
    """Refuse to start when multiple Alembic heads exist (FAR-902).

    Multiple heads mean two migrations chain off the same parent — a branch
    conflict that must be resolved before the app can safely run.  The check
    runs AFTER ``alembic upgrade heads`` (which applies all heads), so any
    remaining multiple-head state is a genuine unresolved conflict.

    Non-fatal: logs a loud warning instead of crashing, because the already-
    applied migrations are valid — the conflict is a maintenance debt, not a
    runtime hazard.  The warning is visible in deploy logs and /healthz.
    """
    from alembic.config import Config

    from farna.db.migrations.env import _to_sync_url

    alembic_ini = _resolve_alembic_ini()
    try:
        config = Config(str(alembic_ini))
        config.set_main_option("script_location", str(resolve_migration_script_location(alembic_ini)))
        config.config_file_name = None
        config.set_main_option("sqlalchemy.url", _to_sync_url(settings.database_url))

        def _get_heads() -> list[str]:
            from alembic.script import ScriptDirectory

            script = ScriptDirectory.from_config(config)
            heads = script.get_heads()
            # get_heads() already returns list[str] — no string splitting needed.
            if isinstance(heads, str):
                return heads.split(",") if heads else []
            return list(heads) if heads else []

        heads = await asyncio.to_thread(_get_heads)
        if len(heads) > 1:
            logger.warning(
                "startup.multiple_alembic_heads",
                extra={"heads": heads, "count": len(heads)},
            )
        else:
            logger.info("startup.single_alembic_head", extra={"head": heads[0] if heads else "none"})
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("startup.alembic_head_check_failed — guard could not run; multiple-head detection is NOT enforced")


async def _assert_no_owner_rows(settings: Settings) -> None:
    """Hard-fail boot if any org_membership still claims the dropped 'owner' role.

    The migration (0030) converts owner -> admin transactionally; this is a
    second line of defence with an actionable message. Raises RuntimeError
    (FATAL) when owner rows exist. Callers must let SQLAlchemyError pass as a
    transient DB blip (log + continue) — the invariant is guaranteed by the
    migration transaction.
    """
    from sqlalchemy import select

    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.db.models.org_membership import OrgMembership
    from farna.db.rls import bootstrap_read

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)

    async with factory() as session, session.begin(), bootstrap_read(session):
        # A GLOBAL invariant check: it must see org_memberships rows of every
        # org, so it cannot be org-scoped. It rides the explicit pre-auth
        # bootstrap grant (ADR 070 §2, migration 0367) — without it the guard
        # would see zero rows and silently pass, which is exactly the fail-open
        # it exists to prevent.
        result = await session.execute(select(OrgMembership).where(OrgMembership.role == _OWNER_ROLE_LEGACY))
        owners = list(result.scalars().all())

    if not owners:
        logger.info("startup.owner_rows_zero")
        return

    account_ids = sorted({str(o.account_id) for o in owners})
    logger.error(
        "infra_blocked=owner_rows_present",
        extra={"count": len(owners), "account_ids": account_ids},
    )
    # Message text only — never executed as SQL. The prescription mirrors the
    # migration's owner->admin UPDATE for operators who hit this FATAL.
    raise RuntimeError(
        "FATAL: org_memberships still contain the dropped 'owner' role "  # noqa: S608 — error message text; not SQL
        f"({len(owners)} rows, account_ids={account_ids}). Prescribed fix: "
        "UPDATE org_memberships SET role='admin' WHERE role='owner'"  # nosec
    )


async def _ensure_default_org(settings: Settings) -> None:
    """Create a default TENANT organisation if none exists.

    Delegates to the shared :func:`farna.db.seed.ensure_default_organisation`,
    which ignores the sentinel orgs the baseline migration seeds — a plain
    "any organisation exists" check always found the orphan org and so never
    created a real one on a fresh install (FAR-2581).
    """
    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.core.seed_data.cost_components import seed_cost_components_for_org
    from farna.db.seed import ensure_default_organisation

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)

    async with factory() as session, session.begin():
        org, created = await ensure_default_organisation(session)
        if not created:
            logger.info("startup.org_exists")
            return

        # Seed default cost components for the new org in the SAME transaction
        # (idempotent; the per-boot _seed_cost_components also covers it, but a
        # fresh org gets its components here immediately). Fail-open: a seed
        # failure must never block default-org creation.
        try:
            await seed_cost_components_for_org(session, org.id)
        except Exception:
            logger.warning("startup.default_org_cost_components_seed_failed", exc_info=True)


async def _boot_seed(name: str, coro: Awaitable[Any]) -> None:
    """Await a startup seed and print a permanent boot summary to stdout.

    The structured JsonFormatter logger lines do not render in ``fly logs``, so
    a seed that silently failed at boot was invisible for weeks (FAR-113). This
    helper always prints an ok/FAILED line so every boot records each seed's
    outcome. Failures remain non-fatal (the seed never blocks startup).
    """
    try:
        result = await coro
        detail = f" ({result})" if result is not None else ""
        print(f"[boot] seed {name}: ok{detail}", flush=True)  # noqa: T201
    except Exception as exc:
        print(f"[boot] seed {name}: FAILED ({exc!r})", flush=True)  # noqa: T201
        logger.exception("startup.seed_failed", extra={"seed": name})


async def _hydrate_persisted_runtime_overrides(settings: Settings) -> None:
    """Load durable runtime-config overrides into this process's store at boot.

    FAR-3661: the SCIM bearer rotation is persisted (encrypted) in the
    deployment-wide ``system_config`` store, so a restart adopts the rotated
    token rather than the boot-time environment value. Best-effort at boot;
    the per-request SCIM refresh fails closed if the store cannot be read.
    """
    from farna.core.runtime_config.durable import hydrate_persisted_overrides
    from farna.core.runtime_config.store import get_runtime_config_store

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)
    store = get_runtime_config_store()
    async with factory() as session, session.begin():
        await hydrate_persisted_overrides(store, session, settings)


async def _warn_if_first_run_setup_unavailable(settings: Settings) -> None:
    """Log a loud, non-fatal message when a fresh install has no browser bootstrap.

    With ``FARNA_CONTROL_FIRST_RUN_SETUP`` off (the default) and zero human
    accounts, the setup route answers 403 and the login page has nobody to admit.
    Name BOTH remedies and never let this observability check block the boot
    (FAR-3080). When the flag is on the browser route is the bootstrap, so no
    warning is emitted.

    When an env seed is configured (``FARNA_CONTROL_USERS``) but no human
    account exists yet, the operator has already declared a bootstrap path: the
    boot seed runs just before this check, so this is usually a seed that has
    not landed (for example missing tables on a first boot), not a dead end.
    Log that case at WARNING instead of ERROR so an intentionally seed- or
    CLI-driven deployment is not alarmed on every boot. With no seed configured
    it stays a loud ERROR.

    The demotion is gated on ``settings.users`` ONLY. ``FARNA_CONTROL_ADMIN_PASSWORD``
    (``settings.admin_password``) has no seeder - ``seed_modulo_users`` reads
    only ``settings.users`` - so a deployment that set just that variable is
    still a dead end with nobody to admit, and must keep the ERROR.
    """
    if settings.first_run_setup:
        return
    from sqlalchemy import func, select

    from farna.db.models.account import KIND_HUMAN, Account

    try:
        engine = dependencies.get_or_create_engine(settings)
        factory = dependencies.get_or_create_session_factory(engine)
        async with factory() as session, session.begin():
            humans = int((await session.execute(select(func.count()).select_from(Account).where(Account.kind == KIND_HUMAN))).scalar_one())
    except Exception:
        logger.warning("startup.first_run_setup_check_failed", exc_info=True)
        return
    if humans > 0:
        return
    message = (
        "startup.first_run_setup_unavailable: no human account exists and FARNA_CONTROL_FIRST_RUN_SETUP is off, "
        "so browser first-run setup is disabled. Seed an admin with FARNA_CONTROL_USERS or run "
        "`farna-control users add <email> --admin` (on a native install, the bundled launcher at "
        "`<install-root>/current/launcher users add <email> --admin`)."
    )
    seed_configured = bool(settings.users)
    if seed_configured:
        logger.warning(message)
    else:
        logger.error(message)
    print(f"[boot] {message}", flush=True)  # noqa: T201


async def _seed_modulo_users(settings: Settings) -> None:
    """Boot wrapper over the promoted seeder (farna.db.seed.seed_modulo_users).

    Resolves the engine/factory through THIS layer's seams (the DB layer stays
    free of api imports); behaviour unchanged (FAR-671). Attribute lookups on
    the dependencies module keep the test seams patchable at call time. See
    the promoted function for the FARNA_CONTROL_USERS contract.
    """
    if not settings.users:
        return
    engine = dependencies.get_or_create_engine(settings)
    factory = dependencies.get_or_create_session_factory(engine)
    await seed_modulo_users(factory, settings.users)


# The single-user seeder and the rehash helper were promoted verbatim into
# farna.db.seed (FAR-671). Module-level aliases keep the historical private
# names importable from this module (existing tests call them here).
_seed_modulo_user = seed_modulo_user
_rehash_existing_user = rehash_existing_user


async def _seed_sso_providers(settings: Settings) -> None:
    """Seed SSO providers from FARNA_CONTROL_OIDC_PROVIDERS env var into DB table.

    This is a one-time migration from the deprecated env-var approach to the
    DB-backed admin UI approach. Skips if FARNA_CONTROL_OIDC_PROVIDERS is empty,
    or if any providers already exist in the DB.
    """
    if not settings.oidc_providers or settings.oidc_providers == "[]":
        return

    from sqlalchemy import select

    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.auth.secret_storage import encrypt_stored_secret
    from farna.db.models.sso_provider import SsoProvider

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)

    async with factory() as session, session.begin():
        existing = await session.execute(select(SsoProvider).limit(1))
        if existing.scalar_one_or_none() is not None:
            return

        from farna.db.models.organisation import Organisation

        org = (await session.execute(select(Organisation).order_by(Organisation.created_at).limit(1))).scalar_one_or_none()
        if org is None:
            logger.warning("startup.sso_provider_seed_no_organisation")
            return

        try:
            entries = json.loads(settings.oidc_providers)
        except (json.JSONDecodeError, TypeError):
            logger.warning("startup.sso_providers_invalid_json")
            return

        required_fields = ("provider_id", "client_id", "client_secret", "discovery_url")
        for entry in entries:
            if not isinstance(entry, dict) or any(key not in entry for key in required_fields):
                safe_entry = {k: v for k, v in entry.items() if k != "client_secret"} if isinstance(entry, dict) else entry
                logger.warning("startup.sso_provider_skipped", extra={"entry": str(safe_entry)})
                continue

            provider = SsoProvider(
                provider_type="oidc",
                name=entry.get("provider_id", entry.get("name", "Imported OIDC Provider")),
                provider_id=entry["provider_id"],
                client_id=entry["client_id"],
                client_secret=encrypt_stored_secret(entry["client_secret"], settings.fernet_key),
                discovery_url=entry["discovery_url"],
                scopes=json.dumps(["openid", "profile", "email"]),
                enabled=True,
                auto_provision=True,
                default_role=settings.sso_default_role,
                organisation_id=org.id,
            )
            session.add(provider)
            logger.info(
                "startup.sso_provider_seeded",
                extra={"provider_id": entry["provider_id"]},
            )


async def _seed_system_schemas(settings: Settings) -> None:
    """Seed system schemas for all existing organisations.

    The org enumeration and the system-account resolution are ORG-LESS phases
    (one read-only transaction, unbound): a failure there has no organisation
    to attribute and is retained as an unattributed ERROR record, never guessed
    to an organisation. Each org then seeds in its OWN transaction inside a
    per-org ``try/except`` (FAR-1546), so one org's failure is logged and
    skipped instead of aborting the remaining orgs — previously the whole loop
    shared a single transaction, so the first failure poisoned it for every org
    after it and bubbled to ``_boot_seed``'s org-less ``startup.seed_failed``.
    The per-org tick binds the org context (FAR-1539) so
    ``system_schemas.seed_org_failed`` is attributed to that org by
    ``ErrorTrackingLogHandler``.
    """
    import uuid as _uuid

    from sqlalchemy import select

    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory

    # FAR-1539: lazy import — ``cron_helpers`` is a heavyweight module and this
    # seeder runs at API boot; the same seam the FAR-1501 call sites outside
    # the cron family use (``cost_controller.probe``, ``auth.api_key``). The
    # import is function-local so it never runs at api.main import time.
    from farna.core.cron_helpers import _bound_org
    from farna.db.models.account import Account
    from farna.db.models.organisation import Organisation
    from farna.db.seed import seed_system_schemas

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)

    async with factory() as session, session.begin():
        orgs = (await session.execute(select(Organisation).order_by(Organisation.created_at))).scalars().all()
        org_ids = [org.id for org in orgs]

        admin = (await session.execute(select(Account).where(Account.email == "admin").order_by(Account.created_at).limit(1))).scalar_one_or_none()

        system_account_id: _uuid.UUID | None = None
        if admin is not None:
            system_account_id = admin.id
        else:
            first = (await session.execute(select(Account).order_by(Account.created_at).limit(1))).scalar_one_or_none()
            if first is not None:
                system_account_id = first.id

        if system_account_id is None:
            logger.warning("startup.no_account_for_system_schemas")
            return

        account_id: _uuid.UUID = system_account_id

    for org_id in org_ids:
        # FAR-1546: bind THIS org for the whole per-org tick so
        # ``system_schemas.seed_org_failed`` is attributed to that org by
        # ErrorTrackingLogHandler; unbound ERROR records are retained with
        # absent attribution. ``_bound_org`` resets in finally, so the org-less
        # phases above and the next org's tick never inherit the binding.
        async with _bound_org(org_id):
            try:
                async with factory() as session, session.begin():
                    await seed_system_schemas(session, org_id, account_id)
            except Exception:
                logger.exception(
                    "system_schemas.seed_org_failed",
                    extra={"org_id": str(org_id)},
                )


async def _seed_environment_profiles(settings: Settings) -> None:
    """Seed the shipped runner EnvironmentProfile(s) for the tenant org's registered providers.

    Provider-conditional: delegates to ``seed_bundled_runner_profile``,
    which seeds only the shipped template for each runner provider the hub
    actually registers (Bundled Runner (Docker) when a Docker endpoint passes
    the FAR-1038 TLS gate, Kubernetes Runner when Kubernetes is enabled with
    its SDK) and seeds nothing when no runner provider is registered.

    FAR-2803: this used to create a legacy ``modulo-dev`` ``local_docker`` row, and
    two defects meant it never landed on a fresh install:

    * it read ``Organisation`` with ``order_by(created_at).limit(1)``, which picks
      the sentinel "Orphan (unattributed errors)" org the baseline migration seeds
      first - the trap ``first_tenant_organisation`` exists to avoid (FAR-2581) -
      so the row would have belonged to no tenant; and
    * it never bound an RLS context, so the INSERT ran with no
      ``app.organisation_id`` and ``rls_team_isolation`` rejected it ("new row
      violates row-level security policy for table environment_profiles"), which
      is what every fresh boot logged.

    It now resolves the tenant org through ``first_tenant_organisation``, binds the
    RLS context BEFORE the existence read (that read inside
    ``seed_bundled_runner_profile`` is RLS-filtered too: without the context an
    already-seeded profile is invisible and the insert collides with
    ``uq_environment_profiles_org_name``), and seeds the same shipped template the
    org-creation hook seeds - never the retired ``local_docker`` row. Idempotent.
    """
    from sqlalchemy import select

    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.db.models.account import Account
    from farna.db.rls import set_rls_org
    from farna.db.seed import first_tenant_organisation, seed_bundled_runner_profile

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)

    async with factory() as session, session.begin():
        # Org ENUMERATION runs without an org context (we do not know the org yet),
        # exactly like the cost-component seed; ``first_tenant_organisation``
        # excludes the sentinel library/orphan orgs.
        org = await first_tenant_organisation(session)
        if org is None:
            logger.warning("startup.no_org_for_env_profile_seed")
            return

        await set_rls_org(session, org.id)

        admin_result = await session.execute(select(Account).where(Account.email == "admin").order_by(Account.created_at).limit(1))
        admin = admin_result.scalar_one_or_none()
        if admin is None:
            admin_result = await session.execute(select(Account).order_by(Account.created_at).limit(1))
            admin = admin_result.scalar_one_or_none()
            if admin is None:
                logger.warning("startup.no_admin_for_env_profile_seed")
                return

        await seed_bundled_runner_profile(session, org.id, admin.id)


async def _init_checkpointer(conn_string: str, fernet_key: str, fernet_key_old: str = "") -> None:
    """Ensure the langgraph.* checkpointer schema exists on startup.

    Fail-open at boot (a checkpointer problem must never stop the API from
    starting) but NOT invisible: the outcome is published to the readiness
    ``checkpointer`` sub-check via ``set_checkpointer_boot_state``, which
    enriches the readiness detail. Readiness always probes the checkpointer
    schema itself (other processes, such as the SAQ system worker, never run
    this lifespan), so a failed or missing schema reports ``degraded`` from
    that probe rather than only in the startup log.
    """
    import uuid

    from farna.api.routes.health import set_checkpointer_boot_state

    try:
        from farna.core.pipeline_engine.modulo_saver import ModuloPostgresSaver

        async with ModuloPostgresSaver.from_conn_string(
            conn_string,
            organisation_id=uuid.UUID(int=0),
            fernet_key=fernet_key,
            fernet_key_old=fernet_key_old or None,
        ) as saver:
            await saver.setup()
            logger.info("startup.checkpointer_initialised")
    except Exception as exc:
        logger.warning("startup.checkpointer_init_failed", exc_info=True)
        set_checkpointer_boot_state(
            "failed",
            f"checkpointer initialisation failed at startup ({type(exc).__name__}); see startup.checkpointer_init_failed",
        )
    else:
        set_checkpointer_boot_state("ok", "checkpointer schema initialised at boot")


async def _run_retention_loop(interval_seconds: int = 3600) -> None:
    """Background loop: batch-delete terminal runs older than 90 days."""
    settings = get_settings()
    factory = get_or_create_session_factory(get_or_create_engine(settings))
    while True:
        try:
            async with factory() as session, session.begin():
                from farna.db.crud.run import batch_delete_old_terminal_runs

                deleted = await batch_delete_old_terminal_runs(session)
                if deleted:
                    logger.info("retention.deleted_old_runs", extra={"count": deleted})
        except Exception:
            logger.exception("retention.job_failed")
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Configure structured JSON logging first so all startup logs are structured.
    configure_logging()

    # Calling get_settings() at startup triggers pydantic validation -- if
    # SECRET_KEY or FERNET_KEY are missing, too short, or a known placeholder,
    # the validator raises and the process exits before accepting requests.
    settings = get_settings()
    boot_timing.mark_config_ready()

    # FAR-3233: an enabled SCIM surface refuses a weak shared bearer at startup —
    # a loud failure before the app serves requests, not a silently guessable
    # credential. Validated in the lifespan (not at module level) so importing
    # the module can never raise; no-op while SCIM is disabled (the token is
    # then dormant).
    validate_scim_boot_config(settings)

    # FAR-3509: prime the cached platform-hostname lookup in a worker thread
    # before the app serves requests, so readiness and failure-reporting paths
    # read the cached value on the event loop instead of blocking on the
    # synchronous socket.gethostname() syscall there.
    await asyncio.to_thread(resolve_instance_identity)

    # FAR-1771: event-loop stall attribution on THIS process's loop (the
    # readiness probe that logs "event-loop stall detected" runs here).
    # Opt-in via FARNA_CONTROL_SLOW_CALLBACK_WARN_MS; unset/0 is a pure no-op.
    # Fail-open: observability must never block boot.
    try:
        from farna.core.health_alerts import install_event_loop_stall_attribution

        install_event_loop_stall_attribution(settings)
    except Exception:
        logger.exception("startup.event_loop_stall_attribution_install_failed")

    _configure_license_and_otel(settings)
    _discover_plugins(settings)
    _configure_capacity_platform_probe(settings)

    logger.info("startup.starting")
    await _run_boot_guards_and_seeds(settings)
    # FAR-2153: restore the operator-installed (system-scope) licence from the
    # instance store. Runs AFTER the schema is at head so the ``system_config``
    # row is readable on a brand-new database; fail-open on a DB blip (the
    # request-scoped refresh self-heals) and fail-closed on a trust-anchor miss.
    from farna.core.license_bootstrap import restore_persisted_license

    await restore_persisted_license(settings)
    _register_shutdown_manager(settings)

    tasks = await _start_background_tasks(settings)

    # FAR-2850: the launcher's `--detach` handshake must mean "the stack is
    # usable", not "uvicorn is about to be constructed". The boot work that
    # makes it usable -- migrations at head and the `farna_control_app` role
    # created by `_run_boot_guards_and_seeds` (bootstrap_roles) -- has completed
    # by this point, so only NOW may the one-shot readiness callback fire. It
    # sits at the END of the startup phase (not right after boot guards) so a
    # failure in licence restore or background-task wiring still fails the
    # detached handshake closed.
    _signal_startup_ready()
    boot_timing.emit_total(trigger="lifespan_ready")

    try:
        yield
    finally:
        await _teardown_tasks(tasks)


def _configure_license_and_otel(settings: Settings) -> None:
    """Configure the license public key, OTel, and basic runtime warnings."""
    if settings.public_url in ("", "http://localhost:8000"):
        logger.warning("startup.default_public_url")

    # FAR-2061 / FAR-2091 / FAR-2093: the licence trust anchor is process
    # state, so the declaration lives in ONE place shared with the SAQ worker
    # (``core.license_bootstrap``) - the API and the worker must never resolve
    # the same licence against different anchors.
    from farna.core.license_bootstrap import configure_license_trust_anchor

    configure_license_trust_anchor(settings)

    if settings.db.lower() == "sqlite":
        logger.warning("startup.sqlite_mode")

    if not settings.redis_url:
        raise RuntimeError("REDIS_URL is required. Farna Control uses Redis for event coordination, rate limiting, caching, and session state. Provision Upstash Redis and set REDIS_URL in fly.toml.")
    setup_otel(
        service_name=settings.otel_service_name,
        telemetry_enabled=is_telemetry_enabled(),
    )


def _configure_capacity_platform_probe(settings: Settings) -> None:
    """Install the provider/platform DB-capacity probe (FAR-1992).

    The probe lets a deployment whose DB volume is not mountable into the app
    (Fly: separate app/DB machines) auto-detect capacity instead of pinning
    ``DB_CAPACITY_BYTES``. Built by the infra/provider layer
    (``farna.core.capacity_providers``) and injected into the DB layer through
    its port, so ``farna.db`` never imports ``farna.core``.

    Fail-open end to end: a build/install failure (or an unconfigured provider)
    leaves the port UNSET, which keeps the FAR-1882 behaviour - filesystem probe,
    then ``none`` (inert) - and can never block startup.
    """
    try:
        from farna.core.capacity_providers import build_platform_capacity_probe
        from farna.db.capacity import set_platform_capacity_probe

        probe = build_platform_capacity_probe(settings)
        set_platform_capacity_probe(probe)
        if probe is not None:
            logger.info("startup.capacity_platform_probe_installed", extra={"provider": probe.name})
        else:
            logger.info("startup.no_capacity_platform_probe")
    except Exception:
        logger.warning("startup.capacity_platform_probe_failed", exc_info=True)


def _discover_plugins(settings: Settings) -> None:
    """Discover installed plugins if plugin discovery is enabled."""
    if settings.plugin_discovery:
        from farna.core.plugin_registry import get_plugin_registry

        registry = get_plugin_registry()
        discovered = registry.discover_plugins()
        if discovered:
            logger.info(
                "startup.plugins_discovered",
                extra={"count": len(discovered), "plugins": [p.PLUGIN_ID for p in discovered]},
            )
        else:
            logger.info("startup.no_plugins_discovered")
    else:
        logger.info("startup.plugin_discovery_disabled")


async def _run_boot_guards_and_seeds(settings: Settings) -> None:
    """Verify DB connectivity, run migrations, and execute all boot-time guards and seeds."""
    # Reconcile DB role credentials BEFORE the connectivity probe. On a native
    # first boot the app role does not exist yet, so probing as the app role
    # failed three times through the ~19s retry backoff and only then did
    # _run_migrations bootstrap the roles. bootstrap is idempotent and
    # fail-open, so running it first is safe and removes that wasted window.
    await _run_bootstrap(settings)

    # Verify the database is reachable before accepting requests.
    await _verify_db_connectivity(settings)

    # Run Alembic migrations to bring the schema up to date.
    await _run_migrations(settings)

    # FAR-902: refuse to start on multiple Alembic heads — a branch conflict
    # means two migrations chain off the same parent; running with both heads
    # applied masks the conflict and makes future upgrades ambiguous.
    await _assert_single_alembic_head(settings)

    # Break-glass watchdog (deliverable B): the allow-list/role-posture
    # assertion is a non-fatal WARNING inside _run_bootstrap (superuser legacy
    # app roles on staging/prod); the URL/secret-presence checks honour
    # warn|fail mode.
    await _run_break_glass_watchdog(settings)

    # Hard-fail guard: the 'owner' org role was dropped (ADR 047 A1a). The
    # migration converts owner -> admin transactionally, so owner rows must be
    # zero here. A transient SQLAlchemyError on the assertion query itself is
    # logged + ignored (a blip must not brick boot — the invariant is already
    # guaranteed by the migration transaction); any owner rows are FATAL.
    try:
        await _assert_no_owner_rows(settings)
    except SQLAlchemyError:
        logger.warning("startup.owner_rows_check_db_error", exc_info=True)

    seeds_timer = boot_timing.PhaseTimer("seeds")

    # Ensure at least one organisation exists before seeding users.
    # Non-fatal: if the organisations table doesn't exist (migration state
    # mismatch), the app starts without an org and retries on next restart.
    try:
        await _ensure_default_org(settings)
    except Exception:
        logger.warning("startup.default_org_failed", exc_info=True)

    # Seed FARNA_CONTROL_USERS env var entries into the user table (idempotent).
    # Non-fatal: if tables are missing, seeding is retried on next restart.
    await _boot_seed("users", _seed_modulo_users(settings))

    # FAR-3080: a fresh install with the browser setup flag off and no human
    # account has no bootstrap at all. Warn loudly (never crash); the operator
    # gets both remedies named. Runs after the user seed so a seeded account is
    # already present.
    await _warn_if_first_run_setup_unavailable(settings)

    # Seed SSO providers from deprecated env vars into the DB table (idempotent).
    await _boot_seed("sso_providers", _seed_sso_providers(settings))

    # Seed system schemas for all existing organisations (idempotent).
    await _boot_seed("system_schemas", _seed_system_schemas(settings))

    # Seed the shipped runner EnvironmentProfile(s) for the tenant org's
    # registered runner providers (FAR-2803: same provider-conditional seeding
    # the org-creation hook performs).
    await _boot_seed("environment_profiles", _seed_environment_profiles(settings))

    # Seed the tier catalog and feature flag definitions (idempotent).
    await _boot_seed("tier_catalog", _seed_tier_catalog())

    # Seed the default cost components for every org (idempotent; system-
    # context org enumeration, per-org set_rls_org on the inserts).
    await _boot_seed("cost_components", _seed_cost_components(settings))

    # Gated demo-org seed framework (FAR-450). Disabled unless
    # FARNA_CONTROL_SEED_DEMO_ORGS is set; DEMO_ORGS is empty by default so nothing
    # seeds until follow-up tickets populate it. Non-fatal like the rest.
    if settings.seed_demo_orgs:
        await _boot_seed("demo_orgs", _seed_demo_orgs(settings))

    # Demo auto-login experience (FAR-535). Fires only when FARNA_CONTROL_DEMO_ENABLED
    # is truthy AND FARNA_CONTROL_DEMO_USER/FARNA_CONTROL_DEMO_PASSWORD are set — otherwise the
    # seed is a no-op and the default release path behaviour is unchanged.
    await _boot_seed("demo_user", _seed_demo_login(settings))

    # ADR 077 §1 / FAR-3678: every organisation (existing, default-boot, demo)
    # gets an org-visible Default workspace; idempotent per org.
    await _boot_seed("default_workspaces", _seed_default_workspaces(settings))
    seeds_timer.finish()

    # Initialise the LangGraph checkpointer schema (langgraph.* tables).
    checkpointer_timer = boot_timing.PhaseTimer("checkpointer")
    try:
        await _init_checkpointer(
            pg_connection_string(settings.database_url),
            settings.fernet_key,
            fernet_key_old=settings.fernet_key_old,
        )
    except Exception:
        logger.warning("startup.checkpointer_init_failed_during_lifespan", exc_info=True)
    checkpointer_timer.finish()

    # Initialise the runtime-config store so it captures env-var state at boot.
    from farna.core.runtime_config.store import get_runtime_config_store

    get_runtime_config_store()
    try:
        await _hydrate_persisted_runtime_overrides(settings)
    except Exception:
        logger.warning("startup.persisted_runtime_config_hydration_failed", exc_info=True)

    # NOTE: the in-process cron scheduler (run_scheduler) is intentionally NOT
    # started here. Plan F1 "single scheduler at a time": the SAQ system worker's
    # fire_due_triggers cron is the scheduler, and the entrypoint never starts
    # Celery beat (removed in PR C). Running the in-process loop alongside SAQ would double-fire
    # cron triggers.


def _register_shutdown_manager(settings: Settings) -> None:
    """Register graceful-shutdown callbacks for resources created during startup.

    Two session factories exist:
      - farna.db.session    (module-level, used by entrypoint.sh + ClaimExpiryJob)
      - farna.api.dependencies  (DI-injected, used by all route handlers)
    Both point to the same DB URL but have separate connection pools.  They
    are intentionally decoupled -- the entrypoint runs before FastAPI is
    initialised and can't use DI.  Dispose both so no connections leak.
    """
    try:
        di_engine = get_or_create_engine(settings)

        async def shutdown_otel_async() -> None:  # NOSONAR S7503 - async shutdown callback contract
            shutdown_otel()

        _shutdown_manager.register("otel", shutdown_otel_async)
        _shutdown_manager.register("db_engine", db_engine.dispose)
        _shutdown_manager.register("di_engine", di_engine.dispose)
        _shutdown_manager.register("rate_limiter_redis", shutdown_rate_limiters)
        _shutdown_manager.register("model_call_captures", drain_model_call_captures)
    except Exception:
        logger.warning("startup.shutdown_manager_init_failed", exc_info=True)


async def _start_background_tasks(settings: Settings) -> dict[str, Any]:
    """Start all lifespan background tasks/jobs and return handles for teardown."""
    # Start the run retention background loop.
    retention_task = asyncio.create_task(_run_retention_loop())

    # Start the in-process worker-liveness watchdog (postmortem FAR-121).
    # Deliberately a plain asyncio task in the WEB process — NOT an SAQ cron —
    # so a total worker outage (both worker machines stopped, 2026-08-08/09)
    # still alerts a human while the web/app process stays up.
    watchdog_task: asyncio.Task[None] | None = None
    if settings.watchdog_enabled and settings.redis_url:
        from farna.core.watchdog.worker_liveness import run_worker_liveness_watchdog

        watchdog_task = asyncio.create_task(run_worker_liveness_watchdog(settings))
        logger.info("startup.worker_liveness_watchdog_started")

    # Register SQLAlchemy event listeners for resource-change events.
    register_listeners()

    # Configure the EventBus with Redis broker if Redis is available.
    if settings.redis_url:
        from farna.core.events.redis_broker import RedisEventBroker

        redis_broker = RedisEventBroker(settings.redis_url)
        await configure_event_bus(redis_broker=redis_broker)
        logger.info("startup.event_bus_redis_enabled")

    # Start the HITL claim expiry background job.
    claim_expiry_job = ClaimExpiryJob(db_engine)
    claim_expiry_job.start()

    # NOTE: no in-process trigger-event cleanup loop here (FAR-523). The SAQ
    # system crons ``webhook_dedup_cleanup`` / ``trigger_events_cleanup`` own
    # retention, running hourly on the farna_control_system session factory. The
    # removed web-process loop ran on the plain app factory with no RLS org
    # context, so on Postgres every batch silently matched zero rows — a
    # duplicated no-op.

    # Start MCP task group so MCPServer's _handle_stateless_request can use tg.start().
    from farna.api.mcp_server import mcp

    mcp_tg = await anyio.create_task_group().__aenter__()
    # MCPServer annotates this private integration slot as None despite assigning a TaskGroup at runtime.
    session_manager = cast("_TaskGroupSessionManager", mcp.session_manager)
    session_manager._task_group = mcp_tg

    return {
        "retention_task": retention_task,
        "watchdog_task": watchdog_task,
        "claim_expiry_job": claim_expiry_job,
        "mcp_tg": mcp_tg,
    }


async def _teardown_tasks(tasks: dict[str, Any]) -> None:
    """Cancel/stop all lifespan background tasks and shut down registered resources."""
    mcp_tg = tasks["mcp_tg"]
    retention_task = tasks["retention_task"]
    watchdog_task = tasks["watchdog_task"]
    claim_expiry_job = tasks["claim_expiry_job"]

    await mcp_tg.__aexit__(None, None, None)
    retention_task.cancel()
    if watchdog_task is not None:
        watchdog_task.cancel()
    await claim_expiry_job.stop()
    with suppress(asyncio.CancelledError):
        await retention_task
    if watchdog_task is not None:
        with suppress(asyncio.CancelledError):
            await watchdog_task
    await _shutdown_manager.shutdown()


async def _seed_default_workspaces(settings: Settings) -> None:
    """Ensure every organisation has its org-visible Default workspace (ADR 077 §1).

    Covers organisations created outside ``create_organisation`` (sentinel orgs,
    demo-org specs, restored rows) and legacy databases. Per-org transaction with
    the RLS context bound so the workspace policy accepts the insert; one org's
    failure is logged and the remaining orgs continue.
    """
    from sqlalchemy import select

    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.db.crud.workspace import ensure_default_workspace
    from farna.db.models.organisation import Organisation
    from farna.db.rls import set_rls_execution_context, set_rls_org

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)
    async with factory() as session, session.begin():
        org_ids = [row[0] for row in (await session.execute(select(Organisation.id).order_by(Organisation.created_at))).all()]
    for org_id in org_ids:
        try:
            async with factory() as session, session.begin():
                await set_rls_org(session, org_id)
                await set_rls_execution_context(session)
                await ensure_default_workspace(session, org_id=org_id)
        except Exception:
            logger.exception("startup.default_workspace_seed_org_failed", extra={"org_id": str(org_id)})


async def _seed_cost_components(settings: Settings) -> None:
    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.core.seed_data.cost_components import seed_cost_components

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)
    await seed_cost_components(factory)


async def _seed_demo_orgs(settings: Settings) -> None:
    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.core.seed_data.demo_data import seed_demo_orgs

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)
    await seed_demo_orgs(factory)


async def _seed_demo_login(settings: Settings) -> str | None:
    """Seed the demo org/user + sample data (FAR-535).

    Idempotent and self-gating: ``seed_demo_runtime`` returns None (and writes
    nothing) unless FARNA_CONTROL_DEMO_ENABLED + FARNA_CONTROL_DEMO_USER + FARNA_CONTROL_DEMO_PASSWORD
    are set. Delegates to the seed module's single transaction wrapper with the
    DI engine-backed session factory — one wrapper, one engine path per caller.

    Failure sanitization: ``_boot_seed`` prints ``repr(exc)`` for a failed
    seed and logs the traceback, and SQLAlchemy DBAPIError/StatementError
    reprs embed ``[parameters: (...)]`` — for the demo account INSERT those
    bind params include the bcrypt password_hash. So this wrapper re-raises
    as ``DemoSeedError`` carrying ONLY the sanitized text (no chaining);
    other seeds keep ``_boot_seed``'s original behaviour. Boot semantics are
    unchanged: ``_boot_seed`` still swallows the failure (non-fatal).
    """
    from farna.api.dependencies import get_or_create_engine, get_or_create_session_factory
    from farna.db.seed_demo import DemoSeedError, _safe_exc_text, seed_demo_runtime

    engine = get_or_create_engine(settings)
    factory = get_or_create_session_factory(engine)
    try:
        return await seed_demo_runtime(session_factory=factory)
    except Exception as exc:
        detail = _safe_exc_text(exc)
        logger.warning("startup.demo_user_seed_failed", extra={"error": detail})
        raise DemoSeedError(detail) from None


async def _seed_tier_catalog() -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from farna.db.session import engine as db_engine

    async with AsyncSession(db_engine, autobegin=False) as session, session.begin():
        for tier in TIERS:
            await session.execute(
                text("""
                        INSERT INTO tier_catalog (tier_id, label, rank, requires_license, description)
                        VALUES (:tier_id, :label, :rank, :requires_license, :description)
                        ON CONFLICT (tier_id) DO NOTHING
                    """),
                tier,
            )
        for flag in FLAGS:
            # ``depends_on`` is a JSON column. asyncpg cannot encode a raw Python
            # list, so JSON-encode it here (``None`` stays NULL). Without this a
            # future flag declaring ``depends_on=[...]`` would fail the boot seed.
            params = {
                **flag,
                "depends_on": (json.dumps(flag["depends_on"]) if flag["depends_on"] is not None else None),
            }
            # FAR-2665: RECONCILE the code declaration onto an existing row
            # instead of ``DO NOTHING``. ``tier_id`` is now a projection of the
            # entitlement registry and ``description``/``depends_on`` are code
            # statements, so the code registry must win on every boot — otherwise
            # a tier change (FAR-2604) or a retirement never reaches an existing
            # install and the admin catalogue keeps advertising the stale value.
            # ``is_active`` is deliberately NOT in the SET list: it is the
            # per-install operator kill switch and must survive a boot.
            await session.execute(
                text("""
                        INSERT INTO feature_flag_catalog (name, description, tier_id, depends_on, is_active)
                        VALUES (:name, :description, :tier_id, :depends_on, true)
                        ON CONFLICT (name) DO UPDATE SET
                            description = EXCLUDED.description,
                            tier_id = EXCLUDED.tier_id,
                            depends_on = EXCLUDED.depends_on
                    """),
                params,
            )

        # Reconcile: prune every catalog row whose name is not in the current
        # code registry. The INSERT above only reconciles rows whose ``name`` is
        # in the registry (``ON CONFLICT DO UPDATE``), so a retired name has no
        # incoming row to update and its row lingers. Without this prune it
        # stays user-visible in the DB-backed admin Feature Flags listing (the
        # FAR-1875 defect). No table holds a
        # foreign key to ``feature_flag_catalog`` (verified against the fully
        # migrated schema: its only constraints are its own PK on ``name`` and
        # its FK to ``tier_catalog``), so this DELETE cannot raise an FK
        # violation and crash application boot. Idempotent: the predicate is a
        # pure function of the code registry.
        prune = await session.execute(
            text("DELETE FROM feature_flag_catalog WHERE name NOT IN :names").bindparams(bindparam("names", expanding=True)),
            {"names": [flag["name"] for flag in FLAGS]},
        )
        # Observability: report the swept count so a 0-row prune is
        # distinguishable in the boot log from a wrong database. ``rowcount``
        # is present on the DML cursor result but not on the ``Result`` typing.
        pruned_rows = prune.rowcount if hasattr(prune, "rowcount") else 0
        logger.info(
            "startup.tier_catalog_pruned_stale_flags",
            extra={"pruned_rows": pruned_rows},
        )


app = FastAPI(
    title="Farna Control",
    description="Agent governance for your agentic SDLC",
    version="0.1.0",
    lifespan=_lifespan,
)

_settings = get_settings()
_cors_origins = [o.strip() for o in _settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CorsLoggingMiddleware,  # type: ignore[arg-type]
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Accept",
        "Origin",
        "X-Request-ID",
        "X-CSRF-Token",
        "Idempotency-Key",
    ],
    max_age=_settings.cors_max_age,
)
# FAR-2800: a NUL byte in the query string is a request-shape error (422), not a
# database outage. Starlette's middleware list is built by WRAPPING in reverse
# registration order, so a middleware registered EARLIER ends up further inside:
# registering this one before CorrelationIdMiddleware keeps the correlation id
# outside it, so the problem response carries the same request_id (and
# X-Request-ID header) as every other error, and the guard still runs before any
# route - including its auth dependency and any database access.
app.add_middleware(RejectNullByteQueryMiddleware)
# FAR-2957: reject query parameters the OpenAPI document does not declare, with a
# typed 422 naming them. Registered here, i.e. OUTSIDE the NUL-byte guard (an
# unknown parameter is named before the coarser shape refusal) and INSIDE
# AuthenticationOrderMiddleware below (so an unauthenticated caller is answered
# 401 first - FAR-2952's contract).
app.add_middleware(StrictQueryParameterMiddleware)
# Deprecation answers a past-sunset 410 Gone before routing, so it belongs
# INSIDE AuthenticationOrderMiddleware (registered below): an unauthenticated
# caller must receive 401, never 410, on a guarded API route. It sits OUTSIDE
# the query guards so their authenticated 422 answers still carry the
# deprecation headers.
app.add_middleware(DeprecationHeaderMiddleware)  # type: ignore[arg-type]
# FAR-2952: authentication must answer before request validation on the API
# surface. This middleware is registered BEFORE CorrelationIdMiddleware so it
# ends up OUTSIDE the NUL-byte query guard (rejecting `?cursor=%00` with 401
# instead of 422 for an unauthenticated caller) and INSIDE the correlation id
# (so its 401 carries the same request_id / X-Request-ID as every other error).
# Starlette wraps in reverse registration order, so the order here reads
# innermost-first: NUL guard, strict query parameters, deprecation,
# authentication, then correlation id.
app.add_middleware(AuthenticationOrderMiddleware)
app.add_middleware(CsrfMiddleware)
app.add_middleware(RateLimitMiddleware)  # type: ignore[arg-type]
app.add_middleware(AuthRateLimitMiddleware)  # type: ignore[arg-type]
# FAR-3234: neither limiter above covers /scim, so the shared bearer was an
# unthrottled online guessing oracle. Registered innermost-to-outermost like
# its siblings; it is a no-op unless the SCIM surface is enabled.
app.add_middleware(ScimRateLimitMiddleware)  # type: ignore[arg-type]
# FAR-3656: outside the SCIM limiter, so a throttled provider write is recorded
# like any other rejected one.
app.add_middleware(ScimRejectedWriteMiddleware)
# FAR-3661: refresh the durable SCIM token override (TTL-cached, single-flight;
# at most one store read per refresh window per process) for a bearer-bearing
# SCIM API request. Registered OUTSIDE the rejected-write recorder and the SCIM
# limiter so both see a rotated token, and INSIDE the refusal-audit middleware
# (registered next) so a persisted rotation is adopted before the response is
# audited. A failed refresh is deferred to the limiter, which enforces the
# lockout and request ceiling first and only then fails closed with 503.
app.add_middleware(ScimTokenOverrideMiddleware)  # type: ignore[arg-type]
# FAR-3661: audit refused/unknown SCIM requests. Registered OUTSIDE the SCIM
# rate limiter and rejected-write recorder so an authenticated 429 from the
# limiter still reaches this middleware and is audited. It sits INSIDE
# CorrelationIdMiddleware (registered next) so both the refusal event and the
# rate-limit 429 carry the request correlation id.
app.add_middleware(ScimRefusalAuditMiddleware)
app.add_middleware(CorrelationIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)  # type: ignore[arg-type]
app.add_middleware(CatchAllMiddleware)
app.add_middleware(ShutdownMiddleware, manager=_shutdown_manager)
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 120
_HEALTHZ_TIMEOUT_SECONDS = 5
_HEALTHZ_READY_TIMEOUT_SECONDS = 15

app.add_middleware(
    RequestTimeoutMiddleware,
    timeout_seconds=_DEFAULT_REQUEST_TIMEOUT_SECONDS,
    # Order matters: RequestTimeoutMiddleware._timeout_for returns the FIRST
    # matching prefix, so the MOST SPECIFIC prefix must come first. With
    # "/healthz" ahead of "/healthz/ready", the broader 5s deadline shadowed
    # the readiness endpoint's intended 15s and /healthz/ready intermittently
    # 504'd under load (the readiness probe runs 15 sub-checks), which the
    # /healthz/ready tests surfaced as a KeyError on the 504 ProblemDetail.
    overrides={
        "/healthz/ready": _HEALTHZ_READY_TIMEOUT_SECONDS,
        "/healthz": _HEALTHZ_TIMEOUT_SECONDS,
    },
)

app.include_router(health_router)
app.include_router(admin_router)
app.include_router(admin_scim_sync_router)
app.include_router(admin_directory_check_router)
app.include_router(admin_dev_mode_router)
app.include_router(admin_email_router)
app.include_router(admin_feature_flags_router)
app.include_router(admin_license_router)
app.include_router(admin_rate_limits_router)
app.include_router(admin_runtime_config_router)
app.include_router(admin_sso_router)
app.include_router(admin_scim_clients_router)
app.include_router(admin_system_audit_router)
app.include_router(admin_system_config_router)
app.include_router(admin_tiers_router)
app.include_router(admin_triggers_router)
app.include_router(admin_housekeeping_router)
app.include_router(admin_capacity_router)
app.include_router(admin_org_mcp_authority_router)
app.include_router(admin_org_feature_flags_router)
app.include_router(air_gap_router)
app.include_router(auth_router)
app.include_router(sso_router)
app.include_router(org_login_router)
app.include_router(analytics_router)
app.include_router(activity_reports_router)
app.include_router(dashboard_router)
app.include_router(deployment_router)
app.include_router(egress_broker_router)
app.include_router(costs_router)
app.include_router(cost_components_router)
app.include_router(service_accounts_router)
app.include_router(setup_router)
app.include_router(teams_router)
app.include_router(pipelines_router)
app.include_router(pipeline_folders_router)
app.include_router(agent_catalogue_router)
app.include_router(agents_router)
app.include_router(agent_versions_router)
app.include_router(snippet_folders_router)
app.include_router(snippets_router)
app.include_router(tags_router)
app.include_router(agent_bundles_router)
app.include_router(parameter_schemas_router)
app.include_router(hitl_router)
app.include_router(schemas_router)
app.include_router(schema_folders_router)
app.include_router(model_backends_router)
app.include_router(judge_backends_router)
app.include_router(node_categories_router)
app.include_router(composite_templates_router)
app.include_router(connectors_router)
app.include_router(contributions_router)
app.include_router(runs_router)
app.include_router(tool_events_router)
app.include_router(agent_activity_router)
app.include_router(detection_only_router)
app.include_router(workspace_rules_router)
app.include_router(workspaces_router)
app.include_router(runners_router)
app.include_router(run_ws_router)
app.include_router(triggers_router)
app.include_router(pipeline_triggers_router)
app.include_router(webhooks_router)
app.include_router(slack_router)
app.include_router(stripe_webhook_router)
app.include_router(viewmodel_router)
app.include_router(api_keys_router)
app.include_router(audit_router)
app.include_router(library_router)
app.include_router(compliance_router)
app.include_router(lifecycle_maps_router)
app.include_router(system_maps_published_router)
app.include_router(system_maps_router)
# OAuth discovery metadata (RFC 8414 authorization-server, RFC 9728
# protected-resource) -- unauthenticated and org-less, so it deliberately
# carries no mcp_server plan-feature gate: a harness must be able to read it
# before it holds any credential. The kill switch stays enforced at /mcp
# (McpAuthMiddleware -> _call_next_if_feature_enabled) and inside the OAuth
# protocol endpoints. Registered with the other routers, i.e. BEFORE the /mcp
# sub-app and the SPA fallback mount below, so the SPA static fallback can
# never shadow /.well-known/* with index.html.
app.include_router(oauth_metadata_router)
app.include_router(mcp_oauth_router)
app.include_router(mcp_setup_router)
app.include_router(me_router)
app.include_router(org_settings_router)
app.include_router(product_analytics_router)
app.include_router(registry_router)
app.include_router(determination_router)
app.include_router(checks_router)
app.include_router(external_agents_router)
app.include_router(mcp_servers_router)
app.include_router(admin_notifications_router)
app.include_router(admin_orgs_router)
# FAR-2993: the Assistant is out of scope for Alpha. A hidden UI is not a
# disabled feature — gate the whole surface behind the plan-only (default-OFF)
# assistant flag. The gate is deliberately plan-only: it never reads
# ``organisations.settings_json.feature_overrides``, and ``GET /api/v1/plan``
# likewise refuses to apply an org override to ``assistant`` (it is in
# ``NON_ORG_OVERRIDABLE_FLAGS``), so there is no per-organisation enable path
# and the payload the SPA reads agrees with this gate. ``assistant`` sits in
# ``DEFAULT_OFF_FLAGS``, so the default plan answers 402 for every org;
# re-enabling it requires a plan/build change and is a deliberate decision.
app.include_router(admin_assistant_router, dependencies=[require_feature("assistant")])
app.include_router(admin_monitor_config_router)
app.include_router(admin_rotation_router)
app.include_router(admin_evidence_retention_router)
app.include_router(admin_run_retention_router)
app.include_router(admin_update_check_router)
app.include_router(in_app_notifications_router)
app.include_router(notifications_router)
app.include_router(sensitive_router)
app.include_router(observability_router)
app.include_router(variants_router)
app.include_router(variant_batches_router)
app.include_router(feedback_router)
app.include_router(guardrail_config_router)
app.include_router(plugins_router)
# FAR-2956: SCIM 2.0 is built and tested but not ready to advertise. Every
# shipped front door routes ``/scim/`` to the backend, but the router stays
# unmounted until an explicit opt-in (``FARNA_CONTROL_SCIM_ENABLED``, default
# off) turns it on, and the feature is planned for Beta. While off the routes do
# not exist and the paths stay out of ``/openapi.json``.
if _settings.scim_enabled:
    # Installed on the ordinary ``APIRoute`` objects rather than a route
    # subclass: the route-introspection guard keys on the exact route class
    # name, so a subclass would hide every SCIM route from it. The wrapper
    # runs above the route's handler, so function-scoped ``audited()``
    # teardown sees a refused mutation's exception before it is rendered as
    # the SCIM error document.
    install_scim_error_rendering(scim_router.routes)
    app.include_router(scim_router)
    # FAR-3657: the OAuth client-credentials token endpoint. Its own router
    # because it answers in the RFC 6749 error shape, not the SCIM one.
    app.include_router(scim_oauth_router)
app.include_router(templates_router)
app.include_router(onboarding_router)
app.include_router(onboarding_reference_router)
app.include_router(environment_profiles_router)
app.include_router(error_forwarder_config_router)
app.include_router(error_notification_rules_router)
app.include_router(errors_router)
app.include_router(events_router)
app.include_router(evidence_router)
app.include_router(assistant_router, dependencies=[require_feature("assistant")])
app.include_router(manifest_router)
app.include_router(metrics_router)
app.include_router(product_analytics_identity_router)
app.include_router(metrics_ingest_router)
app.include_router(product_analytics_transparency_router)

# Strip router lifespan contexts -- none of the 68+ routers register
# on_startup/on_shutdown handlers, so every _DefaultLifespan is a no-op.
# Keeping the deeply nested _merge_lifespan_context chain causes infinite
# recursion in Docker builds (FastAPI 0.139.0, Python 3.12, Linux).
app.router.lifespan_context = _lifespan

# Remote MCP server -- mounted as a Starlette sub-app at /mcp.
# Auth is enforced by McpAuthMiddleware inside the sub-app.
app.mount("/mcp", build_mcp_asgi_app())

app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(StorageExhaustedError, storage_exhausted_exception_handler)  # type: ignore[arg-type]
# FAR-1791: a raised SsoCallbackError renders the 303 login redirect (the
# callback routes raise instead of returning it, so the saml_acs_attempted
# audit dependency records an honest outcome="error" for a failed sign-in).
app.add_exception_handler(SsoCallbackError, sso_callback_error_handler)  # type: ignore[arg-type]
# FAR-2236: a raised PublishValidationErrorHTTP renders the 200 PublishResponse
# with validation errors (the publish endpoint raises instead of returning
# inline, so the system_map_revision_published audit dependency records
# outcome="error" for a refused publish).
app.add_exception_handler(PublishValidationErrorHTTP, publish_validation_error_handler)  # type: ignore[arg-type]
app.add_exception_handler(Exception, unhandled_exception_handler)


_raw_openapi = app.openapi


def _openapi_schema() -> dict[str, Any]:
    """Generated OpenAPI document, with error response bodies corrected.

    FastAPI declares a ``422`` body shaped like its own ``HTTPValidationError``;
    the handlers registered above actually render RFC 9457 Problem Details.
    Wrapping the generator keeps that correction inside ``app.openapi()`` so
    ``/openapi.json``, ``/docs`` and the schema-freshness generator all see the
    same truthful document. See ``farna.api.openapi``.
    """
    return apply_error_response_schemas(_raw_openapi())


app.openapi = _openapi_schema  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Single-port serving (FAR-671 slice 3, ADR 031) — flag-gated, DEFAULT OFF
# ---------------------------------------------------------------------------
# Parity checklist vs the nginx proxy (deploy/fly/nginx.conf, deploy/nginx/
# all-in-one.conf) — what the native serve_spa path enforces natively:
#
# | nginx behaviour                        | native enforcement                            |
# |----------------------------------------|-----------------------------------------------|
# | location / HTML no-cache,must-revalidate| _SpaCacheHeadersMiddleware text/html no-cache |
# | ~* hashed js/css expires 1y immutable   | /assets/* public,max-age=31536000,immutable   |
# | /ws Upgrade passthrough                 | Starlette WebSocket routes (native)           |
# | /api read timeout 125s                  | RequestTimeoutMiddleware default 120s         |
# | /healthz read 10s                       | RequestTimeoutMiddleware overrides (5/15)     |
# | /mcp read/send 120s                     | RequestTimeoutMiddleware default 120s         |
# | client_max_body_size (unset; nginx 1m)  | _UploadLimitMiddleware 50 MiB matching the    |
# |                                         | library route's _MAX_UPLOAD_SIZE (50 MB)      |
# | ws idle drop (nginx proxy_read 60s def) | uvicorn ws ping defaults (20s/20s) via the    |
# |                                         | launcher serve seam — never exceeds 60s idle  |
#
# NOTE(P3): uvicorn keep-alive/ws ping are serve-seam settings
# (launcher.entry._serve_api); the middleware constants here stay in parity
# with the nginx values above.

# The names live in ONE registry shared with the launchers and the gates
# (FAR-2563). Before that fix the macOS bundle launcher exported the product's
# pre-rebrand names and the Windows launcher exported neither, while this module
# read the ``FARNA_CONTROL_`` spelling: on macOS the built SPA was never mounted
# (``/`` answered 404), and on Windows single-port SPA serving did not exist at
# all. Readers go through ``read_env``, which resolves ONLY the canonical name
# (``env_contract.candidate_names`` has no legacy fallback) — including the
# canonical ``FARNA_CONTROL_LAN_ORIGINS`` knob — so a producer that exports a
# pre-rebrand spelling simply does not reach these readers.
_SERVE_SPA_ENV = SERVE_SPA_ENV
_FRONTEND_DIST_ENV = FRONTEND_DIST_ENV
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ASSETS_PREFIX = "/assets/"
_CACHE_CONTROL_HEADER = "Cache-Control"
# Matches farna.api.routes.library._MAX_UPLOAD_SIZE (50 MB) — the native
# single-port path must never accept MORE than the Docker path accepts.
_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024
_CACHE_CONTROL_HEADER = "Cache-Control"


class _SpaCacheHeadersMiddleware(BaseHTTPMiddleware):
    """No-cache HTML (index + SPA fallback), immutable hashed assets."""

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        response = await call_next(request)
        if request.url.path.startswith(_ASSETS_PREFIX):
            response.headers[_CACHE_CONTROL_HEADER] = "public, max-age=31536000, immutable"
        elif response.headers.get("content-type", "").startswith("text/html"):
            response.headers[_CACHE_CONTROL_HEADER] = "no-cache, must-revalidate"
        return response


class _UploadLimitMiddleware(BaseHTTPMiddleware):
    """413 Content-Length over the limit — parity with the route-level caps."""

    def __init__(self, app: Any, limit_bytes: int) -> None:
        super().__init__(app)
        self._limit_bytes = limit_bytes

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > self._limit_bytes:
            return PlainTextResponse(
                "Payload too large (upload limit exceeded)",
                status_code=413,
            )
        return await call_next(request)


class _AllowHeaderStaticFiles(StaticFiles):
    """StaticFiles that states this application's own 405 decision (FAR-2957).

    DECISION: a non-GET/HEAD request to the SPA or to its assets is answered
    ``405 Method Not Allowed`` with ``Allow: GET, HEAD`` - not 404. The SPA
    serves the same ``index.html`` document at every client-side route, so the
    resource exists and only the method is unsupported; RFC 9110 section 15.5.6
    then requires an ``Allow`` header on the 405. Choosing 405-with-Allow (over
    404) also keeps the non-API layer consistent with every API 405, which
    advertises its documented methods through ``union_allow_header``.

    Starlette 1.10.0's ``StaticFiles`` already answers ``Allow: GET, HEAD``.
    It is set here explicitly, via ``setdefault`` so a more precise dependency
    value survives, because a 405 without ``Allow`` is exactly the defect this
    ticket exists to close and the header should not depend on a dependency
    default that can change on upgrade.
    """

    async def get_response(self, path: str, scope: MutableMapping[str, Any]) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 405:
                raise
            headers = dict(exc.headers or {})
            headers.setdefault("Allow", "GET, HEAD")
            raise StarletteHTTPException(status_code=405, detail=exc.detail, headers=headers) from exc


def _is_api_path(path: str) -> bool:
    """True when a SPA-mount-relative ``path`` is on the API surface (FAR-3054).

    The mount lives at ``/`` and Starlette hands ``get_response`` the remainder
    of the request path with the leading slash already stripped (``api/v1/...``
    on the pinned Starlette), but that shape is a dependency detail, so the
    check normalises before comparing. Classification is by FIRST path segment:
    only ``api`` and ``api/...`` are the API surface. ``/apiary`` is a frontend
    deep link, not an API path, and must keep falling back to the shell.
    """
    return path.lstrip("/").split("/", 1)[0] == "api"


def _is_scim_path(path: str) -> bool:
    """True when a SPA-mount-relative ``path`` is on the SCIM surface."""
    return path.lstrip("/").split("/", 1)[0] == "scim"


class _SpaFallbackStaticFiles(_AllowHeaderStaticFiles):
    """StaticFiles whose 404s outside /api and /scim fall back to index.html."""

    async def get_response(self, path: str, scope: MutableMapping[str, Any]) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            if _is_api_path(path) or _is_scim_path(path):
                raise
        return await super().get_response("index.html", scope)


def _init_once_mount_spa(app: FastAPI, env: Mapping[str, str] | None = None) -> bool:
    """Flag-gated single-port SPA mount (returns True only when mounted).

    The mount is registered LAST — after every /api router and the /mcp
    sub-app — so it can never shadow them (locked by the route-collision
    test). The flag being OFF is a normal configuration (Docker/Fly serve the
    SPA from nginx) and is logged at DEBUG; a requested mount that cannot be
    served (no dist directory) is logged at ERROR and never falls back
    silently. Neither is an import failure.
    """
    source = dict(os.environ if env is None else env)
    if read_env(source, _SERVE_SPA_ENV).strip().lower() not in _TRUTHY:
        # SPA off is a legitimate configuration (Docker/Fly serve it from
        # nginx), so this is debug-level, not a warning.
        logger.debug("launcher.serve_spa_disabled env=%s", _SERVE_SPA_ENV)
        return False
    dist_text = read_env(source, _FRONTEND_DIST_ENV)
    dist = Path(dist_text) if dist_text else None
    if dist is None or not dist.is_dir():
        # The flag was requested but the bundle has no dist directory: that is
        # an operator-visible misconfiguration, never a silent fallback.
        logger.error(
            "launcher.serve_spa_refused reason=dist_missing env=%s value=%s (flag set but no frontend dist directory)",
            _FRONTEND_DIST_ENV,
            dist_text or "<unset>",
        )
        return False
    from farna.api.middleware.host_origin import LAN_ORIGINS_ENV, HostOriginMiddleware, split_lan_origins
    from farna.launcher.runtime_config import build_runtime_config_payload, render_runtime_config_js

    assets_dir = dist / "assets"
    if not assets_dir.is_dir():
        logger.warning("launcher.serve_spa_no_assets dir=%s (serving the SPA root anyway)", assets_dir)

    @app.get("/runtime-config.js", include_in_schema=False)
    def runtime_config_endpoint() -> Response:
        payload = build_runtime_config_payload(os.environ)
        return Response(
            content=render_runtime_config_js(payload),
            media_type="application/javascript",
            headers={_CACHE_CONTROL_HEADER: "no-cache, must-revalidate"},
        )

    if assets_dir.is_dir():
        app.mount("/assets", _AllowHeaderStaticFiles(directory=assets_dir), name="spa-assets")
    # SPA fallback registered LAST (nothing above may be shadowed). Non-GET
    # methods are refused 405 + `Allow: GET, HEAD` (see _AllowHeaderStaticFiles).
    app.mount("/", _SpaFallbackStaticFiles(directory=dist, html=True), name="spa")
    app.add_middleware(_UploadLimitMiddleware, limit_bytes=_UPLOAD_LIMIT_BYTES)
    app.add_middleware(_SpaCacheHeadersMiddleware)
    app.add_middleware(HostOriginMiddleware, lan_origins=split_lan_origins(read_env(source, LAN_ORIGINS_ENV)))
    logger.info("launcher.serve_spa_enabled dist=%s host_origin=loopback_allowlist", dist)
    return True


# Flag-gated (default OFF — Docker/Fly unchanged). Native `farna-control start`
# (and its bundle launchers) set FARNA_CONTROL_SERVE_SPA=1 +
# FARNA_CONTROL_FRONTEND_DIST=... to serve the SPA from the API port behind the
# loopback Host/Origin allowlist. The names are the single canonical contract in
# farna.launcher.env_contract.
# Prefixed `_init_once_` so the architecture side-effect test permits this
# single run-once module-level call (see tests/architecture/test_module_side_effects.py).
_init_once_mount_spa(app, os.environ)
