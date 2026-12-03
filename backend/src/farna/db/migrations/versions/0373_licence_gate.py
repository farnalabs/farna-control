"""FAR-2935 - licence and dependency gate: baselines, waivers and verdicts.

Adds the three append-only records the licence gate needs:

``licence_gate_baselines``
    The accepted baseline captured at install: the operator account and the
    identity snapshot, the acceptance timestamp, the reason, the policy version
    and a hash of the accepted finding set.
``licence_gate_waivers``
    One row per suppressed finding. ``kind`` is ``baseline`` or ``waiver``;
    every row names an owner, a reason and an expiry. A baseline row MUST be
    linked to its baseline (CHECK constraint), and an expired row suppresses
    nothing because expiry is evaluated at read time.
``licence_gate_verdicts``
    One row per gate run with the policy version in force, the verdict, the
    deterministic verdict hash and the full report text, so a decision can be
    reproduced against the policy that decided it.

Tenancy
-------
None of the three tables carries ``organisation_id``. They are children of
``collection_install`` (whose row IS org-scoped), the same aggregate-child shape
as ``collection_install_entity``. Every application read resolves the install
under the caller's organisation context first; there is no direct by-id child
read. This deliberately keeps them out of the RLS tenant census: without their
own tenant column there is no policy to bypass, because the only supported path
to them is through the scoped parent.

Cost / safety
-------------
Three new tables only; no existing table is touched, no row rewrite and no
backfill.

Downgrade
---------
Drops the three tables in reverse dependency order. **DATA LOSS** for every
baseline, waiver and verdict written after this migration.

Revision ID: 0373_licence_gate
Revises: 0372_collection_install_owner_team
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0373_licence_gate"
down_revision: str | None = "0372_collection_install_owner_team"
branch_labels = None
depends_on = None

# Role-guarded grant, same shape as 0352_baseline_privileges. __ROLE__ is a
# fixed, code-owned role name, never external input.
_GRANT_IF_ROLE_EXISTS = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '__ROLE__') THEN
        EXECUTE 'GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.__TABLE__ TO __ROLE__';
    END IF;
END $$;
"""

_APP_ROLES: tuple[str, ...] = ("farna_control_app", "farna_control_system")

# Repeated DDL literals: one definition each (Sonar S1192). Values are
# unchanged, so the emitted DDL is byte-for-byte equivalent.
_UUID_DEFAULT_SQL = "gen_random_uuid()"
_COLLECTION_INSTALL_INSTALL_ID = "collection_install.install_id"


def _grant(table: str) -> None:
    for role in _APP_ROLES:
        op.execute(_GRANT_IF_ROLE_EXISTS.replace("__ROLE__", role).replace("__TABLE__", table))


def upgrade() -> None:
    op.create_table(
        "licence_gate_baselines",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("collection_install_id", sa.Uuid(), nullable=False),
        sa.Column("accepted_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("accepted_by_identity", sa.String(length=320), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("findings_hash", sa.String(length=64), nullable=False),
        sa.Column("waiver_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_licence_gate_baselines"),
        sa.ForeignKeyConstraint(
            ["collection_install_id"],
            [_COLLECTION_INSTALL_INSTALL_ID],
            ondelete="CASCADE",
            name="fk_licence_gate_baselines_collection_install_id",
        ),
        sa.ForeignKeyConstraint(
            ["accepted_by_account_id"],
            ["accounts.id"],
            ondelete="RESTRICT",
            name="fk_licence_gate_baselines_accepted_by",
        ),
    )
    op.create_index("ix_licence_gate_baselines_collection_install_id", "licence_gate_baselines", ["collection_install_id"])
    op.create_index("ix_licence_gate_baselines_accepted_by_account_id", "licence_gate_baselines", ["accepted_by_account_id"])

    op.create_table(
        "licence_gate_waivers",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("baseline_id", sa.Uuid(), nullable=True),
        sa.Column("collection_install_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("finding_key", sa.String(length=64), nullable=False),
        sa.Column("package_name", sa.String(length=255), nullable=False),
        sa.Column("licence", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column("rule", sa.String(length=32), nullable=False),
        sa.Column("owner_account_id", sa.Uuid(), nullable=False),
        sa.Column("owner_identity", sa.String(length=320), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('baseline', 'waiver')", name="ck_licence_gate_waivers_kind"),
        sa.CheckConstraint("kind <> 'baseline' OR baseline_id IS NOT NULL", name="ck_licence_gate_waivers_baseline_linked"),
        sa.PrimaryKeyConstraint("id", name="pk_licence_gate_waivers"),
        sa.ForeignKeyConstraint(
            ["baseline_id"],
            ["licence_gate_baselines.id"],
            ondelete="CASCADE",
            name="fk_licence_gate_waivers_baseline_id",
        ),
        sa.ForeignKeyConstraint(
            ["collection_install_id"],
            [_COLLECTION_INSTALL_INSTALL_ID],
            ondelete="CASCADE",
            name="fk_licence_gate_waivers_collection_install_id",
        ),
        sa.ForeignKeyConstraint(
            ["owner_account_id"],
            ["accounts.id"],
            ondelete="RESTRICT",
            name="fk_licence_gate_waivers_owner",
        ),
    )
    op.create_index("ix_licence_gate_waivers_baseline_id", "licence_gate_waivers", ["baseline_id"])
    op.create_index("ix_licence_gate_waivers_collection_install_id", "licence_gate_waivers", ["collection_install_id"])
    op.create_index("ix_licence_gate_waivers_owner_account_id", "licence_gate_waivers", ["owner_account_id"])
    op.create_index(
        "uq_licence_gate_waivers_install_finding_kind",
        "licence_gate_waivers",
        ["collection_install_id", "finding_key", "kind"],
        unique=True,
    )

    op.create_table(
        "licence_gate_verdicts",
        sa.Column("id", sa.Uuid(), server_default=sa.text(_UUID_DEFAULT_SQL), nullable=False),
        sa.Column("collection_install_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("verdict", sa.String(length=10), nullable=False),
        sa.Column("verdict_hash", sa.String(length=64), nullable=False),
        sa.Column("blocking_count", sa.Integer(), nullable=False),
        sa.Column("waived_count", sa.Integer(), nullable=False),
        sa.Column("baseline_count", sa.Integer(), nullable=False),
        sa.Column("dependencies_count", sa.Integer(), nullable=False),
        sa.Column("output_text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("verdict IN ('pass', 'fail')", name="ck_licence_gate_verdicts_verdict"),
        sa.PrimaryKeyConstraint("id", name="pk_licence_gate_verdicts"),
        sa.ForeignKeyConstraint(
            ["collection_install_id"],
            [_COLLECTION_INSTALL_INSTALL_ID],
            ondelete="CASCADE",
            name="fk_licence_gate_verdicts_collection_install_id",
        ),
    )
    op.create_index("ix_licence_gate_verdicts_collection_install_id", "licence_gate_verdicts", ["collection_install_id"])
    op.create_index(
        "ix_licence_gate_verdicts_install_created",
        "licence_gate_verdicts",
        ["collection_install_id", "created_at"],
    )

    _grant("licence_gate_baselines")
    _grant("licence_gate_waivers")
    _grant("licence_gate_verdicts")


def downgrade() -> None:
    op.drop_table("licence_gate_verdicts")
    op.drop_table("licence_gate_waivers")
    op.drop_table("licence_gate_baselines")
