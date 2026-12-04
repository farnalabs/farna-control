"""FAR-2971 - allow an ``eval`` library primitive so a collection can pin it.

The catalogue positions evals as gates, but before this migration no collection
could pin an eval: ``ck_library_primitives_type`` enumerated nine primitive
types and ``eval`` was not one of them, so an eval could not even exist as a
library primitive. This widens that CHECK constraint to admit ``eval``.

The vocabulary is defined here (not imported from application code) because a
shipped migration must keep working after the application constants move. The
install/upgrade paths validate the same set against
``farna.db.models.eval.EVAL_TYPE_VALUES`` (the eval *types*, a different
vocabulary), while this constraint governs the primitive *type*.

Only ``ck_library_primitives_type`` enumerates ``primitive_type`` - the only
CHECK on that column in the baseline (0350) - so it is the one constraint this
migration widens. No other constraint enumerates the primitive type.

Cost / safety
-------------
Drop-and-recreate a CHECK constraint. On PostgreSQL a CHECK is validated
against existing rows on creation, but every existing row already satisfies the
widened predicate (the vocabulary only grew), and validating a small, indexed
catalogue table is cheap. No column, no row rewrite, no backfill.

Downgrade
---------
Restores the previous nine-value predicate. **REFUSES** (as any CHECK
re-validation does) if an ``eval`` primitive row was written after this
migration - delete those rows before downgrading.

Revision ID: 0375_eval_collection_pins
Revises: 0374_continuous_improvement
Create Date: 2026-12-04
"""

from __future__ import annotations

from alembic import op

revision: str = "0375_eval_collection_pins"
down_revision: str | None = "0374_continuous_improvement"
branch_labels = None
depends_on = None

_CHECK_CONSTRAINT_NAME = "ck_library_primitives_type"
_TABLE_NAME = "library_primitives"

# The nine primitive types shipped by 0350_baseline_schema (pre-FAR-2971).
PREVIOUS_TYPE_CHECK = "primitive_type IN ('schema', 'workflow', 'agent', 'integration', 'test_fixture', 'pipeline_template', 'composite', 'lifecycle_map', 'library_collection')"

# FAR-2971: adds ``eval`` so a collection can pin a real eval definition.
WIDENED_TYPE_CHECK = "primitive_type IN ('schema', 'workflow', 'agent', 'integration', 'test_fixture', 'pipeline_template', 'composite', 'lifecycle_map', 'library_collection', 'eval')"


def _replace_type_check(predicate: str) -> None:
    op.drop_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, type_="check")
    op.create_check_constraint(_CHECK_CONSTRAINT_NAME, _TABLE_NAME, predicate)


def upgrade() -> None:
    _replace_type_check(WIDENED_TYPE_CHECK)


def downgrade() -> None:
    _replace_type_check(PREVIOUS_TYPE_CHECK)
