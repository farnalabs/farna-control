"""System seeding: system schemas (org creation) + FARNA_CONTROL_USERS boot seeding.

The FARNA_CONTROL_USERS seeder was promoted from ``farna.api.main`` (FAR-671 /
ADR 031 Decision 2) so the native launcher and the container boot share one
implementation. The DB layer stays free of api imports (import-linter
``db-does-not-import-core``): the ORCHESTRATOR takes an already-built session
factory — the caller (API boot wrapper, native launcher) resolves the
engine/factory from its own layer. The single-entry and rehash seeders are
pure DB logic (lazy model/password imports, same pattern the API version
used).

FAR-1561: seeding a user GRANTS a credential and a role — ``admin`` for the
first human account and for the two literal admin emails, otherwise ``runner``
— so this module also appends a SYSTEM-actor audit event. FAR-348: the FIRST
human account on an install is additionally ``is_system_admin`` regardless of
email (see the seeder below). That
is the one ``db -> core`` seam this module carries, exempted in
``backend/.importlinter`` next to the four ``db.crud.* -> core.audit_logger``
exemptions: the seed only invokes the append; audit-chain semantics stay in
core.

FAR-1574: that append helper (:func:`append_user_grant_audit`) is public
because ``farna-control users add --admin`` escalates the membership the seeder just
created — a second privilege grant with its own honest ``actor_source``
(``cli_admin_escalation``). The credential + initial membership stay covered
by ``user_seeded``; the escalation records itself separately, never twice.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.schema import Schema, SchemaVersion
from farna.db.rls import set_rls_org

_log = logging.getLogger(__name__)

#: ``audit_events.actor_source`` stamped on every FARNA_CONTROL_USERS seed append —
#: the honest machine actor for a grant made with no HTTP principal in scope.
_SEED_ACTOR_SOURCE = "boot_seed"
_SEED_AUDIT_LOG_KEY = "db.seed.boot_user_audit_failed"

SYSTEM_SCHEMAS = [
    {
        "abstract_name": "_system.schema_freeform",
        "name": "schema_freeform",
        "version": "v1",
        "definition": {"type": "object"},
    },
    {
        "abstract_name": "_system.schema_text",
        "name": "schema_text",
        "version": "v1",
        "definition": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "abstract_name": "_system.schema_trigger_payload",
        "name": "schema_trigger_payload",
        "version": "v1",
        "definition": {
            "type": "object",
            "properties": {},
            "additionalProperties": True,
        },
    },
]


async def seed_system_schemas(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """Create system schemas for an organisation if they don't already exist.

    ``schemas`` carries the ``rls_org_isolation`` policy, which compares
    ``organisation_id`` to the ``app.organisation_id`` setting. The boot seeder
    opens a fresh session per org with no tenant context, so under the
    non-owner runtime role the existence check saw zero rows and the INSERT was
    rejected (FAR-2265, ``system_schemas.seed_org_failed``). Scope the
    transaction to *org_id* first — idempotent for callers that already did.
    """
    await set_rls_org(session, org_id)
    from farna.db.crud.workspace import ensure_default_workspace

    workspace = await ensure_default_workspace(session, org_id=org_id, created_by=account_id)
    for spec in SYSTEM_SCHEMAS:
        existing = await session.execute(
            select(Schema).where(
                Schema.organisation_id == org_id,
                Schema.name == spec["name"],
            )
        )
        if existing.scalar_one_or_none() is not None:
            continue

        schema = Schema(
            organisation_id=org_id,
            workspace_id=workspace.id,
            visibility="org",
            name=spec["name"],
            abstract_name=spec["abstract_name"],
            account_id=account_id,
            description=f"System schema: {spec['name']}",
            system=True,
        )
        session.add(schema)
        await session.flush()

        schema_version = SchemaVersion(
            organisation_id=org_id,
            schema_id=schema.id,
            version=spec["version"],
            version_number=1,
            definition_json=spec["definition"],
            account_id=account_id,
            published=True,
        )
        session.add(schema_version)
        _log.info("seed.system_schema_created", extra={"org_id": str(org_id), "schema_name": spec["name"]})


async def _seed_runner_profile_values(
    session: AsyncSession,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    values: dict[str, Any],
    *,
    log_event: str,
) -> None:
    """Insert one shipped runner profile row for *org_id* if its provider is not already seeded."""
    from farna.db.models.environment_profile import EnvironmentProfile

    # ORM select (not raw text) so the Uuid bind is rendered by the dialect:
    # SQLite stores Uuid columns as 32-char hex while ``str(uuid)`` is dashed,
    # so a raw-text comparison silently misses an existing row and collides with
    # ``uq_environment_profiles_org_name`` on a second seed.
    existing = await session.execute(
        select(EnvironmentProfile.id)
        .where(
            EnvironmentProfile.organisation_id == org_id,
            EnvironmentProfile.provider_type == values["provider_type"],
            EnvironmentProfile.deleted_at.is_(None),
        )
        .limit(1)
    )
    if existing.first() is not None:
        return
    from farna.db.crud.workspace import ensure_default_workspace

    workspace = await ensure_default_workspace(session, org_id=org_id, created_by=account_id)
    profile = EnvironmentProfile(
        organisation_id=org_id,
        workspace_id=workspace.id,
        account_id=account_id,
        name=values["name"],
        description=values["description"],
        provider_type=values["provider_type"],
        image_ref=values["image_ref"],
        capabilities_json=values["capabilities_json"],
        config_json=values["config_json"],
        network_policy=values["network_policy"],
        initialisation_strategy=values["initialisation_strategy"],
        secret_refs_json=values["secret_refs_json"],
        persistence_policy=values["persistence_policy"],
        visibility=values.get("visibility", "org"),
    )
    session.add(profile)
    await session.flush()
    _log.info(
        log_event,
        extra={"org_id": str(org_id), "profile_name": values["name"]},
    )


async def seed_bundled_runner_profile(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """Seed a shipped runner EnvironmentProfile for every provider the hub registers.

    Docker registers (and seeds "Bundled Runner (Docker)") when an explicit
    endpoint is configured and passes FAR-1038 TLS; Kubernetes registers (and
    seeds "Kubernetes Runner") when ``FARNA_CONTROL_KUBERNETES_ENABLED`` is
    enabling and the ``kubernetes-asyncio`` SDK imports; E2B registers when an
    API key is configured (environment variable or runtime override) and has
    no shipped profile. A fresh install with no registered runner provider
    seeds no profile; the skip log names the configuration to set, the Docker
    TLS remediation when a configured endpoint is unusable, the unimportable
    provider module when an enabled provider's dependency is missing, or the
    missing ``kubernetes-asyncio`` SDK when Kubernetes is enabled without it.
    Idempotent per provider: an org that already carries a live profile of
    that provider keeps it, and template updates stay live-drift surfaced.
    """
    from farna.core.runtime_provider import (
        configured_runner_providers,
        docker_endpoint_unusable_reason,
        kubernetes_registration_blocked_reason,
        provider_module_blocked_reason,
    )
    from farna.db.bundled_runner_template import (
        BUNDLED_RUNNER_PROVIDER_TYPE,
        KUBERNETES_RUNNER_PROVIDER_TYPE,
        build_bundled_runner_profile_values,
        build_kubernetes_runner_profile_values,
    )

    configured = configured_runner_providers()
    if not configured:
        unusable_reason = docker_endpoint_unusable_reason()
        kubernetes_blocked_reason = kubernetes_registration_blocked_reason()
        import_blocked_reason = provider_module_blocked_reason()
        if unusable_reason is not None:
            remediation = f"{unusable_reason} No runner profile was seeded."
        elif kubernetes_blocked_reason is not None:
            remediation = f"{kubernetes_blocked_reason}; no runner profile was seeded."
        elif import_blocked_reason is not None:
            remediation = f"{import_blocked_reason}; no runner profile was seeded."
        else:
            remediation = "Configure an execution engine and restart: set FARNA_CONTROL_E2B_API_KEY, FARNA_CONTROL_DOCKER_HOST, or FARNA_CONTROL_KUBERNETES_ENABLED=1; no runner profile was seeded."
        _log.warning(
            "seed.runner_profile_skipped_no_provider",
            extra={
                "org_id": str(org_id),
                "remediation": remediation,
            },
        )
        return
    profile_builders = {
        BUNDLED_RUNNER_PROVIDER_TYPE: (build_bundled_runner_profile_values, "seed.bundled_runner_profile_created"),
        KUBERNETES_RUNNER_PROVIDER_TYPE: (build_kubernetes_runner_profile_values, "seed.kubernetes_runner_profile_created"),
    }
    for provider_type in configured:
        if provider_type == "e2b":
            continue
        build_values, log_event = profile_builders[provider_type]
        await _seed_runner_profile_values(
            session,
            org_id,
            account_id,
            build_values(),
            log_event=log_event,
        )


#: The tenant organisation a fresh install gets (API boot, FARNA_CONTROL_USERS seeding
#: and ``farna-control users add`` all resolve it through
#: :func:`ensure_default_organisation`).
DEFAULT_ORG_NAME = "Default Organisation"
DEFAULT_ORG_SLUG = "default"


async def first_tenant_organisation(session: Any) -> Any:
    """The oldest LIVE tenant organisation, or None.

    The sentinel rows the baseline migration seeds — the nil-UUID
    "Orphan (unattributed errors)" org (``SYSTEM_ORG_ID``) and the library
    registry org (``REGISTRY_ORG_ID``) — are infrastructure, never a
    tenant. "Oldest org" without excluding them picks the orphan org on every
    fresh install, because the migration creates it first (FAR-2581): users
    seeded there are RLS-partitioned away from every tenant and the login
    tenant resolver ignores the org entirely.
    """
    from farna.db.crud.organisation import _SENTINEL_ORG_IDS
    from farna.db.models.organisation import Organisation

    result = await session.execute(
        select(Organisation)
        .where(
            Organisation.status == "active",
            Organisation.deleted_at.is_(None),
            Organisation.id.notin_(_SENTINEL_ORG_IDS),
        )
        .order_by(Organisation.created_at)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def ensure_default_organisation(session: Any) -> tuple[Any, bool]:
    """Return ``(tenant_org, created)``, creating the default org when none exists.

    The single implementation of "a fresh install gets a Default
    Organisation" shared by the API boot (``_ensure_default_org``), the
    FARNA_CONTROL_USERS boot seeder and the ``users add`` CLI, so a first admin can
    never land in a sentinel org whichever path creates it.
    """
    from farna.db.models.organisation import Organisation

    org = await first_tenant_organisation(session)
    if org is not None:
        return org, False
    org = Organisation(name=DEFAULT_ORG_NAME, slug=DEFAULT_ORG_SLUG)
    session.add(org)
    await session.flush()
    # ADR 077 §1 / FAR-3678: a new organisation boot path seeds its Default
    # workspace in the same transaction (the workspace policy is org-scoped, so
    # bind RLS to the new org before inserting).
    from farna.db.crud.workspace import new_default_workspace

    await set_rls_org(session, org.id)
    session.add(new_default_workspace(org.id))
    await session.flush()
    _log.info("startup.default_org_created", extra={"org_id": str(org.id)})
    return org, True


async def seed_bundled_runner_profile_guarded(
    session: Any,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    log_key: str,
) -> None:
    """Best-effort ``seed_bundled_runner_profile`` isolated in a savepoint.

    A first-admin / first-login / rehash seed runs inside the caller's
    transaction, and the account grant it accompanies must survive any seed
    failure.  On a real session the seed is wrapped in a SAVEPOINT so a failed
    INSERT — a concurrent seed's unique violation, or a database that has not
    yet migrated ``environment_profiles`` — rolls back ONLY the seed and leaves
    the caller's transaction usable.  Without this, a failure on PostgreSQL
    aborts the whole transaction and the commit that follows it fails, turning
    a missing profile into a failed login or failed user creation.

    Lightweight session doubles (unit tests that mock the session) expose no
    savepoint, so they are passed straight through; the seed's own existence
    read makes it a no-op there.

    Failures are logged loudly and never re-raised (``CancelledError`` always
    propagates): the caller's grant is the primary operation, the profile seed
    is bootstrap that the next boot / login retries.
    """
    try:
        if isinstance(session, AsyncSession):
            async with session.begin_nested():
                await seed_bundled_runner_profile(session, org_id, account_id)
        else:
            await seed_bundled_runner_profile(session, org_id, account_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            log_key,
            extra={"org_id": str(org_id), "account_id": str(account_id)},
            exc_info=True,
        )


async def seed_modulo_users(session_factory: Callable[[], Any], users: str) -> None:
    """Seed FARNA_CONTROL_USERS env var entries into the account + membership tables.

    Accepts both bcrypt hashes (user1:$2b$12$hash) and plaintext passwords
    (admin:admin). Plaintext passwords are auto-hashed with bcrypt at seed
    time. Skips when *users* is empty. Users land in the oldest TENANT
    organisation (never a sentinel org), created on demand (FAR-2581).

    Takes the session FACTORY (not Settings) so this DB-layer module never
    imports the API layer — the API boot wrapper and the native launcher each
    resolve their own engine/factory (FAR-671).
    """
    if not users:
        return

    async with session_factory() as session, session.begin():
        org, _created = await ensure_default_organisation(session)
        # Bind the seeding org before the membership reads/writes: the boot seed
        # runs as the non-BYPASSRLS app role with no request context, and
        # ``org_memberships`` no longer carries a fail-open NULL arm (ADR 070 §2,
        # migration 0367). The org is known here, so scope to it exactly.
        await set_rls_org(session, org.id)
        for entry in users.split(","):
            await seed_modulo_user(session, org, entry)


async def append_user_grant_audit(
    session: Any,
    *,
    org_id: uuid.UUID,
    event_type: str,
    account_id: uuid.UUID | None,
    payload: dict[str, Any],
    actor_source: str = _SEED_ACTOR_SOURCE,
    log_key: str = _SEED_AUDIT_LOG_KEY,
) -> None:
    """Record a user-credential / role grant on the organisation's audit chain.

    A seed entry creates a login credential and — for ``admin`` /
    ``admin@farna.dev`` — the ``admin`` role, with no HTTP principal in
    scope; ``farna-control users add --admin`` escalates a seeded membership to
    ``admin`` the same way (FAR-1574). Either way the event carries the
    SYSTEM actor plus an honest ``actor_source`` (``boot_seed`` /
    ``cli_admin_escalation``), the same convention
    ``core.audit_logger.background`` enforces for every other background
    write.

    Appended IN the caller's transaction (the seam ``db.crud.*`` audit
    appends use): the grant and its record commit atomically, and
    ``append_audit_event`` isolates the append in a savepoint, so a failed
    record can never discard the grant it describes. ``set_rls_org`` runs
    first — ``audit_events`` carries the STRICT org-only RLS policy (the
    NULL-context fallback ``org_memberships`` enjoys does not apply to it), so
    an unbound session would fail-closed to 42501 on PostgreSQL.

    Fail-open with a loud log (the grant is already made; mirrors the admin
    create-user route): ``CancelledError`` always propagates.

    Args:
        session: The caller's session, inside an open transaction.
        org_id: Owning organisation (bound as the RLS org context).
        event_type: Chained-audit event type (``user_seeded`` /
            ``user_rehashed`` / ``user_admin_escalated``).
        account_id: The granted account, as the event's ``resource_id``.
        payload: Event payload, applied after the SYSTEM-actor markers —
            callers must not carry ``actor`` / ``actor_source`` keys of their
            own; those are stamped by this helper.
        actor_source: Which grant path caused the change.
        log_key: Log key for an append failure.
    """
    from farna.core.audit_logger import append_audit_event
    from farna.core.audit_logger.labels import SYSTEM_ACTOR

    try:
        await set_rls_org(session, org_id)
        await append_audit_event(
            session,
            org_id=org_id,
            event_type=event_type,
            actor_user_id=None,
            resource_type="user",
            resource_id=account_id,
            payload_json={"actor": SYSTEM_ACTOR, "actor_source": actor_source, **payload},
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            log_key,
            extra={"event_type": event_type, "org_id": str(org_id), "account_id": str(account_id)},
        )


async def _human_account_count(session: Any) -> int:
    """Count human principals only — service accounts never suppress the grant.

    FAR-348: the FIRST human account on an instance becomes the org admin AND
    the system admin, whatever its email. The count is instance-wide (the
    ``accounts`` table is not org-scoped and carries no RLS policy) and filters
    on ``kind`` exactly like the first-run setup route
    (``api/routes/setup.py::_human_account_count``), so the two bootstrap paths
    agree on when an install still has no human account.
    """
    from farna.db.models.account import KIND_HUMAN, Account

    result = await session.execute(select(func.count()).select_from(Account).where(Account.kind == KIND_HUMAN))
    return int(result.scalar_one())


async def seed_modulo_user(session: Any, org: Any, entry: str) -> None:
    """Seed a single FARNA_CONTROL_USERS entry (``email:password``) into the account + membership tables.

    Accepts both bcrypt hashes (user1:$2b$12$hash) and plaintext passwords
    (admin:admin). Plaintext passwords are auto-hashed with bcrypt at seed time.

    FAR-348: if NO human account exists yet, the account this call creates is
    the install's first human, so it is made ``is_system_admin`` AND given the
    ``admin`` org role regardless of its email. A subsequent human account
    keeps the legacy rule (``admin`` for the two literal admin addresses,
    otherwise ``runner``) and is never auto-promoted to system admin. The
    first-human grant is computed BEFORE the insert and only applies to a NEW
    account — the :func:`rehash_existing_user` path never promotes.
    """
    from farna.auth.passwords import hash_password
    from farna.db.models.account import Account
    from farna.db.models.org_membership import OrgMembership

    entry = entry.strip()
    if not entry:
        return
    colon = entry.find(":")
    if colon < 1:
        return
    email = entry[:colon]
    pw_part = entry[colon + 1 :]

    result = await session.execute(select(Account).where(Account.email == email))
    existing_account = result.scalar_one_or_none()
    pw_hash = pw_part if pw_part.startswith("$2") else await asyncio.to_thread(hash_password, pw_part)

    if existing_account is not None and (not existing_account.password_hash or not existing_account.password_hash.startswith("$2")):
        await rehash_existing_user(session, org, existing_account, email, pw_hash)
        return

    if existing_account is not None:
        _log.info("startup.user_exists", extra={"email": email})
        return

    # Count humans (never service accounts) BEFORE the insert: zero means this
    # account is the install's first human and takes the system-admin grant.
    is_first_human = await _human_account_count(session) == 0

    account = Account(
        email=email,
        display_name=email.split("@")[0],
        password_hash=pw_hash,
        auth_provider="local",
        is_system_admin=is_first_human,
    )
    session.add(account)
    await session.flush()

    membership = OrgMembership(
        account_id=account.id,
        organisation_id=org.id,
        role="admin" if is_first_human or email in ("admin", "admin@farna.dev") else "runner",
    )
    session.add(membership)
    _log.info("startup.user_seeded", extra={"email": email})
    await append_user_grant_audit(
        session,
        org_id=org.id,
        event_type="user_seeded",
        account_id=account.id,
        payload={
            "summary": f"User {email} seeded with role {membership.role}" + (" and system admin" if is_first_human else ""),
            "email": email,
            "role": membership.role,
            "is_system_admin": is_first_human,
        },
    )
    # ``users add --admin`` and the FARNA_CONTROL_USERS boot path can create the
    # tenant organisation immediately before this user.  They both use this
    # shared seeder, so seed the account-owned runner profile here as well as in
    # the explicit organisation-creation hook.  This closes the first-admin
    # path's gap without requiring a second boot.
    await seed_bundled_runner_profile_guarded(
        session,
        org.id,
        account.id,
        log_key="seed.bundled_runner_profile_failed_for_seeded_user",
    )


async def rehash_existing_user(session: Any, org: Any, existing_account: Any, email: str, pw_hash: str) -> None:
    """Rehash an existing account's plaintext password and ensure its org membership."""
    from farna.db.models.org_membership import OrgMembership

    existing_account.password_hash = pw_hash
    _log.info("startup.user_rehashed", extra={"email": email})

    # Ensure OrgMembership exists and role is correct
    mem_result = await session.execute(
        select(OrgMembership).where(
            OrgMembership.account_id == existing_account.id,
            OrgMembership.organisation_id == org.id,
        )
    )
    membership = mem_result.scalar_one_or_none()
    admin_role = "admin" if email in ("admin", "admin@farna.dev") else None
    previous_role = membership.role if membership is not None else None
    if membership is not None:
        if admin_role and membership.role != "admin":
            membership.role = "admin"
            _log.info("startup.user_role_set_admin", extra={"email": email})
        else:
            _log.info("startup.user_exists", extra={"email": email})
        final_role = membership.role
    else:
        new_membership = OrgMembership(
            account_id=existing_account.id,
            organisation_id=org.id,
            role=admin_role or "runner",
        )
        session.add(new_membership)
        _log.info("startup.user_membership_created", extra={"email": email})
        final_role = new_membership.role

    # A rehash is also a privilege decision: the seeded password can ESCALATE
    # the account to ``admin`` (see ``admin_role`` above), so the credential
    # rotation and the role it landed on are recorded together (FAR-1561).
    # ``role_granted`` reports the ACTUAL escalation, not the email: it is true
    # only when the membership went from "not admin" (a lower role, or no
    # membership at all) to ``admin``. An admin email whose membership is
    # ALREADY admin escalates nothing and must record false, so the chain never
    # implies a privilege grant that did not happen.
    role_granted = final_role == "admin" and previous_role != "admin"
    await append_user_grant_audit(
        session,
        org_id=org.id,
        event_type="user_rehashed",
        account_id=existing_account.id,
        payload={
            "summary": f"User {email} credential rehashed with role {final_role}",
            "email": email,
            "role": final_role,
            "role_granted": role_granted,
        },
    )
    # An upgrade can rehash an account that already exists in an org whose
    # runner profile was never seeded (FAR-2981).  The account is a valid owner
    # by the time we get here, so seed it now rather than waiting for a client
    # login.  Idempotent; failures are isolated and never discard the rehash.
    await seed_bundled_runner_profile_guarded(
        session,
        org.id,
        existing_account.id,
        log_key="seed.bundled_runner_profile_failed_for_rehashed_user",
    )
