"""Clean Python fixture: every string literal is unique or defined once."""

MIGRATIONS_REL_PREFIX = "backend/src/farna/db/migrations/versions/"
DIFF_FILTER_ACMR = "--diff-filter=ACMR"


def _diff_args(range_spec: str) -> list[str]:
    return ["git", "diff", "--name-only", DIFF_FILTER_ACMR, range_spec]


def _cached_args() -> list[str]:
    return ["git", "diff", "--cached", "--name-only", DIFF_FILTER_ACMR]


def _rev_parse_args() -> list[str]:
    return ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"]


def _is_migration(name: str) -> bool:
    return name.startswith(MIGRATIONS_REL_PREFIX) and name.endswith(".py")
