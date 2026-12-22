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
Revises: 0394_agent_version_remove_modes
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0395_secret_use_grandfather"
down_revision: str | None = "0394_agent_version_remove_modes"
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
    # migration-gate: additive-sql
    op.execute(_STAMP_GRAPH_NODES_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_ENV_PROFILE_SECRET_REFS_SQL)
    # migration-gate: additive-sql
    op.execute(_STAMP_SNIPPET_VERSION_REFS_SQL)


def downgrade() -> None:
    op.drop_index("ix_secret_ref_grandfathers_org_surface_resource", table_name="secret_ref_grandfathers")
    op.drop_index("ix_secret_ref_grandfathers_organisation_id", table_name="secret_ref_grandfathers")
    op.drop_table("secret_ref_grandfathers")
