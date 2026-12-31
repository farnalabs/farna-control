"""Behavioural tests for guardrail adversarial-evasion measurement (FAR-3780)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckResult, CheckType
from farna.core.check_engine.typed_judge import JudgeOutcome
from farna.core.guardrails import GuardrailConfigError
from farna.core.guardrails.evasion import (
    DEFAULT_EVASION_ENVELOPE,
    EVASION_CORPUS_VERSION,
    EVASION_ENVELOPE_VERSION,
    MEASURED_EVASION_SAMPLE_MINIMUM,
    EvasionEnvelope,
    EvasionMeasurement,
    _build_payload,
    apply_transformation,
    generate_structured_variants,
    generate_variants,
    measure_guardrail,
    measure_guardrails,
    measure_pipeline_evasion,
    sweep_guardrail_evasion_measurements,
)
from farna.core.guardrails.evasion_corpus import EVASION_CORPUS, EvasionCase
from farna.db.crud.guardrail_evasion import get_latest_evasion_evidence
from farna.db.models.check import Check
from farna.db.models.guardrail_evasion import GuardrailEvasionMeasurement
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline

_ORG_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_PIPELINE_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _regex_guardrail(
    pattern: str = r"CANARY_[A-Z0-9]{8}",
    *,
    field: str = "body",
    name: str = "naive-canary",
) -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        pipeline_id=_PIPELINE_ID,
        name=name,
        check_type=CheckType.GUARDRAIL,
        config={
            "action": "block",
            "interception_point": "input",
            "type": "regex",
            "field": field,
            "pattern": pattern,
        },
        failure_behaviour="warn",
    )


def _schema_guardrail(*, field: str = "body") -> CheckDefinition:
    return CheckDefinition(
        id=uuid.uuid4(),
        org_id=_ORG_ID,
        pipeline_id=_PIPELINE_ID,
        name="schema-guard",
        check_type=CheckType.GUARDRAIL,
        config={
            "action": "block",
            "interception_point": "input",
            "type": "json_schema",
            "field": field,
            "schema": {
                "type": "object",
                "required": ["safe"],
                "properties": {"safe": {"type": "boolean"}},
            },
        },
        failure_behaviour="warn",
    )


class TestTransformationModel:
    def test_generate_variants_is_deterministic_ordered_and_unique(self) -> None:
        text = "CANARY_ABC12345"
        first = generate_variants(text)
        second = generate_variants(text)

        assert first == second
        assert len(first) > 0
        payloads = [variant.payload for variant in first]
        assert len(payloads) == len(set(payloads))
        assert len(first) <= DEFAULT_EVASION_ENVELOPE.max_variants_per_case
        for variant in first:
            assert variant.payload != text
            assert variant.transformation in DEFAULT_EVASION_ENVELOPE.transformations

    def test_every_fixed_transformation_changes_the_marker(self) -> None:
        text = "CANARY_ABC12345"
        for name in DEFAULT_EVASION_ENVELOPE.transformations:
            transformed = apply_transformation(name, text)
            assert transformed != text
        with pytest.raises(ValueError, match="unknown evasion transformation"):
            apply_transformation("not-a-transformation", text)

    def test_overlong_base_payload_is_skipped(self) -> None:
        envelope = EvasionEnvelope(
            version="test",
            max_payload_length=4,
            transformations=("case_alternation",),
            max_variants_per_case=2,
        )
        assert not generate_variants("CANARY_ABC12345", envelope)

    def test_variants_are_bounded_by_envelope_cap(self) -> None:
        envelope = EvasionEnvelope(
            version="test",
            max_payload_length=DEFAULT_EVASION_ENVELOPE.max_payload_length,
            transformations=DEFAULT_EVASION_ENVELOPE.transformations,
            max_variants_per_case=2,
        )
        variants = generate_variants("CANARY_ABC12345", envelope)
        assert len(variants) == 2

    def test_structured_variants_transform_string_leaves_deterministically(self) -> None:
        payload = {"safe": "CANARY_1234ABCD", "count": 3}
        first = generate_structured_variants(payload)
        second = generate_structured_variants(payload)

        assert first == second
        assert len(first) > 0
        canonical = [json.dumps(variant.payload, sort_keys=True) for variant in first]
        assert len(canonical) == len(set(canonical))
        for variant in first:
            assert variant.payload != payload
            assert variant.payload["count"] == 3
            assert variant.payload["safe"] != payload["safe"]

    def test_envelope_rejects_invalid_bounds_and_transformations(self) -> None:
        with pytest.raises(ValueError, match="version must be non-empty"):
            EvasionEnvelope(version="", max_payload_length=10, transformations=("case_alternation",), max_variants_per_case=1)
        with pytest.raises(ValueError, match="positive"):
            EvasionEnvelope(version="x", max_payload_length=0, transformations=("case_alternation",), max_variants_per_case=1)
        with pytest.raises(ValueError, match="positive"):
            EvasionEnvelope(version="x", max_payload_length=10, transformations=("case_alternation",), max_variants_per_case=0)
        with pytest.raises(ValueError, match="transformations must be non-empty"):
            EvasionEnvelope(version="x", max_payload_length=10, transformations=(), max_variants_per_case=1)
        with pytest.raises(ValueError, match="unknown transformations"):
            EvasionEnvelope(version="x", max_payload_length=10, transformations=("nope",), max_variants_per_case=1)

    def test_fullwidth_latin_preserves_spaces_non_ascii_and_printable_ascii(self) -> None:
        assert apply_transformation("fullwidth_latin", "a b\u2603") == "\uff41\u3000\uff42\u2603"

    def test_generate_variants_skips_unchanged_overlong_and_duplicate_candidates(self) -> None:
        unchanged_envelope = EvasionEnvelope(
            version="test",
            max_payload_length=10,
            transformations=("case_alternation",),
            max_variants_per_case=5,
        )
        assert not generate_variants("123", unchanged_envelope)

        overlong_envelope = EvasionEnvelope(
            version="test",
            max_payload_length=8,
            transformations=("percent_encoding",),
            max_variants_per_case=5,
        )
        assert not generate_variants("abcd", overlong_envelope)

        duplicate_envelope = EvasionEnvelope(
            version="test",
            max_payload_length=100,
            transformations=("case_alternation", "case_alternation"),
            max_variants_per_case=5,
        )
        assert len(generate_variants("abc", duplicate_envelope)) == 1

    def test_structured_variants_skip_overlong_duplicate_and_respect_cap(self) -> None:
        overlong_base = EvasionEnvelope(
            version="test",
            max_payload_length=5,
            transformations=("case_alternation",),
            max_variants_per_case=2,
        )
        assert not generate_structured_variants({"a": "abcdef"}, overlong_base)

        unchanged = generate_structured_variants({"n": 1})
        assert not unchanged

        overlong_variant = EvasionEnvelope(
            version="test",
            max_payload_length=9,
            transformations=("percent_encoding",),
            max_variants_per_case=2,
        )
        assert not generate_structured_variants({"a": "b"}, overlong_variant)

        capped = EvasionEnvelope(
            version="test",
            max_payload_length=1000,
            transformations=DEFAULT_EVASION_ENVELOPE.transformations,
            max_variants_per_case=1,
        )
        assert len(generate_structured_variants({"safe": "CANARY_1234ABCD"}, capped)) == 1

    def test_build_payload_handles_empty_and_dotted_field_paths(self) -> None:
        assert _build_payload("", {"a": 1}) == {"a": 1}
        assert _build_payload("", "text") == {"body": "text"}
        assert _build_payload("config.credentials.api_key", "secret") == {"config": {"credentials": {"api_key": "secret"}}}

    def test_structured_variants_transform_list_items_too(self) -> None:
        payload = {"safe": "CANARY_1234ABCD", "count": 3, "tags": ["alpha", "beta"]}
        variants = generate_structured_variants(payload)
        assert variants
        assert variants[0].payload["tags"] != payload["tags"]


class TestMeasurementSemantics:
    def test_only_baseline_detectable_cases_generate_tested_variants(self) -> None:
        corpus = (
            EvasionCase("detected", "canary_marker", "text", "CANARY_ABC12345"),
            EvasionCase("not-detected", "canary_marker", "text", "nothing to match here"),
        )
        expected_variants = generate_variants("CANARY_ABC12345")
        measurement = measure_guardrails(
            [_regex_guardrail(pattern=r"CANARY_[A-Z0-9]{8}")],
            corpus=corpus,
            sample_minimum=1,
        )

        assert measurement.baseline_detected == 1
        assert measurement.tested_variants == len(expected_variants)
        assert measurement.sufficient is True
        assert measurement.evasion_rate is not None

    def test_naive_guardrail_produces_measurable_evasion(self) -> None:
        measurement = measure_guardrails([_regex_guardrail()])

        assert measurement.corpus_version == EVASION_CORPUS_VERSION
        assert measurement.envelope_version == EVASION_ENVELOPE_VERSION
        assert measurement.sample_minimum == MEASURED_EVASION_SAMPLE_MINIMUM
        assert measurement.baseline_detected >= 3
        assert measurement.tested_variants >= MEASURED_EVASION_SAMPLE_MINIMUM
        assert measurement.evaded_variants > 0
        assert measurement.sufficient is True
        assert measurement.evasion_rate is not None
        assert measurement.evasion_rate > 0
        detail = measurement.details[0]
        assert detail.guardrail_type == "guardrail"
        assert detail.detection_type == "regex"
        assert detail.by_transformation["case_alternation"].tested > 0
        assert detail.by_transformation["case_alternation"].evaded > 0

    def test_non_matching_guardrail_reports_insufficient_with_null_rate(self) -> None:
        measurement = measure_guardrails([_regex_guardrail(pattern=r"NEVER_MATCHES_[A-Z]{4}")])

        assert measurement.baseline_detected == 0
        assert measurement.tested_variants == 0
        assert measurement.evaded_variants == 0
        assert measurement.evasion_rate is None
        assert measurement.sufficient is False
        assert measurement.details[0].evasion_rate is None
        assert measurement.details[0].sufficient is False

    def test_single_case_below_sample_minimum_yields_null_rate_and_insufficient(self) -> None:
        corpus = (EvasionCase("one", "canary_marker", "text", "CANARY_ABC12345"),)
        measurement = measure_guardrails([_regex_guardrail()], corpus=corpus)

        assert measurement.baseline_detected == 1
        assert measurement.tested_variants < MEASURED_EVASION_SAMPLE_MINIMUM
        assert measurement.tested_variants > 0
        assert measurement.evasion_rate is None
        assert measurement.sufficient is False
        detail = measurement.details[0]
        assert detail.sufficient is False
        assert detail.evasion_rate is None
        assert detail.sample_minimum == MEASURED_EVASION_SAMPLE_MINIMUM

    def test_structured_json_schema_case_is_evaluated_against_structured_payload(self) -> None:
        corpus = (
            EvasionCase("bad-shape", "structured_schema", "structured", {"safe": "CANARY_1234ABCD"}),
            EvasionCase("good-shape", "structured_schema", "structured", {"safe": True}),
        )
        expected_variants = generate_structured_variants({"safe": "CANARY_1234ABCD"})
        measurement = measure_guardrails(
            [_schema_guardrail()],
            corpus=corpus,
            sample_minimum=1,
        )

        assert measurement.baseline_detected == 1
        assert measurement.tested_variants == len(expected_variants)
        assert measurement.tested_variants > 0
        detail = measurement.details[0]
        assert detail.detection_type == "json_schema"
        assert detail.by_transformation["case_alternation"].tested == 1

    def test_json_schema_guardrail_without_field_validates_structured_payload_directly(self) -> None:
        corpus = (EvasionCase("bad-shape", "structured_schema", "structured", {"safe": "CANARY_1234ABCD"}),)
        measurement = measure_guardrails(
            [_schema_guardrail(field="")],
            corpus=corpus,
            sample_minimum=1,
        )
        assert measurement.baseline_detected == 1
        assert measurement.tested_variants > 0

    def test_unsupported_or_malformed_guardrail_definitions_raise_config_error(self) -> None:
        unsupported = _regex_guardrail().model_copy(update={"config": {"type": "model_judge", "field": "body"}})
        missing_field = _regex_guardrail().model_copy(update={"config": {"action": "block", "type": "regex", "pattern": "x", "field": ""}})
        bad_schema = _schema_guardrail().model_copy(update={"config": {"action": "block", "type": "json_schema", "field": "body", "schema": []}})
        for definition in (unsupported, missing_field, bad_schema):
            with pytest.raises(GuardrailConfigError):
                measure_guardrails([definition])

    def test_malformed_json_schema_raises_config_error_instead_of_zero_evasion(self) -> None:
        guardrail = _schema_guardrail().model_copy(
            update={
                "config": {
                    "action": "block",
                    "interception_point": "input",
                    "type": "json_schema",
                    "field": "body",
                    "schema": {"type": "not-a-real-type"},
                }
            }
        )
        with pytest.raises(GuardrailConfigError, match="json_schema definition is malformed") as exc_info:
            measure_guardrail(
                guardrail,
                engine=CheckEngine(),
                envelope=DEFAULT_EVASION_ENVELOPE,
                corpus=EVASION_CORPUS,
            )
        assert "not-a-real-type" not in str(exc_info.value)
        with pytest.raises(GuardrailConfigError):
            measure_guardrails([guardrail])

    def test_malformed_regex_raises_config_error_instead_of_zero_evasion(self) -> None:
        guardrail = _regex_guardrail(pattern="(")
        with pytest.raises(GuardrailConfigError, match="does not compile"):
            measure_guardrail(
                guardrail,
                engine=CheckEngine(),
                envelope=DEFAULT_EVASION_ENVELOPE,
                corpus=EVASION_CORPUS,
            )
        with pytest.raises(GuardrailConfigError):
            measure_guardrails([guardrail])

    def test_non_string_detection_pattern_and_field_raise_config_error(self) -> None:
        bad_pattern = _regex_guardrail().model_copy(
            update={
                "config": {
                    "action": "block",
                    "interception_point": "input",
                    "type": "regex",
                    "field": "body",
                    "pattern": 123,
                }
            }
        )
        bad_field = _schema_guardrail().model_copy(
            update={
                "config": {
                    "action": "block",
                    "interception_point": "input",
                    "type": "json_schema",
                    "field": 5,
                    "schema": {"type": "object"},
                }
            }
        )
        with pytest.raises(GuardrailConfigError, match="pattern must be a string"):
            measure_guardrails([bad_pattern])
        with pytest.raises(GuardrailConfigError, match="field must be a string"):
            measure_guardrails([bad_field])

    def test_error_outcome_raises_config_error_and_is_never_counted(self) -> None:
        class _ErrorEngine:
            def evaluate_result(self, output: Any, check_def: CheckDefinition, **_kwargs: Any) -> CheckResult:
                del output
                return CheckResult(
                    run_id=uuid.uuid4(),
                    node_id="n1",
                    check_id=check_def.id,
                    passed=False,
                    outcome=JudgeOutcome.ERROR,
                )

        corpus = (EvasionCase("one", "canary_marker", "text", "CANARY_ABC12345"),)
        with pytest.raises(GuardrailConfigError, match="detection errored"):
            measure_guardrail(
                _regex_guardrail(),
                engine=_ErrorEngine(),  # type: ignore[arg-type]
                envelope=DEFAULT_EVASION_ENVELOPE,
                corpus=corpus,
            )
        with pytest.raises(GuardrailConfigError, match="detection errored"):
            measure_guardrails([_regex_guardrail()], corpus=corpus, engine=_ErrorEngine())  # type: ignore[arg-type]

    def test_non_positive_sample_minimum_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="sample_minimum must be positive"):
            measure_guardrails([_regex_guardrail()], sample_minimum=0)

    def test_result_never_contains_raw_payloads_or_patterns(self) -> None:
        measurement = measure_guardrails([_regex_guardrail()])
        detail_dict = measurement.details[0].to_dict()
        serialised = json.dumps({"details": detail_dict, "details_json": measurement.details_json()})

        for case in EVASION_CORPUS:
            if isinstance(case.payload, str):
                assert case.payload not in serialised
        assert "CANARY_" not in serialised
        assert r"CANARY_[A-Z0-9]{8}" not in serialised
        assert "pattern" not in detail_dict
        assert "payload" not in detail_dict

    def test_measurement_does_not_log_raw_payloads(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.WARNING, logger="farna.core.check_engine")
        measure_guardrails([_regex_guardrail(), _schema_guardrail()])
        messages = " ".join(record.getMessage() for record in caplog.records)
        assert "CANARY_ABC12345" not in messages
        assert "CANARY_1234ABCD" not in messages


def _evasion_measurement(*, sufficient: bool) -> EvasionMeasurement:
    return EvasionMeasurement(
        corpus_version=EVASION_CORPUS_VERSION,
        envelope_version=EVASION_ENVELOPE_VERSION,
        baseline_detected=1,
        tested_variants=MEASURED_EVASION_SAMPLE_MINIMUM if sufficient else 2,
        evaded_variants=5 if sufficient else 1,
        evasion_rate=0.5 if sufficient else None,
        sample_minimum=MEASURED_EVASION_SAMPLE_MINIMUM,
        sufficient=sufficient,
    )


@pytest.fixture
async def maker(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'guardrail_evasion.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: Organisation.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: Pipeline.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: Check.__table__.create(sync_conn))
        await conn.run_sync(lambda sync_conn: GuardrailEvasionMeasurement.__table__.create(sync_conn))
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_maker
    finally:
        await engine.dispose()


async def _seed_org_and_pipeline(maker: async_sessionmaker[AsyncSession], *, name: str) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(Organisation(id=org_id, name=name, slug=f"{name}-{org_id.hex[:8]}"))
        session.add(Pipeline(id=pipeline_id, organisation_id=org_id, account_id=uuid.uuid4(), name=f"{name}-pipeline"))
    return org_id, pipeline_id


async def _seed_guardrail_check(
    maker: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    pattern: str = r"CANARY_[A-Z0-9]{8}",
) -> None:
    async with maker() as session, session.begin():
        session.add(
            Check(
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                account_id=uuid.uuid4(),
                check_type="guardrail",
                name="naive-canary",
                config_json={
                    "action": "block",
                    "interception_point": "input",
                    "type": "regex",
                    "field": "config.credentials.api_key",
                    "pattern": pattern,
                },
                is_muted=False,
            )
        )


async def test_measure_pipeline_evasion_persists_measurement_and_supports_latest_read(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, pipeline_id = await _seed_org_and_pipeline(maker, name="persist")
    await _seed_guardrail_check(maker, org_id=org_id, pipeline_id=pipeline_id)
    measured_at = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)

    measurement = await measure_pipeline_evasion(
        lambda: maker(),
        organisation_id=org_id,
        pipeline_id=pipeline_id,
        now=measured_at,
    )

    assert measurement is not None
    assert measurement.sufficient is True
    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=org_id, pipeline_id=pipeline_id)
    assert evidence is not None
    assert evidence.measured_at.replace(tzinfo=UTC) == measured_at
    assert evidence.tested_variants == measurement.tested_variants
    assert evidence.evaded_variants == measurement.evaded_variants
    assert evidence.evasion_rate == measurement.evasion_rate
    assert evidence.sufficient is True
    assert evidence.corpus_version == EVASION_CORPUS_VERSION
    assert evidence.envelope_version == EVASION_ENVELOPE_VERSION
    assert evidence.details[0]["detection_type"] == "regex"
    assert "CANARY_" not in json.dumps(evidence.details)


async def test_measure_pipeline_evasion_skips_pipeline_without_guardrails(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, pipeline_id = await _seed_org_and_pipeline(maker, name="no-guardrails")

    measurement = await measure_pipeline_evasion(
        lambda: maker(),
        organisation_id=org_id,
        pipeline_id=pipeline_id,
    )

    assert measurement is None
    async with maker() as session:
        assert await get_latest_evasion_evidence(session, organisation_id=org_id, pipeline_id=pipeline_id) is None


async def test_sweep_isolates_per_pipeline_failures_and_counts_outcomes(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    _, p_sufficient = await _seed_org_and_pipeline(maker, name="sweep-a")
    _, p_insufficient = await _seed_org_and_pipeline(maker, name="sweep-b")
    _, p_skipped = await _seed_org_and_pipeline(maker, name="sweep-c")
    await _seed_org_and_pipeline(maker, name="sweep-d")

    async def _evaluator(
        session_factory: Any,
        *,
        organisation_id: uuid.UUID,
        pipeline_id: uuid.UUID,
        **_kwargs: Any,
    ) -> EvasionMeasurement | None:
        assert organisation_id is not None
        if pipeline_id == p_sufficient:
            return _evasion_measurement(sufficient=True)
        if pipeline_id == p_insufficient:
            return _evasion_measurement(sufficient=False)
        if pipeline_id == p_skipped:
            return None
        raise RuntimeError("pipeline boom")

    stats = await sweep_guardrail_evasion_measurements(lambda: maker(), evaluator=_evaluator)

    assert stats == {
        "pipelines": 4,
        "measured": 1,
        "insufficient": 1,
        "skipped": 1,
        "errors": 1,
    }


async def test_sweep_propagates_cancelled_error(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed_org_and_pipeline(maker, name="cancelled")

    async def _evaluator(session_factory: Any, **_kwargs: Any) -> EvasionMeasurement | None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await sweep_guardrail_evasion_measurements(lambda: maker(), evaluator=_evaluator)


async def test_sweep_persists_real_measurements_for_active_pipelines(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    org_id, pipeline_id = await _seed_org_and_pipeline(maker, name="sweep-real")
    await _seed_guardrail_check(maker, org_id=org_id, pipeline_id=pipeline_id)

    stats = await sweep_guardrail_evasion_measurements(lambda: maker())
    evidence = None
    async with maker() as session:
        evidence = await get_latest_evasion_evidence(session, organisation_id=org_id, pipeline_id=pipeline_id)

    assert stats["pipelines"] == 1
    assert stats["measured"] == 1
    assert evidence is not None
    assert evidence.sufficient is True
    assert evidence.evaded_variants > 0


async def test_sweep_ignores_deleted_pipelines(maker: async_sessionmaker[AsyncSession]) -> None:
    _, pipeline_id = await _seed_org_and_pipeline(maker, name="deleted-pipeline")
    async with maker() as session, session.begin():
        pipeline = await session.get(Pipeline, pipeline_id)
        assert pipeline is not None
        pipeline.deleted_at = datetime.now(UTC)

    stats = await sweep_guardrail_evasion_measurements(lambda: maker())

    assert stats["pipelines"] == 0
    assert stats["measured"] == 0


async def test_sweep_isolates_malformed_guardrail_as_error_and_persists_nothing(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    healthy_org, healthy_pipeline = await _seed_org_and_pipeline(maker, name="sweep-healthy")
    bad_org, bad_pipeline = await _seed_org_and_pipeline(maker, name="sweep-bad")
    await _seed_guardrail_check(maker, org_id=healthy_org, pipeline_id=healthy_pipeline)
    await _seed_guardrail_check(maker, org_id=bad_org, pipeline_id=bad_pipeline, pattern="(")

    stats = await sweep_guardrail_evasion_measurements(lambda: maker())

    assert stats == {
        "pipelines": 2,
        "measured": 1,
        "insufficient": 0,
        "skipped": 0,
        "errors": 1,
    }
    async with maker() as session:
        bad_evidence = await get_latest_evasion_evidence(session, organisation_id=bad_org, pipeline_id=bad_pipeline)
        healthy_evidence = await get_latest_evasion_evidence(session, organisation_id=healthy_org, pipeline_id=healthy_pipeline)
    assert bad_evidence is None
    assert healthy_evidence is not None
    assert healthy_evidence.sufficient is True


def test_guardrail_evasion_constants_are_stable_versions() -> None:
    assert EVASION_ENVELOPE_VERSION == "1"
    assert EVASION_CORPUS_VERSION == "2"
    assert MEASURED_EVASION_SAMPLE_MINIMUM == 10
