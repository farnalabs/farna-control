"""ORM metadata unit tests for Check, PolicyGate, PolicyGateDecision (FAR-1060).

Covers criteria 14, 17, 15a (unit half), plus UniqueConstraint assertions.
No database, no Docker -- inspects ORM __table_args__ only.
"""

import re

from sqlalchemy import CheckConstraint, Integer, UniqueConstraint

from farna.db.models.check import _VALID_CHECK_TYPES, Check
from farna.db.models.policy_gate import PolicyGate
from farna.db.models.policy_gate_decision import PolicyGateDecision

# -----------------------------------------------------------------------
# C14: version columns exist as Integer, not nullable, with server default "1"
# -----------------------------------------------------------------------


class TestC14VersionColumns:
    """Both Check.version and PolicyGate.version are Integer, not nullable,
    with a server default of '1'."""

    def test_check_version_is_integer_not_nullable(self) -> None:
        col = Check.__table__.c["version"]
        assert isinstance(col.type, Integer)
        assert col.nullable is False

    def test_check_version_server_default(self) -> None:
        col = Check.__table__.c["version"]
        assert col.server_default is not None
        assert "1" in str(col.server_default.arg)

    def test_policy_gate_version_is_integer_not_nullable(self) -> None:
        col = PolicyGate.__table__.c["version"]
        assert isinstance(col.type, Integer)
        assert col.nullable is False

    def test_policy_gate_version_server_default(self) -> None:
        col = PolicyGate.__table__.c["version"]
        assert col.server_default is not None
        assert "1" in str(col.server_default.arg)


# -----------------------------------------------------------------------
# C15a (unit half): pre_version_raw exists and is nullable
# -----------------------------------------------------------------------


class TestC15aPreVersionRaw:
    """pre_version_raw is nullable JSONB on both Check and PolicyGate."""

    def test_check_pre_version_raw_nullable(self) -> None:
        col = Check.__table__.c["pre_version_raw"]
        assert col.nullable is True

    def test_policy_gate_pre_version_raw_nullable(self) -> None:
        col = PolicyGate.__table__.c["pre_version_raw"]
        assert col.nullable is True

    def test_check_pre_version_raw_has_no_default(self) -> None:
        """The column has no server default, so INSERT without it yields NULL."""
        col = Check.__table__.c["pre_version_raw"]
        assert col.server_default is None

    def test_policy_gate_pre_version_raw_has_no_default(self) -> None:
        col = PolicyGate.__table__.c["pre_version_raw"]
        assert col.server_default is None


# -----------------------------------------------------------------------
# C17: check_type CHECK constraints carry identical vocabulary and order
# -----------------------------------------------------------------------


def _extract_check_vocabulary(sqltext: str) -> tuple[str, ...]:
    """Extract the IN-list values from a CHECK constraint like
    ``check_type IN ('model_judge', 'regex', ...)``."""
    match = re.search(r"IN\s*\(([^)]+)\)", sqltext)
    if match is None:
        msg = f"Could not extract IN-list from: {sqltext}"
        raise ValueError(msg)
    raw = match.group(1)
    values = [v.strip().strip("'") for v in raw.split(",")]
    return tuple(values)


def _find_check_constraint(table_args: tuple, substring: str) -> CheckConstraint:
    """Find a CheckConstraint whose sqltext contains *substring*."""
    for arg in table_args:
        if isinstance(arg, CheckConstraint) and substring in str(arg.sqltext):
            return arg
    msg = f"No CheckConstraint containing '{substring}' in {table_args}"
    raise AssertionError(msg)


class TestC17CheckConstraintVocabulary:
    """The live ``Check`` check_type CHECK carries the centralised vocabulary.

    The legacy ``CheckDefinition`` ORM entity was deleted (FAR-1961); its
    cross-model vocabulary comparison no longer has a model side. The live
    table's constraint is still pinned against the single source of truth
    below.
    """

    def test_vocabulary_matches_centralised_constant(self) -> None:
        """The centralised _VALID_CHECK_TYPES tuple is the source of truth.
        A value added to one constraint but not the other fails the test above.
        This test asserts the Check constraint matches the constant."""
        check_ck = _find_check_constraint(Check.__table_args__, "check_type IN")
        vocab = _extract_check_vocabulary(str(check_ck.sqltext))
        assert vocab == _VALID_CHECK_TYPES


# -----------------------------------------------------------------------
# UniqueConstraint: each table carries UniqueConstraint("id", "organisation_id")
# -----------------------------------------------------------------------


class TestUniqueConstraints:
    """Every new table must carry UniqueConstraint("id", "organisation_id")."""

    @staticmethod
    def _has_uq(table_args: tuple, col1: str, col2: str) -> bool:
        for arg in table_args:
            if isinstance(arg, UniqueConstraint):
                col_names = tuple(c.name for c in arg.columns)
                if col1 in col_names and col2 in col_names:
                    return True
        return False

    def test_check_has_unique_id_org(self) -> None:
        assert self._has_uq(Check.__table_args__, "id", "organisation_id")

    def test_policy_gate_has_unique_id_org(self) -> None:
        assert self._has_uq(PolicyGate.__table_args__, "id", "organisation_id")

    def test_policy_gate_decision_has_unique_id_org(self) -> None:
        assert self._has_uq(PolicyGateDecision.__table_args__, "id", "organisation_id")
