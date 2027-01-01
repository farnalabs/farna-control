"""Typed judge backend model, constraints, migration metadata and head test."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncGenerator
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.model_backend import ModelBackend
from farna.db.models.organisation import Organisation
from farna.db.models.typed_judge_backend import TypedJudgeBackend
from tests.unit.db._migration_graph import assert_single_linear_head, script_directory

_MIGRATION_PATH = Path(__file__).resolve().parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0412_typed_judge_backends.py"

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d2")
_MODEL_BACKEND_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d3")


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0412_typed_judge_backends", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _base_row(**overrides: object) -> TypedJudgeBackend:
    values: dict[str, object] = {
        "organisation_id": _ORG_ID,
        "name": f"judge-{uuid.uuid4().hex[:8]}",
        "kind": "decision_model",
        "vendor": "jev",
        "model_class": "system_one",
        "credential_secret_key": "secretref://jev-key",
        "status": "inactive",
    }
    values.update(overrides)
    return TypedJudgeBackend(**values)


@pytest_asyncio.fixture
async def maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine: AsyncEngine = create_async_engine("sqlite+aiosqlite://", echo=False)
    tables = [
        Organisation.__table__,
        Account.__table__,
        ModelBackend.__table__,
        TypedJudgeBackend.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)
    async with factory() as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Model Org", slug="judge-model-org", settings_json={}))
        session.add(Account(id=_USER_ID, email="judge-model@test", display_name="Model User", auth_provider="local"))
        session.add(
            ModelBackend(
                id=_MODEL_BACKEND_ID,
                organisation_id=_ORG_ID,
                name="Model Backend",
                display_name="Model Backend",
                provider="openai",
                model_id="gpt-4",
                credentials_ciphertext=b"encrypted",
                default_params={},
                account_id=_USER_ID,
                status="active",
            )
        )
    yield factory
    await engine.dispose()


async def _insert(maker: async_sessionmaker[AsyncSession], row: TypedJudgeBackend) -> None:
    async with maker() as session, session.begin():
        session.add(row)


@pytest.mark.asyncio
async def test_valid_decision_model_and_model_backend_rows_persist(maker: async_sessionmaker[AsyncSession]) -> None:
    decision = _base_row(name="Decision")
    model_backed = _base_row(
        name="Model Backed",
        kind="model_backend",
        vendor=None,
        model_class=None,
        model_backend_id=_MODEL_BACKEND_ID,
        credential_secret_key=None,
        cost_per_call_usd=Decimal("0.10"),
        status="active",
    )
    await _insert(maker, decision)
    await _insert(maker, model_backed)
    async with maker() as session, session.begin():
        rows = list((await session.execute(select(TypedJudgeBackend).order_by(TypedJudgeBackend.name))).scalars())
    assert [row.name for row in rows] == ["Decision", "Model Backed"]
    assert rows[0].credential_secret_key == "secretref://jev-key"
    assert rows[1].cost_per_call_usd == Decimal("0.10")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        _base_row(kind="other"),
        _base_row(status="paused"),
        _base_row(cost_per_call_usd=Decimal("-0.01")),
        _base_row(name="Wrong Vendor", vendor="other"),
        _base_row(name="Wrong Class", model_class="other"),
        _base_row(name="No Credential", credential_secret_key=None),
        _base_row(name="Blank Credential", credential_secret_key="   "),
        _base_row(name="Decision With Link", model_backend_id=_MODEL_BACKEND_ID),
        _base_row(name="MB With Class", kind="model_backend", model_class="system_one", model_backend_id=_MODEL_BACKEND_ID, credential_secret_key=None),
        _base_row(name="MB With Vendor", kind="model_backend", vendor="jev", model_class=None, model_backend_id=_MODEL_BACKEND_ID, credential_secret_key=None),
        _base_row(name="MB With Credential", kind="model_backend", vendor=None, model_class=None, model_backend_id=_MODEL_BACKEND_ID),
        _base_row(name="MB Without Link", kind="model_backend", vendor=None, model_class=None, credential_secret_key=None),
    ],
    ids=[
        "bad-kind",
        "bad-status",
        "negative-cost",
        "wrong-vendor",
        "wrong-model-class",
        "missing-credential",
        "blank-credential",
        "decision-with-link",
        "model-backend-with-model-class",
        "model-backend-with-vendor",
        "model-backend-with-credential",
        "model-backend-without-link",
    ],
)
async def test_check_constraints_reject_invalid_rows(
    maker: async_sessionmaker[AsyncSession],
    row: TypedJudgeBackend,
) -> None:
    with pytest.raises(IntegrityError):
        await _insert(maker, row)


@pytest.mark.asyncio
async def test_duplicate_org_name_is_rejected(maker: async_sessionmaker[AsyncSession]) -> None:
    await _insert(maker, _base_row(name="Duplicate"))
    with pytest.raises(IntegrityError):
        await _insert(maker, _base_row(name="Duplicate"))


@pytest.mark.asyncio
async def test_only_one_active_decision_model_per_org_vendor_model_class(maker: async_sessionmaker[AsyncSession]) -> None:
    """The partial unique index permits only one active decision_model row."""
    await _insert(maker, _base_row(name="Active Decision", status="active"))
    await _insert(maker, _base_row(name="Inactive One", status="inactive"))
    await _insert(maker, _base_row(name="Inactive Two", status="inactive"))
    await _insert(
        maker,
        _base_row(
            name="Active Model One",
            kind="model_backend",
            vendor=None,
            model_class=None,
            model_backend_id=_MODEL_BACKEND_ID,
            credential_secret_key=None,
            status="active",
        ),
    )
    await _insert(
        maker,
        _base_row(
            name="Active Model Two",
            kind="model_backend",
            vendor=None,
            model_class=None,
            model_backend_id=_MODEL_BACKEND_ID,
            credential_secret_key=None,
            status="active",
        ),
    )
    other_org_id = uuid.UUID("00000000-0000-0000-0000-0000000000d4")
    async with maker() as session, session.begin():
        session.add(Organisation(id=other_org_id, name="Other Model Org", slug="judge-model-org-other", settings_json={}))
        session.add(_base_row(name="Other Org Active", organisation_id=other_org_id, status="active"))

    with pytest.raises(IntegrityError):
        await _insert(maker, _base_row(name="Second Active Decision", status="active"))


def test_one_active_decision_model_partial_unique_index_is_declared() -> None:
    indexes = {index.name: index for index in TypedJudgeBackend.__table__.indexes}
    index = indexes.get("uq_typed_judge_backends_one_active_decision_model")
    assert index is not None
    assert index.unique is True
    assert [column.name for column in index.columns] == ["organisation_id", "vendor", "model_class"]
    assert str(index.dialect_options["postgresql"]["where"]) == "kind = 'decision_model' AND status = 'active'"
    assert str(index.dialect_options["sqlite"]["where"]) == "kind = 'decision_model' AND status = 'active'"


def test_model_registered_and_constraint_names_present() -> None:
    import farna.db.models as models

    assert Base.metadata.tables["typed_judge_backends"] is TypedJudgeBackend.__table__
    assert models.TypedJudgeBackend is TypedJudgeBackend
    assert "TypedJudgeBackend" in models.__all__
    constraints = {constraint.name for constraint in TypedJudgeBackend.__table__.constraints}
    assert "ck_typed_judge_backends_kind" in constraints
    assert "ck_typed_judge_backends_decision_model" in constraints
    assert "ck_typed_judge_backends_model_backend" in constraints
    assert "ck_typed_judge_backends_status" in constraints
    assert "ck_typed_judge_backends_cost" in constraints
    assert "uq_typed_judge_backends_org_name" in constraints
    assert "fk_typed_judge_backends_model_backend" in constraints


def test_migration_metadata_constraints_and_rls() -> None:
    module = _load_migration()
    assert module.revision == "0412_typed_judge_backends"
    assert module.down_revision == "0411_account_sso_provider_key"
    source = _MIGRATION_PATH.read_text(encoding="utf-8")
    assert "fk_typed_judge_backends_model_backend" in source
    assert "uq_typed_judge_backends_org_name" in source
    assert "uq_typed_judge_backends_one_active_decision_model" in source
    assert "kind = 'decision_model' AND status = 'active'" in source
    assert "op.drop_index" in source
    assert "ck_typed_judge_backends_kind" in source
    assert "ck_typed_judge_backends_decision_model" in source
    assert "ck_typed_judge_backends_model_backend" in source
    assert "ck_typed_judge_backends_status" in source
    assert "ck_typed_judge_backends_cost" in source
    assert "btrim(credential_secret_key)" in source
    assert "ENABLE ROW LEVEL SECURITY" in source
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "CREATE POLICY rls_org_isolation" in source
    assert "farna_control_app" in source
    assert "farna_control_system" in source
    assert "farna_control_migrate" in source


def test_migration_keeps_a_single_linear_head() -> None:
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
    assert assert_single_linear_head(script_directory()) == "0420_definition_workspace_scope"
