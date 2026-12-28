"""R1 Eval -> Check vocabulary compatibility boundary (ADR 075).

Migration 0386 is expand-only, so the legacy CHECK constraints and stored
spellings remain in R1. These tests pin the central translation helper and the
ORM TypeDecorators that keep the logical Check vocabulary at the application
boundary while storing the legacy vocabulary.
"""

from __future__ import annotations

import pytest
from sqlalchemy import Column, Integer, create_engine, select, text
from sqlalchemy.orm import Session, declarative_base

from farna import vocab_compat as vc


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("check_failed", "eval_failed"),
        ("eval_failed", "eval_failed"),
        ("failed", "failed"),
    ],
)
def test_to_storage_status(value: str | None, expected: str | None) -> None:
    assert vc.to_storage_status(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("eval_failed", "check_failed"),
        ("check_failed", "check_failed"),
        ("failed", "failed"),
    ],
)
def test_from_storage_status(value: str | None, expected: str | None) -> None:
    assert vc.from_storage_status(value) == expected


def test_storage_statuses_are_sorted_deduped_and_translated() -> None:
    assert vc.to_storage_statuses(["failed", "check_failed", "eval_failed", "failed"]) == (
        "eval_failed",
        "failed",
    )


def test_storage_terminal_status_sql_uses_legacy_storage_spelling() -> None:
    assert "'eval_failed'" in vc.STORAGE_TERMINAL_STATUS_SQL
    assert "'check_failed'" not in vc.STORAGE_TERMINAL_STATUS_SQL


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("check", "eval"),
        ("eval", "eval"),
        ("run", "run"),
    ],
)
def test_to_storage_check_token(value: str | None, expected: str | None) -> None:
    assert vc.to_storage_check_token(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("eval", "check"),
        ("check", "check"),
        ("run", "run"),
    ],
)
def test_from_storage_check_token(value: str | None, expected: str | None) -> None:
    assert vc.from_storage_check_token(value) == expected


@pytest.mark.parametrize(
    ("logical", "stored"),
    [
        ("check_guardrail_123", "eval_guardrail_123"),
        ("check_", "eval_"),
        ("check_failed", "eval_failed"),
        ("node_has_work", "node_has_work"),
    ],
)
def test_evidence_key_prefix_translates_at_the_boundary(logical: str, stored: str) -> None:
    assert vc.to_storage_evidence_key(logical) == stored
    assert vc.to_storage_evidence_key(None) is None


def test_evidence_key_storage_reads_map_back_to_logical_prefix() -> None:
    assert vc.from_storage_evidence_key("eval_guardrail_123") == "check_guardrail_123"
    assert vc.from_storage_evidence_key("check_guardrail_123") == "check_guardrail_123"
    assert vc.from_storage_evidence_key("node_has_work") == "node_has_work"
    assert vc.from_storage_evidence_key(None) is None


class _CompatRow(declarative_base()):  # type: ignore[misc, valid-type]
    __tablename__ = "vocab_compat_rows"

    id = Column(Integer, primary_key=True)
    status = Column(vc.StorageStatusType(30), nullable=False)
    token = Column(vc.StorageCheckTokenType(20), nullable=False)
    key = Column(vc.StorageEvidenceKeyType(), nullable=False)


def test_type_decorators_store_legacy_and_read_logical_through_sqlite() -> None:
    engine = create_engine("sqlite://")
    _CompatRow.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            row = _CompatRow(status="check_failed", token="check", key="check_guardrail_abc")
            session.add(row)
            session.commit()

            stored = session.execute(text("SELECT status, token, key FROM vocab_compat_rows")).one()
            assert tuple(stored) == ("eval_failed", "eval", "eval_guardrail_abc")

            loaded = session.execute(
                select(_CompatRow).where(
                    _CompatRow.status == "check_failed",
                    _CompatRow.token == "check",
                    _CompatRow.key == "check_guardrail_abc",
                )
            ).scalar_one()
            assert loaded.status == "check_failed"
            assert loaded.token == "check"
            assert loaded.key == "check_guardrail_abc"

            prefix_match = session.execute(select(_CompatRow).where(_CompatRow.key.like("check_guardrail_%"))).scalar_one()
            assert prefix_match.id == row.id
    finally:
        engine.dispose()


def test_type_decorator_none_passthrough_and_evidence_specialisations() -> None:
    assert vc.StorageStatusType().process_bind_param(None, None) is None
    assert vc.StorageStatusType().process_result_value(None, None) is None
    assert vc.StorageStatusType().process_bind_param("check_failed", None) == "eval_failed"
    assert vc.StorageStatusType().process_result_value("eval_failed", None) == "check_failed"
    assert vc.StorageEvidenceProducerType().process_bind_param("check", None) == "eval"
    assert vc.StorageEvidenceProducerType().process_result_value("eval", None) == "check"
    assert vc.StorageEvidenceSubjectType().process_bind_param("check", None) == "eval"
    assert vc.StorageEvidenceSubjectType().process_result_value("eval", None) == "check"
    assert vc.StorageEvidenceKeyType().process_result_value(None, None) is None
