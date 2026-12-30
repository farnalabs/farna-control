"""Widen ``ck_checks_type`` to admit the ``diff_policy`` check type.

``diff_policy`` is a deterministic path policy over the platform-resolved
changed set. The ``checks.check_type`` CHECK constraint enumerated six values;
this migration rebuilds it to include ``diff_policy``.

The vocabulary is defined here (not imported from application code) because a
shipped migration must keep working after the application constants move.

Cost / safety
-------------
Drop-and-recreate a CHECK constraint. Every existing row already satisfies the
widened predicate (the vocabulary only grew), so validation is cheap. No
column, no row rewrite, no backfill.

Downgrade
---------
Restores the previous six-value predicate. Refuses if a ``diff_policy`` check
row exists (CHECK re-validation fails) — delete those rows before downgrading.

Revision ID: 0413_check_type_diff_policy
Revises: 0412_scim_oauth_clients
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0413_check_type_diff_policy"
down_revision: str | None = "0412_scim_oauth_clients"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_CONSTRAINT_NAME = "ck_checks_type"
_TABLE_NAME = "checks"

PREVIOUS_TYPE_CHECK = "check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set')"

WIDENED_TYPE_CHECK = "check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set', 'diff_policy')"


def _replace_type_check(predicate: str) -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")  # migration-gate: expand-check
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, predicate, postgresql_not_valid=True)
    op.execute("ALTER TABLE public.checks VALIDATE CONSTRAINT ck_checks_type")  # migration-gate: additive-sql


def upgrade() -> None:
    _replace_type_check(WIDENED_TYPE_CHECK)


def downgrade() -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, PREVIOUS_TYPE_CHECK)
