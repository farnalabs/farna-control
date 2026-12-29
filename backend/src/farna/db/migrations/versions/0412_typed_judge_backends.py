"""Typed judge backend registry (ADR 066 S3).

Adds ``typed_judge_backends``: one org-scoped row per declared judge backing.
Two kinds are enforced by CHECK constraints:

* ``decision_model`` — vendor ``jev``, model class ``system_one``, a vault
  credential reference (``credential_secret_key``) and no ``model_backend_id``;
* ``model_backend`` — an FK to an existing ``model_backends`` row, with no
  vendor/model class and no credential reference (credentials are reused).

A partial unique index
``uq_typed_judge_backends_one_active_decision_model`` on
``(organisation_id, vendor, model_class) WHERE kind = 'decision_model' AND
status = 'active'`` makes the one-active-decision-model invariant structural
(two concurrent activations cannot both commit).

The table is org-scoped with RLS enabled and forced, the ``rls_org_isolation``
policy, role grants and the ``typed_judge_backends`` owner.

Revision ID: 0412_typed_judge_backends
Revises: 0411_account_sso_provider_key
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0412_typed_judge_backends"
down_revision: str | None = "0411_account_sso_provider_key"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_TABLE = "typed_judge_backends"
_ONE_ACTIVE_DECISION_MODEL_INDEX = "uq_typed_judge_backends_one_active_decision_model"
_ONE_ACTIVE_DECISION_MODEL_WHERE = "kind = 'decision_model' AND status = 'active'"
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
        EXECUTE 'ALTER TABLE public.__TABLE__ OWNER TO farna_control_migrate';
    END IF;
END $$;
"""

_ORG_PREDICATE = "(organisation_id = (NULLIF(current_setting('app.organisation_id'::text, true), ''::text))::uuid)"
_ENABLE_RLS_SQL = "ALTER TABLE public.__TABLE__ ENABLE ROW LEVEL SECURITY"
_FORCE_RLS_SQL = "ALTER TABLE public.__TABLE__ FORCE ROW LEVEL SECURITY"
_ORG_POLICY_SQL = "CREATE POLICY rls_org_isolation ON public.__TABLE__ FOR ALL USING (" + _ORG_PREDICATE + ") WITH CHECK (" + _ORG_PREDICATE + ")"

_DECISION_MODEL_CHECK = "kind <> 'decision_model' OR (vendor IN ('jev') AND model_class IN ('system_one') AND model_backend_id IS NULL AND credential_secret_key IS NOT NULL AND btrim(credential_secret_key) <> '')"
_MODEL_BACKEND_CHECK = "kind <> 'model_backend' OR (vendor IS NULL AND model_class IS NULL AND model_backend_id IS NOT NULL AND credential_secret_key IS NULL)"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organisation_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("vendor", sa.String(length=50), nullable=True),
        sa.Column("model_class", sa.String(length=50), nullable=True),
        sa.Column("model_backend_id", sa.Uuid(), nullable=True),
        sa.Column("credential_secret_key", sa.String(length=255), nullable=True),
        sa.Column("base_url", sa.String(length=500), nullable=True),
        sa.Column("cost_per_call_usd", sa.Numeric(precision=14, scale=6), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="inactive", nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_typed_judge_backends"),
        sa.ForeignKeyConstraint(
            ["organisation_id"],
            ["organisations.id"],
            ondelete="CASCADE",
            name="typed_judge_backends_organisation_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["model_backend_id"],
            ["model_backends.id"],
            ondelete="RESTRICT",
            name="fk_typed_judge_backends_model_backend",
        ),
        sa.UniqueConstraint("organisation_id", "name", name="uq_typed_judge_backends_org_name"),
        sa.CheckConstraint("kind IN ('decision_model', 'model_backend')", name="ck_typed_judge_backends_kind"),
        sa.CheckConstraint(_DECISION_MODEL_CHECK, name="ck_typed_judge_backends_decision_model"),
        sa.CheckConstraint(_MODEL_BACKEND_CHECK, name="ck_typed_judge_backends_model_backend"),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_typed_judge_backends_status"),
        sa.CheckConstraint(
            "cost_per_call_usd IS NULL OR cost_per_call_usd >= 0",
            name="ck_typed_judge_backends_cost",
        ),
    )
    op.create_index("ix_typed_judge_backends_organisation_id", _TABLE, ["organisation_id"])
    op.create_index(
        _ONE_ACTIVE_DECISION_MODEL_INDEX,
        _TABLE,
        ["organisation_id", "vendor", "model_class"],
        unique=True,
        postgresql_where=sa.text(_ONE_ACTIVE_DECISION_MODEL_WHERE),
    )
    # migration-gate: additive-sql
    op.execute(_OWNER_IF_ROLE_EXISTS.replace("__TABLE__", _TABLE))
    for role in _APP_ROLES:
        # migration-gate: additive-sql
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_ENABLE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_FORCE_RLS_SQL.replace("__TABLE__", _TABLE))
    # migration-gate: additive-sql
    op.execute(_ORG_POLICY_SQL.replace("__TABLE__", _TABLE))


def downgrade() -> None:
    op.drop_index(_ONE_ACTIVE_DECISION_MODEL_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
