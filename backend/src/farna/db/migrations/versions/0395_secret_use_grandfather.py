"""FAR-3523 - grandfather stamps for pre-existing org-vault secret references.

Adds ``secret_ref_grandfathers`` and stamps every exact stored secret-reference
binding that already exists when the migration runs:

* ``agent_version_secret_refs`` rows (bare vault key parsed from
  ``secretref://<key>``);
* pipeline graph node ``env_vars`` entries carrying ``{{ secrets.KEY }}``;
* composite template sub-graph node ``env_vars`` entries carrying
  ``{{ secrets.KEY }}``;
* environment profile ``secret_refs_json`` entries;
* snippet version bodies carrying ``{{ secrets.KEY }}``.

The stamp is the only grandfather mechanism: a write retaining an exact
pre-existing binding without ``secret.use`` must find the matching stamp, and
any new binding key or target, new resource/version/node, copy/fork/import or
delivery-context change requires ``secret.use``.

Revision ID: 0395_secret_use_grandfather
Revises: 0403_agent_version_remove_modes
Create Date: 2026-12-22
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0395_secret_use_grandfather"
down_revision: str | None = "0403_agent_version_remove_modes"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_OWNER_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'farna_control_migrate') THEN
        EXECUTE 'ALTER TABLE public.secret_ref_grandfathers OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ENABLE_RLS_SQL = "ALTER TABLE public.secret_ref_grandfathers ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.secret_ref_grandfathers FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = (
    "CREATE POLICY rls_org_isolation ON public.secret_ref_grandfathers FOR ALL USING ((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)) WITH CHECK ((organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid))"
)

_STAMP_AGENT_VERSION_SECRET_REFS_SQL = """
INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
SELECT r.organisation_id,
       'agent_version_secret_ref',
       r.agent_version_id,
       r.env_var,
       substr(r.secret_key, length('secretref://') + 1)
FROM public.agent_version_secret_refs AS r
WHERE coalesce(r.mode, 'include') <> 'remove'
  AND r.secret_key IS NOT NULL
  AND r.secret_key LIKE 'secretref://%'
  AND length(r.secret_key) > length('secretref://')
ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING
"""

_STAMP_AGENT_VERSION_INHERITED_SECRET_REFS_SQL = """
INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
WITH RECURSIVE chains AS (
    SELECT v.organisation_id, v.id AS child_id, v.id AS ancestor_id, ARRAY[v.id] AS path
    FROM public.agent_versions AS v
    UNION ALL
    SELECT c.organisation_id, c.child_id, p.parent_version_id, c.path || p.parent_version_id
    FROM chains AS c
    JOIN public.agent_versions AS p ON p.id = c.ancestor_id AND p.organisation_id = c.organisation_id
    WHERE p.parent_version_id IS NOT NULL
      AND NOT (p.parent_version_id = ANY(c.path))
), refs AS (
    SELECT c.organisation_id, c.child_id, r.env_var,
           substr(r.secret_key, length('secretref://') + 1) AS secret_key
    FROM chains AS c
    JOIN public.agent_version_secret_refs AS r
      ON r.agent_version_id = c.ancestor_id AND r.organisation_id = c.organisation_id
    WHERE coalesce(r.mode, 'include') <> 'remove'
      AND r.secret_key IS NOT NULL
      AND r.secret_key LIKE 'secretref://%'
      AND length(r.secret_key) > length('secretref://')
)
SELECT organisation_id, 'agent_version_secret_ref', child_id, env_var, secret_key
FROM refs
ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING
"""

_STAMP_GRAPH_NODES_SQL = """
DO $$
DECLARE
    rec RECORD;
    node JSONB;
    env RECORD;
    vault_key TEXT;
BEGIN
    FOR rec IN
        SELECT id, organisation_id, graph_nodes_json::jsonb AS graph_nodes_json
        FROM public.pipelines
        WHERE graph_nodes_json IS NOT NULL
          AND jsonb_typeof(graph_nodes_json::jsonb) = 'array'
    LOOP
        FOR node IN SELECT value FROM jsonb_array_elements(rec.graph_nodes_json) LOOP
            IF jsonb_typeof(node) = 'object' AND jsonb_typeof(node->'env_vars') = 'object' THEN
                FOR env IN SELECT key, value FROM jsonb_each_text(node->'env_vars') LOOP
                    IF env.value ~ '^\\s*\\{\\{\\s*secrets\\.[A-Za-z0-9_.:-]+\\s*\\}\\}\\s*$' THEN
                        vault_key := substring(env.value FROM '\\{\\{\\s*secrets\\.([A-Za-z0-9_.:-]+)\\s*\\}\\}');
                        INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
                        VALUES (rec.organisation_id, 'pipeline_node_env_var', rec.id, coalesce(node->>'id', '') || ':' || env.key, vault_key)
                        ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING;
                    END IF;
                END LOOP;
            END IF;
        END LOOP;
    END LOOP;

    FOR rec IN
        SELECT id, organisation_id, sub_pipeline_graph_json::jsonb AS sub_pipeline_graph_json
        FROM public.composite_templates
        WHERE sub_pipeline_graph_json IS NOT NULL
          AND jsonb_typeof(sub_pipeline_graph_json::jsonb) = 'object'
          AND jsonb_typeof((sub_pipeline_graph_json::jsonb)->'nodes') = 'array'
    LOOP
        FOR node IN SELECT value FROM jsonb_array_elements(rec.sub_pipeline_graph_json->'nodes') LOOP
            IF jsonb_typeof(node) = 'object' AND jsonb_typeof(node->'env_vars') = 'object' THEN
                FOR env IN SELECT key, value FROM jsonb_each_text(node->'env_vars') LOOP
                    IF env.value ~ '^\\s*\\{\\{\\s*secrets\\.[A-Za-z0-9_.:-]+\\s*\\}\\}\\s*$' THEN
                        vault_key := substring(env.value FROM '\\{\\{\\s*secrets\\.([A-Za-z0-9_.:-]+)\\s*\\}\\}');
                        INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
                        VALUES (rec.organisation_id, 'composite_template_node_env_var', rec.id, coalesce(node->>'id', '') || ':' || env.key, vault_key)
                        ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING;
                    END IF;
                END LOOP;
            END IF;
        END LOOP;
    END LOOP;
END $$;
"""

_STAMP_LIBRARY_PRIMITIVE_CONTENT_SQL = """
DO $$
DECLARE
    rec RECORD;
    scope_rec RECORD;
    node JSONB;
    env RECORD;
    vault_key TEXT;
    scopes JSONB;
BEGIN
    FOR rec IN
        SELECT id, organisation_id, content_json::jsonb AS content_json
        FROM public.library_primitives
        WHERE content_json IS NOT NULL
          AND jsonb_typeof(content_json::jsonb) = 'object'
    LOOP
        scopes := jsonb_build_array(
            jsonb_build_object('scope', 'nodes', 'nodes', rec.content_json->'nodes'),
            jsonb_build_object('scope', 'graph_nodes_json', 'nodes', rec.content_json->'graph_nodes_json'),
            jsonb_build_object('scope', 'graph_nodes', 'nodes', rec.content_json->'graph_nodes'),
            jsonb_build_object('scope', 'pipeline.graph_nodes_json', 'nodes', rec.content_json->'pipeline'->'graph_nodes_json'),
            jsonb_build_object('scope', 'bundle.pipeline.graph_nodes_json', 'nodes', rec.content_json->'bundle'->'pipeline'->'graph_nodes_json')
        );
        FOR scope_rec IN SELECT value->>'scope' AS scope, value->'nodes' AS nodes FROM jsonb_array_elements(scopes) LOOP
            IF jsonb_typeof(scope_rec.nodes) = 'array' THEN
                FOR node IN SELECT value FROM jsonb_array_elements(scope_rec.nodes) LOOP
                    IF jsonb_typeof(node) = 'object' AND jsonb_typeof(node->'env_vars') = 'object' THEN
                        FOR env IN SELECT key, value FROM jsonb_each_text(node->'env_vars') LOOP
                            IF env.value ~ '^\\s*\\{\\{\\s*secrets\\.[A-Za-z0-9_.:-]+\\s*\\}\\}\\s*$' THEN
                                vault_key := substring(env.value FROM '\\{\\{\\s*secrets\\.([A-Za-z0-9_.:-]+)\\s*\\}\\}');
                                INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
                                VALUES (rec.organisation_id, 'library_primitive_content', rec.id, scope_rec.scope || ':' || coalesce(node->>'id', '') || ':' || env.key, vault_key)
                                ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING;
                            END IF;
                        END LOOP;
                    END IF;
                END LOOP;
            END IF;
        END LOOP;
    END LOOP;
END $$;
"""


_STAMP_ENV_PROFILE_SECRET_REFS_SQL = """
DO $$
DECLARE
    rec RECORD;
    entry TEXT;
    vault_key TEXT;
BEGIN
    FOR rec IN
        SELECT id, organisation_id, secret_refs_json::jsonb AS secret_refs_json
        FROM public.environment_profiles
        WHERE secret_refs_json IS NOT NULL
          AND jsonb_typeof(secret_refs_json::jsonb) = 'array'
    LOOP
        FOR entry IN SELECT value FROM jsonb_array_elements_text(rec.secret_refs_json) LOOP
            vault_key := btrim(entry);
            IF vault_key LIKE 'secretref://%' THEN
                vault_key := btrim(substr(vault_key, length('secretref://') + 1));
            ELSIF vault_key ~ '^\\{\\{\\s*secrets\\.[A-Za-z0-9_.:-]+\\s*\\}\\}$' THEN
                vault_key := substring(vault_key FROM '\\{\\{\\s*secrets\\.([A-Za-z0-9_.:-]+)\\s*\\}\\}');
            END IF;
            IF vault_key IS NOT NULL AND vault_key <> '' THEN
                INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
                VALUES (rec.organisation_id, 'environment_profile_secret_ref', rec.id, vault_key, vault_key)
                ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING;
            END IF;
        END LOOP;
    END LOOP;
END $$;
"""

_STAMP_SNIPPET_VERSION_REFS_SQL = """
DO $$
DECLARE
    rec RECORD;
    match TEXT[];
    vault_key TEXT;
BEGIN
    FOR rec IN SELECT id, organisation_id, body FROM public.snippet_versions LOOP
        FOR match IN SELECT regexp_matches(rec.body, '\\{\\{\\s*secrets\\.([A-Za-z0-9_.:-]+)\\s*\\}\\}', 'g') LOOP
            vault_key := match[1];
            INSERT INTO public.secret_ref_grandfathers (organisation_id, surface, resource_id, target, secret_key)
            VALUES (rec.organisation_id, 'snippet_version_body', rec.id, 'body:' || vault_key, vault_key)
            ON CONFLICT (organisation_id, surface, resource_id, target, secret_key) DO NOTHING;
        END LOOP;
    END LOOP;
END $$;
"""


def _backfill_existing_operator_key_audit(bind: sa.Connection) -> None:  # NOSONAR S3776 - one migration backfill pass over binding-key sources
    """Append an audited ``secret_use_key_granted`` event per pre-existing operator key."""
    import json
    import uuid
    from datetime import UTC, datetime

    from farna.core.audit_logger.hashing import compute_event_hash

    rows = bind.execute(  # migration-gate: data-only
        sa.text("SELECT id, organisation_id, name, role, lookup_prefix, grants FROM public.org_api_keys WHERE revoked_at IS NULL AND ((role IN ('operator', 'admin') AND grants IS NULL) OR (grants IS NOT NULL AND position('secret.use' in grants) > 0)) ORDER BY organisation_id, created_at, id")
    ).fetchall()
    by_org: dict[str, list[Any]] = {}
    for row in rows:
        by_org.setdefault(str(row[1]), []).append(row)
    for org_id, keys in by_org.items():
        existing_rows = bind.execute(  # migration-gate: data-only
            sa.text("SELECT resource_id FROM public.audit_events WHERE organisation_id = :org AND event_type = 'secret_use_key_granted'"),
            {"org": org_id},
        ).fetchall()
        existing_ids = {str(item[0]) for item in existing_rows if item[0] is not None}
        head = bind.execute(  # migration-gate: data-only
            sa.text("SELECT last_event_hash, last_event_id, event_count FROM public.audit_chain_heads WHERE organisation_id = :org FOR UPDATE"),
            {"org": org_id},
        ).fetchone()
        if head is None:
            bind.execute(  # migration-gate: data-only
                sa.text("INSERT INTO public.audit_chain_heads (id, organisation_id, last_event_hash, last_event_id, event_count) VALUES (:id, :org, '', NULL, 0)"),
                {"id": str(uuid.uuid4()), "org": org_id},
            )
            prev_hash: str | None = None
            event_count = 0
        else:
            prev_hash = head[0] or None
            event_count = int(head[2] or 0)
        changed = False
        last_event_id = head[1] if head is not None else None
        for key in keys:
            key_id = str(key[0])
            if key_id in existing_ids:
                continue
            created_at = datetime.now(UTC)
            event_id = uuid.uuid4()
            grants = None
            if key[5] is not None:
                grants = sorted(part for part in str(key[5]).split() if part)
            payload = {
                "key_id": key_id,
                "name": key[2],
                "role": key[3],
                "lookup_prefix": f"mk_{key[4]}****",
                "grants": grants,
                "secret_use_granted": True,
                "backfilled_by_migration": "0395_secret_use_grandfather",
                "decision": "existing operator key gains secret.use on deploy",
            }
            event_hash = compute_event_hash(
                event_type="secret_use_key_granted",
                actor_user_id=None,
                resource_type="api_key",
                resource_id=key_id,
                payload_json=payload,
                request_id=None,
                previous_hash=prev_hash,
                event_id=str(event_id),
                organisation_id=org_id,
                created_at=created_at.isoformat(),
            )
            bind.execute(  # migration-gate: data-only
                sa.text(
                    "INSERT INTO public.audit_events "
                    "(id, organisation_id, event_type, account_id, resource_type, resource_id, payload_json, request_id, previous_hash, created_at, updated_at) "
                    "VALUES (:id, :org, 'secret_use_key_granted', NULL, 'api_key', :rid, CAST(:payload AS jsonb), NULL, :prev, :created, :created)"
                ),
                {
                    "id": str(event_id),
                    "org": org_id,
                    "rid": key_id,
                    "payload": json.dumps(payload, sort_keys=True),
                    "prev": prev_hash,
                    "created": created_at,
                },
            )
            prev_hash = event_hash
            event_count += 1
            last_event_id = event_id
            changed = True
        if changed:
            bind.execute(  # migration-gate: data-only
                sa.text("UPDATE public.audit_chain_heads SET last_event_hash = :hash, last_event_id = :event_id, event_count = :count WHERE organisation_id = :org"),
                {"hash": prev_hash or "", "event_id": str(last_event_id), "count": event_count, "org": org_id},
            )


def _grant() -> None:
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", "secret_ref_grandfathers"))


def upgrade() -> None:
    op.create_table(
        "secret_ref_grandfathers",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("surface", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.Uuid(), nullable=False),
        sa.Column("target", sa.String(length=512), nullable=False),
        sa.Column("secret_key", sa.String(length=255), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_secret_ref_grandfathers"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="secret_ref_grandfathers_organisation_id_fkey",
        ),
        sa.UniqueConstraint(
            "organisation_id",
            "surface",
            "resource_id",
            "target",
            "secret_key",
            name="uq_secret_ref_grandfathers_binding",
        ),
        sa.CheckConstraint("surface <> ''", name="ck_secret_ref_grandfathers_surface_not_empty"),
        sa.CheckConstraint("target <> ''", name="ck_secret_ref_grandfathers_target_not_empty"),
        sa.CheckConstraint("secret_key <> ''", name="ck_secret_ref_grandfathers_secret_key_not_empty"),
    )
    op.create_index("ix_secret_ref_grandfathers_organisation_id", "secret_ref_grandfathers", ["organisation_id"])
    op.create_index(
        "ix_secret_ref_grandfathers_org_surface_resource",
        "secret_ref_grandfathers",
        ["organisation_id", "surface", "resource_id"],
    )
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS)
    _grant()
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL)
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL)
    # migration-gate: data-only
    op.execute(_STAMP_AGENT_VERSION_SECRET_REFS_SQL)
    # migration-gate: data-only
    op.execute(_STAMP_AGENT_VERSION_INHERITED_SECRET_REFS_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_GRAPH_NODES_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_ENV_PROFILE_SECRET_REFS_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_SNIPPET_VERSION_REFS_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_LIBRARY_PRIMITIVE_CONTENT_SQL)
    _backfill_existing_operator_key_audit(op.get_bind())


def downgrade() -> None:
    op.drop_index("ix_secret_ref_grandfathers_org_surface_resource", table_name="secret_ref_grandfathers")
    op.drop_index("ix_secret_ref_grandfathers_organisation_id", table_name="secret_ref_grandfathers")
    op.drop_table("secret_ref_grandfathers")
