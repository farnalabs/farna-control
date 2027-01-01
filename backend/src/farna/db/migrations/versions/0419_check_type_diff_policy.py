"""Widen ck_checks_type for diff_policy."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0419_check_type_diff_policy"
down_revision: str | None = "0418_guardrail_evasion_measurements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_CONSTRAINT_NAME = "ck_checks_type"
_TABLE_NAME = "checks"

PREVIOUS_TYPE_CHECK = "check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set')"

WIDENED_TYPE_CHECK = "check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set', 'diff_policy')"


def _replace_type_check(predicate: str) -> None:
    # migration-gate: expand-check previous="check_type IN ('model_judge', 'regex', 'json_schema', 'custom_function', 'guardrail', 'human_set')"
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, predicate, postgresql_not_valid=True)
    op.execute("ALTER TABLE checks VALIDATE CONSTRAINT ck_checks_type")  # migration-gate: additive-sql


def upgrade() -> None:
    _replace_type_check(WIDENED_TYPE_CHECK)


def downgrade() -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, PREVIOUS_TYPE_CHECK)
