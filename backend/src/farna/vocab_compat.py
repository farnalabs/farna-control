"""R1 Eval -> Check storage-vocabulary compatibility (ADR 075).

Migration ``0386_eval_to_check_rename`` is expand-only. The legacy CHECK
constraints therefore remain in force on three shared columns for the R1
release, and legacy rows / legacy app instances continue to use the legacy
spellings:

* ``runs.status`` / ``run_daily_facts.status``: ``eval_failed`` (not
  ``check_failed``);
* ``library_primitives.primitive_type``: ``eval`` (not ``check``);
* ``evidence.producer_type``: ``eval`` (not ``check``), with the legacy key
  prefix ``eval_`` and legacy subject token ``eval``.

The application continues to work in the final Check vocabulary (logical
vocabulary). This module is the single boundary that translates between the
logical Check vocabulary and the legacy storage vocabulary:

* ORM columns use the TypeDecorator classes below, so writes bind the legacy
  value and reads surface the logical Check value (comparisons, ``IN`` clauses
  and result loading all go through the column type);
* raw SQL callers translate bound status parameters through
  :func:`to_storage_status` / :func:`to_storage_statuses`, build status SQL
  lists with :func:`storage_status_sql_in_list` (or use
  :data:`STORAGE_TERMINAL_STATUS_SQL`), and translate raw status reads back
  through :func:`from_storage_status`.

The mapping is intentionally idempotent in both directions: a row that
already carries a logical value (or an old app's legacy value) is readable, so
old and new app shapes coexist during a rolling deploy. The later R2 contract
release drops this shim along with the legacy constraints.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import String, Text
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from farna.lifecycle import STATUS_CHECK_FAILED, TERMINAL_STATUSES

# ---------------------------------------------------------------------------
# Run status vocabulary
# ---------------------------------------------------------------------------
LOGICAL_CHECK_FAILED_STATUS: str = STATUS_CHECK_FAILED
LEGACY_CHECK_FAILED_STATUS: str = "eval_failed"

_STATUS_TO_STORAGE: dict[str, str] = {LOGICAL_CHECK_FAILED_STATUS: LEGACY_CHECK_FAILED_STATUS}
_STATUS_FROM_STORAGE: dict[str, str] = {LEGACY_CHECK_FAILED_STATUS: LOGICAL_CHECK_FAILED_STATUS}


def to_storage_status(status: str | None) -> str | None:
    """Translate a logical run status to the stored R1 status (or pass through)."""
    if status is None:
        return None
    return _STATUS_TO_STORAGE.get(status, status)


def from_storage_status(status: str | None) -> str | None:
    """Translate a stored R1 run status back to the logical Check status."""
    if status is None:
        return None
    return _STATUS_FROM_STORAGE.get(status, status)


def to_storage_statuses(statuses: Iterable[str]) -> tuple[str, ...]:
    """Translate an iterable of logical statuses into a sorted, deduped storage tuple."""
    return tuple(sorted({str(to_storage_status(status)) for status in statuses}))


def storage_status_sql_in_list(statuses: Iterable[str]) -> str:
    """Render logical *statuses* as a SQL ``IN`` body using the stored spellings."""
    return ", ".join(f"'{status}'" for status in to_storage_statuses(statuses))


#: The terminal vocabulary as a SQL ``IN`` body for raw-SQL writers/indexes,
#: translated to the R1 stored status spelling.
STORAGE_TERMINAL_STATUS_SQL: str = storage_status_sql_in_list(TERMINAL_STATUSES)

# ---------------------------------------------------------------------------
# Check-token vocabulary (library primitive type / evidence producer, subject)
# ---------------------------------------------------------------------------
_LOGICAL_CHECK_TOKEN: str = "check"
_LEGACY_CHECK_TOKEN: str = "eval"

_TOKEN_TO_STORAGE: dict[str, str] = {_LOGICAL_CHECK_TOKEN: _LEGACY_CHECK_TOKEN}
_TOKEN_FROM_STORAGE: dict[str, str] = {_LEGACY_CHECK_TOKEN: _LOGICAL_CHECK_TOKEN}


def to_storage_check_token(value: str | None) -> str | None:
    """Translate a logical ``check`` token to the stored legacy ``eval`` token."""
    if value is None:
        return None
    return _TOKEN_TO_STORAGE.get(value, value)


def from_storage_check_token(value: str | None) -> str | None:
    """Translate a stored legacy ``eval`` token back to the logical ``check`` token."""
    if value is None:
        return None
    return _TOKEN_FROM_STORAGE.get(value, value)


# ---------------------------------------------------------------------------
# Evidence key prefix vocabulary
# ---------------------------------------------------------------------------
LOGICAL_EVIDENCE_KEY_PREFIX: str = "check_"
LEGACY_EVIDENCE_KEY_PREFIX: str = "eval_"


def to_storage_evidence_key(key: str | None) -> str | None:
    """Translate a logical ``check_``-prefixed evidence key to stored ``eval_``."""
    if key is None:
        return None
    if key.startswith(LOGICAL_EVIDENCE_KEY_PREFIX):
        return LEGACY_EVIDENCE_KEY_PREFIX + key[len(LOGICAL_EVIDENCE_KEY_PREFIX) :]
    return key


def from_storage_evidence_key(key: str | None) -> str | None:
    """Translate a stored legacy ``eval_``-prefixed evidence key to logical ``check_``."""
    if key is None:
        return None
    if key.startswith(LEGACY_EVIDENCE_KEY_PREFIX):
        return LOGICAL_EVIDENCE_KEY_PREFIX + key[len(LEGACY_EVIDENCE_KEY_PREFIX) :]
    return key


# ---------------------------------------------------------------------------
# SQLAlchemy TypeDecorators
# ---------------------------------------------------------------------------
class _VocabularyAliasType(TypeDecorator[str]):
    """Base TypeDecorator translating logical -> storage on bind and back on read."""

    impl = String
    cache_ok = True
    _to_storage_fn: Any = None
    _from_storage_fn: Any = None

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        return self._to_storage_fn(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        return self._from_storage_fn(value)


class StorageStatusType(_VocabularyAliasType):
    """Run status column: logical ``check_failed`` <-> stored ``eval_failed``."""

    cache_ok = True
    _to_storage_fn = staticmethod(to_storage_status)
    _from_storage_fn = staticmethod(from_storage_status)


class StorageCheckTokenType(_VocabularyAliasType):
    """Check-token column: logical ``check`` <-> stored ``eval``."""

    cache_ok = True
    _to_storage_fn = staticmethod(to_storage_check_token)
    _from_storage_fn = staticmethod(from_storage_check_token)


class StorageEvidenceProducerType(StorageCheckTokenType):
    """Evidence producer_type: logical ``check`` <-> stored ``eval``."""

    cache_ok = True
    impl = Text


class StorageEvidenceSubjectType(StorageCheckTokenType):
    """Evidence subject_type: logical ``check`` <-> stored ``eval``."""

    cache_ok = True
    impl = Text


class StorageEvidenceKeyType(_VocabularyAliasType):
    """Evidence key: logical ``check_`` prefix <-> stored ``eval_`` prefix."""

    cache_ok = True
    impl = Text
    _to_storage_fn = staticmethod(to_storage_evidence_key)
    _from_storage_fn = staticmethod(from_storage_evidence_key)
