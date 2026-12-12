"""Migration compatibility gate: thin CLI over the shipped classifier core.

This script keeps the command line, exit codes and ``--self-test`` exactly as
before; the classification itself now lives in
:mod:`farna.migration_gate` (FAR-3138), which the installed release ships. Only
the CLI, the self-test cases and the printing stay here.

Usage::

    python scripts/migration_gate.py                 # base=last release tag, head=HEAD
    python scripts/migration_gate.py --base v0.3.328 --head v0.3.329
    python scripts/migration_gate.py --self-test

Exit codes: 0 pass, 1 violation, 2 usage/environment error.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

# Run as a bare script (`python scripts/migration_gate.py`) the package is not
# on sys.path; add the repository's backend/src so the shipped core is found
# without requiring an editable install. Under `uv run --project backend` the
# package is already importable and this insert is a no-op.
_SRC = Path(__file__).resolve().parent.parent / "backend" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from farna.migration_gate import (
    GateError,
    Violation,
    added_migration_files,
    classify_file,
    materialise_from_ref,
    resolve_base_ref,
    verify_ref,
)

__all__ = [
    "GateError",
    "Violation",
    "added_migration_files",
    "classify_file",
    "main",
    "materialise_from_ref",
    "resolve_base_ref",
    "run_self_test",
    "verify_ref",
]


_SELF_TEST_CASES: dict[str, tuple[bool, str, str]] = {
    # name: (should_pass, filename, source)
    "additive": (
        True,
        "0351_additive.py",
        """
from __future__ import annotations

import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column("t", sa.Column("added", sa.String(length=10), nullable=True))
    op.create_table("new_table", sa.Column("id", sa.Uuid(), nullable=False))
    op.create_index("ix_new_table_id", "new_table", ["id"])
    op.create_index("ix_t_added", "t", ["added"], postgresql_concurrently=True)
    op.create_check_constraint("ck_t_added", "t", "added IS NOT NULL", postgresql_not_valid=True)
    op.execute("UPDATE t SET added = 'x' WHERE added IS NULL")  # migration-gate: data-only
    # migration-gate: additive-sql
    op.execute("ALTER TABLE t VALIDATE CONSTRAINT ck_t_added")
""",
    ),
    "rename": (
        False,
        "0351_rename.py",
        """
from alembic import op


def upgrade() -> None:
    op.alter_column("t", "old", new_column_name="new")
""",
    ),
    "drop": (
        False,
        "0351_drop.py",
        """
from alembic import op


def upgrade() -> None:
    op.drop_column("t", "obsolete")
""",
    ),
    "unannotated": (
        False,
        "0351_unannotated.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("CREATE TABLE surprise (id integer)")
""",
    ),
    "misdeclared": (
        False,
        "0351_misdeclared.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("DROP INDEX ix_old")  # migration-gate: data-only
""",
    ),
    "data_only_trailing_ddl": (
        False,
        "0351_data_only_trailing_ddl.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("UPDATE t SET x = 1 WHERE x IS NULL; DROP TABLE t")  # migration-gate: data-only
""",
    ),
    "data_only_batched_dml": (
        True,
        "0351_data_only_batched_dml.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("UPDATE t SET x = 1 WHERE x IS NULL; UPDATE t SET y = 2 WHERE y IS NULL")  # migration-gate: data-only
""",
    ),
    "create_or_replace": (
        False,
        "0351_create_or_replace.py",
        """
from alembic import op


def upgrade() -> None:
    op.execute("CREATE OR REPLACE VIEW v AS SELECT 1")  # migration-gate: additive-sql
""",
    ),
    "cast_literal_default": (
        True,
        "0351_cast_literal_default.py",
        """
import sqlalchemy as sa
from alembic import op


def upgrade() -> None:
    op.add_column("t", sa.Column("settings", sa.Text(), nullable=True, server_default=sa.text("'{}'::jsonb")))
    op.add_column("t", sa.Column("counter", sa.Text(), nullable=True, server_default=sa.text("0::bigint")))
""",
    ),
}


def run_self_test() -> int:
    """Prove the gate rejects contraction and passes an additive migration."""
    failures = 0
    with tempfile.TemporaryDirectory(prefix="migration-gate-selftest-") as tmp:
        for name, (should_pass, filename, source) in _SELF_TEST_CASES.items():
            path = Path(tmp) / filename
            path.write_text(source, encoding="utf-8")
            violations = classify_file(path)
            passed = not violations
            status = "PASS" if passed == should_pass else "FAIL"
            if passed != should_pass:
                failures += 1
            print(f"  [{status}] {name}: expected {'pass' if should_pass else 'reject'}, got {'pass' if passed else 'reject'}")
            if passed != should_pass:
                for violation in violations:
                    print(violation.render())
    if failures:
        print(f"Migration gate self-test FAILED: {failures} case(s) misclassified", file=sys.stderr)
        return 1
    print(f"Migration gate self-test PASSED: {len(_SELF_TEST_CASES)} case(s) classified as expected")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reject non-expand-only migrations introduced in the release window.")
    parser.add_argument("--base", help="base ref; defaults to the last published bundle release tag reachable from --head")
    parser.add_argument("--head", default="HEAD", help="head ref (default: HEAD)")
    parser.add_argument("--self-test", action="store_true", help="prove the classifier discriminates; no git, no database")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    try:
        head_sha = verify_ref(args.head)
        base = args.base or resolve_base_ref(args.head)
        verify_ref(base)
        added = added_migration_files(base, head_sha)
    except GateError as exc:
        print(f"migration-gate: {exc}", file=sys.stderr)
        return 2

    print("Migration compatibility gate (expand-only in the deploy window)")
    print(f"  base: {base}")
    print(f"  head: {args.head} ({head_sha[:12]})")

    if not added:
        print("  added migrations: none")
        print("PASS: no migration files introduced in this window.")
        return 0

    print(f"  added migrations: {len(added)}")
    for relative_path in added:
        print(f"    - {relative_path}")

    violations: list[Violation] = []
    try:
        with tempfile.TemporaryDirectory(prefix="migration-gate-") as tmp:
            for relative_path in added:
                staged = materialise_from_ref(head_sha, relative_path, Path(tmp) / Path(relative_path).name)
                violations.extend(classify_file(staged))
    except GateError as exc:
        print(f"migration-gate: {exc}", file=sys.stderr)
        return 2

    if violations:
        sys.stdout.flush()
        print(f"FAIL: {len(violations)} migration-gate violation(s):", file=sys.stderr)
        for violation in violations:
            print(violation.render(), file=sys.stderr)
        print("Pre-deploy migrations may only expand. Contraction belongs to a later release behind a declared upgrade stop.", file=sys.stderr)
        return 1

    print("PASS: every added migration is expand-only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
