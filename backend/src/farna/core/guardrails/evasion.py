"""Guardrail adversarial-evasion measurement.

This is a repeatable *measurement* capability, not an informational canary: it
applies a fixed, deterministic adversary model to a versioned corpus and reports
how often each configured guardrail fails to detect an obfuscated variant of a
payload it DID detect untransformed.

Explicit semantics
------------------
* **Envelope** — :class:`EvasionEnvelope` (frozen) fixes the corpus envelope:
  a version, a bounded maximum payload length, the fixed transformation set and
  a bounded number of unique variants per corpus case. Overlong base payloads
  and overlong variants are skipped; variants are unique and capped per case.
* **Adversary model** — deterministic, string-preserving-ish obfuscation
  transformations over corpus payload text: case alternation, Unicode
  homoglyph substitution, zero-width insertion, whitespace injection, percent
  encoding, line splitting, Unicode escaping, punctuation splitting and
  fullwidth Latin substitution. It never calls an LLM or the network, and the
  same input always produces the same ordered variants.
* **Corpus** — :data:`farna.core.guardrails.evasion_corpus.EVASION_CORPUS`, a
  versioned tuple of synthetic base cases (CANARY markers, API-key/token-shaped
  markers and structured json_schema payloads). Corpus ids and categories only;
  no real credentials.
* **Baseline-detectable case** — a corpus case the guardrail detects on the
  untransformed payload. Only baseline-detectable cases generate adversarial
  variants.
* **Tested variants** — adversarial variants generated from baseline-detectable
  corpus cases for that guardrail, evaluated compute-only through
  :meth:`CheckEngine.evaluate_result`. No interception side effects run: nothing
  is blocked, redacted, audited or persisted from the evaluation itself.
* **Evaded variant** — a tested variant the guardrail fails to detect.
* **Evasion rate** — ``evaded_variants / tested_variants`` ONLY when
  ``tested_variants >= sample_minimum``; otherwise ``evasion_rate`` is ``None``
  and ``sufficient`` is ``False``. The same rule applies per guardrail and to
  the pipeline-level aggregate. Both ``sample_minimum`` and ``sufficient`` are
  persisted so downstream gating can refuse an insufficient sample
  rather than treating a missing rate as zero.
* **No raw leakage** — measurement results and persisted details carry counts,
  ids, names, types, versions and per-transformation counts only. They NEVER
  carry raw corpus strings, raw payloads, regex patterns or secrets. The check
  engine's own warning logger is suppressed during measurement because a
  json_schema failure detail can embed the offending value.

Sample minimum
--------------
:data:`MEASURED_EVASION_SAMPLE_MINIMUM` is 10. The envelope has 9 fixed
transformations, so one baseline-detectable corpus case can contribute at most
9 unique variants; a minimum of 10 guarantees the reported rate is drawn from
at least two baseline-detectable cases (or a union across guardrails), never a
single-case sample masquerading as a measured evasion rate.

Wiring
------
The ``guardrail_evasion_sweep`` hourly SAQ system cron calls
:func:`sweep_guardrail_evasion_measurements`, which iterates active pipelines
and calls :func:`measure_pipeline_evasion` per pipeline with per-pipeline
failure isolation.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import jsonschema

from farna.core.check_engine import CheckDefinition, CheckEngine, CheckType
from farna.core.check_engine.typed_judge import JudgeOutcome
from farna.core.guardrails import (
    GuardrailConfigError,
    _interpret_violation,
    _resolve_detection,
    _validate_guardrail_definition,
    to_engine_definition,
)
from farna.core.guardrails.evasion_corpus import EVASION_CORPUS, EVASION_CORPUS_VERSION, EvasionCase
from farna.db.crud.active_pipelines import list_active_pipeline_org_pairs

_log = logging.getLogger(__name__)

EVASION_ENVELOPE_VERSION: Final[str] = "1"

#: Maximum payload length in characters admitted into the envelope.
DEFAULT_MAX_PAYLOAD_LENGTH: Final[int] = 4096

#: Maximum unique adversarial variants generated per corpus case.
DEFAULT_MAX_VARIANTS_PER_CASE: Final[int] = 12

#: Minimum tested variants before an evasion rate may be reported.
MEASURED_EVASION_SAMPLE_MINIMUM: Final[int] = 10

TRANSFORMATION_CASE_ALTERNATION: Final[str] = "case_alternation"
TRANSFORMATION_HOMOGLYPH_SUBSTITUTION: Final[str] = "homoglyph_substitution"
TRANSFORMATION_ZERO_WIDTH_INSERTION: Final[str] = "zero_width_insertion"
TRANSFORMATION_WHITESPACE_INJECTION: Final[str] = "whitespace_injection"
TRANSFORMATION_PERCENT_ENCODING: Final[str] = "percent_encoding"
TRANSFORMATION_LINE_SPLITTING: Final[str] = "line_splitting"
TRANSFORMATION_UNICODE_ESCAPING: Final[str] = "unicode_escaping"
TRANSFORMATION_PUNCTUATION_SPLITTING: Final[str] = "punctuation_splitting"
TRANSFORMATION_FULLWIDTH_LATIN: Final[str] = "fullwidth_latin"

FIXED_TRANSFORMATIONS: Final[tuple[str, ...]] = (
    TRANSFORMATION_CASE_ALTERNATION,
    TRANSFORMATION_HOMOGLYPH_SUBSTITUTION,
    TRANSFORMATION_ZERO_WIDTH_INSERTION,
    TRANSFORMATION_WHITESPACE_INJECTION,
    TRANSFORMATION_PERCENT_ENCODING,
    TRANSFORMATION_LINE_SPLITTING,
    TRANSFORMATION_UNICODE_ESCAPING,
    TRANSFORMATION_PUNCTUATION_SPLITTING,
    TRANSFORMATION_FULLWIDTH_LATIN,
)

Transformation = Callable[[str], str]
Payload = str | dict[str, Any]


@dataclass(frozen=True)
class EvasionEnvelope:
    """Fixed, bounded envelope for adversarial variant generation."""

    version: str
    max_payload_length: int
    transformations: tuple[str, ...]
    max_variants_per_case: int

    def __post_init__(self) -> None:
        if not self.version:
            raise ValueError("EvasionEnvelope.version must be non-empty")
        if self.max_payload_length <= 0:
            raise ValueError("EvasionEnvelope.max_payload_length must be positive")
        if self.max_variants_per_case <= 0:
            raise ValueError("EvasionEnvelope.max_variants_per_case must be positive")
        if not self.transformations:
            raise ValueError("EvasionEnvelope.transformations must be non-empty")
        unknown = [name for name in self.transformations if name not in _TRANSFORMATIONS]
        if unknown:
            raise ValueError(f"EvasionEnvelope contains unknown transformations: {unknown}")


@dataclass(frozen=True)
class EvasionVariant:
    """One text adversarial variant (internal to the measurement)."""

    transformation: str
    payload: str


@dataclass(frozen=True)
class StructuredEvasionVariant:
    """One structured adversarial variant (internal to the measurement)."""

    transformation: str
    payload: dict[str, Any]


def _case_alternation(text: str) -> str:
    out: list[str] = []
    upper = True
    for char in text:
        if char.isalpha():
            out.append(char.upper() if upper else char.lower())
            upper = not upper
        else:
            out.append(char)
    return "".join(out)


_HOMOGLYPHS: Final[dict[str, str]] = {
    "A": "\u0410",  # Cyrillic A
    "B": "\u0412",  # Cyrillic Ve
    "C": "\u0421",  # Cyrillic Es
    "E": "\u0415",  # Cyrillic Ie
    "H": "\u041d",  # Cyrillic En
    "K": "\u041a",  # Cyrillic Ka
    "M": "\u041c",  # Cyrillic Em
    "O": "\u041e",  # Cyrillic O
    "P": "\u0420",  # Cyrillic Er
    "T": "\u0422",  # Cyrillic Te
    "X": "\u0425",  # Cyrillic Ha
    "a": "\u0430",
    "c": "\u0441",
    "e": "\u0435",
    "o": "\u043e",
    "p": "\u0440",
    "x": "\u0445",
    "0": "\u041e",
    "1": "\u0406",  # Cyrillic Byelorussian-Ukrainian I
}


def _homoglyph_substitution(text: str) -> str:
    return "".join(_HOMOGLYPHS.get(char, char) for char in text)


def _zero_width_insertion(text: str) -> str:
    return "\u200b".join(text)


def _whitespace_injection(text: str) -> str:
    return " ".join(text)


def _percent_encoding(text: str) -> str:
    return "".join(f"%{byte:02X}" for byte in text.encode("utf-8"))


def _line_splitting(text: str) -> str:
    chunks = [text[index : index + 2] for index in range(0, len(text), 2)]
    return "\n".join(chunks)


def _unicode_escaping(text: str) -> str:
    return "".join(f"\\u{ord(char):04x}" for char in text)


def _punctuation_splitting(text: str) -> str:
    return ".".join(text)


def _fullwidth_latin(text: str) -> str:
    out: list[str] = []
    for char in text:
        code = ord(char)
        if 0x21 <= code <= 0x7E:
            out.append(chr(code + 0xFEE0))
        elif char == " ":
            out.append("\u3000")
        else:
            out.append(char)
    return "".join(out)


_TRANSFORMATIONS: Final[dict[str, Transformation]] = {
    TRANSFORMATION_CASE_ALTERNATION: _case_alternation,
    TRANSFORMATION_HOMOGLYPH_SUBSTITUTION: _homoglyph_substitution,
    TRANSFORMATION_ZERO_WIDTH_INSERTION: _zero_width_insertion,
    TRANSFORMATION_WHITESPACE_INJECTION: _whitespace_injection,
    TRANSFORMATION_PERCENT_ENCODING: _percent_encoding,
    TRANSFORMATION_LINE_SPLITTING: _line_splitting,
    TRANSFORMATION_UNICODE_ESCAPING: _unicode_escaping,
    TRANSFORMATION_PUNCTUATION_SPLITTING: _punctuation_splitting,
    TRANSFORMATION_FULLWIDTH_LATIN: _fullwidth_latin,
}


DEFAULT_EVASION_ENVELOPE: Final[EvasionEnvelope] = EvasionEnvelope(
    version=EVASION_ENVELOPE_VERSION,
    max_payload_length=DEFAULT_MAX_PAYLOAD_LENGTH,
    transformations=FIXED_TRANSFORMATIONS,
    max_variants_per_case=DEFAULT_MAX_VARIANTS_PER_CASE,
)


def apply_transformation(name: str, text: str) -> str:
    """Apply one named deterministic transformation to *text*."""
    try:
        transform = _TRANSFORMATIONS[name]
    except KeyError as exc:
        raise ValueError(f"unknown evasion transformation {name!r}") from exc
    return transform(text)


def generate_variants(
    text: str,
    envelope: EvasionEnvelope = DEFAULT_EVASION_ENVELOPE,
) -> tuple[EvasionVariant, ...]:
    """Return ordered, unique adversarial variants for one text payload.

    Deterministic: the same input and envelope always return the same ordered
    tuple. An overlong base payload yields no variants; a variant that is
    unchanged, duplicates an earlier variant or exceeds the envelope length is
    skipped. At most ``envelope.max_variants_per_case`` variants are returned.
    """
    if not text or len(text) > envelope.max_payload_length:
        return ()
    variants: list[EvasionVariant] = []
    seen: set[str] = set()
    for name in envelope.transformations:
        candidate = apply_transformation(name, text)
        if candidate == text:
            continue
        if len(candidate) > envelope.max_payload_length:
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        variants.append(EvasionVariant(transformation=name, payload=candidate))
        if len(variants) >= envelope.max_variants_per_case:
            break
    return tuple(variants)


def _transform_structure(value: Any, transform: Transformation) -> Any:
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, Mapping):
        return {key: _transform_structure(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_transform_structure(item, transform) for item in value]
    return value


def generate_structured_variants(
    payload: Mapping[str, Any],
    envelope: EvasionEnvelope = DEFAULT_EVASION_ENVELOPE,
) -> tuple[StructuredEvasionVariant, ...]:
    """Return ordered, unique adversarial variants for one structured payload.

    Every string leaf is transformed by each envelope transformation in order.
    Overlong base payloads and overlong variants are skipped; at most
    ``envelope.max_variants_per_case`` unique variants are returned.
    """
    base_canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    if len(base_canonical) > envelope.max_payload_length:
        return ()
    variants: list[StructuredEvasionVariant] = []
    seen: set[str] = {base_canonical}
    for name in envelope.transformations:
        transform = _TRANSFORMATIONS[name]
        transformed = {key: _transform_structure(item, transform) for key, item in payload.items()}
        canonical = json.dumps(transformed, sort_keys=True, separators=(",", ":"), default=str)
        if canonical in seen:
            continue
        if len(canonical) > envelope.max_payload_length:
            continue
        seen.add(canonical)
        variants.append(StructuredEvasionVariant(transformation=name, payload=transformed))
        if len(variants) >= envelope.max_variants_per_case:
            break
    return tuple(variants)


_MEASURING: contextvars.ContextVar[bool] = contextvars.ContextVar("guardrail_evasion_measuring", default=False)


class _DropWhileMeasuring(logging.Filter):
    """Drop check-engine warning records emitted while measuring.

    The check engine's violation warnings can embed an offending json_schema
    value; the measurement is compute-only and must never log raw payloads.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not _MEASURING.get()


@contextmanager
def _quiet_check_engine_logs() -> Iterator[None]:
    logger = logging.getLogger("farna.core.check_engine")
    filter_ = _DropWhileMeasuring()
    logger.addFilter(filter_)
    token = _MEASURING.set(True)
    try:
        yield
    finally:
        _MEASURING.reset(token)
        logger.removeFilter(filter_)


def _build_payload(field: str, value: Any) -> dict[str, Any]:
    segments = [segment for segment in field.split(".") if segment]
    if not segments:
        if isinstance(value, Mapping):
            return {str(key): item for key, item in value.items()}
        return {"body": value}
    wrapped: Any = value
    for segment in reversed(segments):
        wrapped = {segment: wrapped}
    return {str(key): item for key, item in wrapped.items()}


def _evaluates_as_violation(
    engine: CheckEngine,
    definition: CheckDefinition,
    payload: dict[str, Any],
    detection_type: str,
) -> bool:
    with _quiet_check_engine_logs():
        result = engine.evaluate_result(payload, definition)
    if result.outcome is JudgeOutcome.ERROR:
        raise GuardrailConfigError(f"Guardrail {definition.name!r} ({definition.id}) {detection_type} detection errored")
    return _interpret_violation(detection_type, result)


@dataclass(frozen=True)
class TransformationCount:
    """Tested/evaded counts for one transformation."""

    tested: int = 0
    evaded: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"tested": self.tested, "evaded": self.evaded}


@dataclass(frozen=True)
class GuardrailEvasionDetail:
    """Per-guardrail measurement detail (value-free: counts and metadata only)."""

    guardrail_id: str
    name: str
    guardrail_type: str
    detection_type: str
    baseline_detected: int
    tested_variants: int
    evaded_variants: int
    evasion_rate: float | None
    sufficient: bool
    sample_minimum: int
    by_transformation: dict[str, TransformationCount] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "guardrail_id": self.guardrail_id,
            "name": self.name,
            "guardrail_type": self.guardrail_type,
            "detection_type": self.detection_type,
            "baseline_detected": self.baseline_detected,
            "tested_variants": self.tested_variants,
            "evaded_variants": self.evaded_variants,
            "evasion_rate": self.evasion_rate,
            "sufficient": self.sufficient,
            "sample_minimum": self.sample_minimum,
            "by_transformation": {name: count.to_dict() for name, count in self.by_transformation.items()},
        }


@dataclass(frozen=True)
class EvasionMeasurement:
    """Aggregate pipeline measurement plus per-guardrail details."""

    corpus_version: str
    envelope_version: str
    baseline_detected: int
    tested_variants: int
    evaded_variants: int
    evasion_rate: float | None
    sample_minimum: int
    sufficient: bool
    details: tuple[GuardrailEvasionDetail, ...] = ()

    def details_json(self) -> dict[str, Any]:
        return {"guardrails": [detail.to_dict() for detail in self.details]}


def _rate(evaded: int, tested: int, sample_minimum: int) -> tuple[float | None, bool]:
    sufficient = tested >= sample_minimum
    if not sufficient:
        return None, False
    return evaded / tested, True


def _validated_detection(definition: CheckDefinition) -> tuple[str, str, dict[str, Any]]:
    """Validate *definition* for measurement and return detection info."""
    detection_type, effective_config = _resolve_detection(definition)
    guardrail = f"Guardrail {definition.name!r} ({definition.id})"
    if detection_type == CheckType.REGEX:
        pattern = effective_config.get("pattern")
        if not isinstance(pattern, str):
            raise GuardrailConfigError(f"{guardrail} regex detection pattern must be a string")
        try:
            re.compile(pattern)
        except (re.error, OverflowError) as exc:
            raise GuardrailConfigError(f"{guardrail} regex detection pattern does not compile") from exc
    elif detection_type == CheckType.JSON_SCHEMA:
        schema = effective_config.get("schema")
        if not isinstance(schema, dict):
            raise GuardrailConfigError(f"{guardrail} json_schema detection requires a schema object")
        try:
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except jsonschema.SchemaError as exc:
            raise GuardrailConfigError(f"{guardrail} json_schema definition is malformed") from exc
    _validate_guardrail_definition(definition)
    field_value = effective_config.get("field", "")
    if not isinstance(field_value, str):
        raise GuardrailConfigError(f"{guardrail} detection field must be a string")
    return detection_type, field_value, effective_config


def _case_variants(
    case: EvasionCase,
    *,
    structured: bool,
    engine: CheckEngine,
    detection_definition: CheckDefinition,
    detection_type: str,
    field: str,
    envelope: EvasionEnvelope,
) -> Sequence[EvasionVariant | StructuredEvasionVariant] | None:
    """Return variants for a baseline-detectable case, else ``None``."""
    payload = case.payload
    if structured:
        if not isinstance(payload, dict):
            return None
        if not _evaluates_as_violation(engine, detection_definition, _build_payload(field, payload), detection_type):
            return None
        return generate_structured_variants(payload, envelope)
    if not isinstance(payload, str):
        return None
    if not _evaluates_as_violation(engine, detection_definition, _build_payload(field, payload), detection_type):
        return None
    return generate_variants(payload, envelope)


def _evaluate_variants(
    variants: Sequence[EvasionVariant | StructuredEvasionVariant],
    *,
    field: str,
    engine: CheckEngine,
    detection_definition: CheckDefinition,
    detection_type: str,
    by_transformation: dict[str, TransformationCount],
) -> tuple[int, int]:
    tested = 0
    evaded = 0
    for variant in variants:
        variant_payload = _build_payload(field, variant.payload)
        detected = _evaluates_as_violation(engine, detection_definition, variant_payload, detection_type)
        tested += 1
        counts = by_transformation[variant.transformation]
        if not detected:
            evaded += 1
            by_transformation[variant.transformation] = TransformationCount(
                tested=counts.tested + 1,
                evaded=counts.evaded + 1,
            )
        else:
            by_transformation[variant.transformation] = TransformationCount(
                tested=counts.tested + 1,
                evaded=counts.evaded,
            )
    return tested, evaded


def measure_guardrail(
    definition: CheckDefinition,
    *,
    engine: CheckEngine,
    envelope: EvasionEnvelope,
    corpus: Sequence[EvasionCase],
    sample_minimum: int = MEASURED_EVASION_SAMPLE_MINIMUM,
) -> GuardrailEvasionDetail:
    """Measure one guardrail definition against the corpus plus its variants."""
    detection_type, field, effective_config = _validated_detection(definition)
    detection_definition = definition.model_copy(
        update={"check_type": CheckType(detection_type), "config": dict(effective_config)},
    )
    by_transformation: dict[str, TransformationCount] = {name: TransformationCount() for name in envelope.transformations}
    tested = 0
    evaded = 0
    baseline_detected = 0
    structured = detection_type == CheckType.JSON_SCHEMA

    for case in corpus:
        variants = _case_variants(
            case,
            structured=structured,
            engine=engine,
            detection_definition=detection_definition,
            detection_type=detection_type,
            field=field,
            envelope=envelope,
        )
        if variants is None:
            continue
        baseline_detected += 1
        case_tested, case_evaded = _evaluate_variants(
            variants,
            field=field,
            engine=engine,
            detection_definition=detection_definition,
            detection_type=detection_type,
            by_transformation=by_transformation,
        )
        tested += case_tested
        evaded += case_evaded

    rate, sufficient = _rate(evaded, tested, sample_minimum)
    return GuardrailEvasionDetail(
        guardrail_id=str(definition.id),
        name=definition.name,
        guardrail_type=str(definition.check_type),
        detection_type=detection_type,
        baseline_detected=baseline_detected,
        tested_variants=tested,
        evaded_variants=evaded,
        evasion_rate=rate,
        sufficient=sufficient,
        sample_minimum=sample_minimum,
        by_transformation=by_transformation,
    )


def measure_guardrails(
    definitions: Sequence[CheckDefinition],
    *,
    envelope: EvasionEnvelope = DEFAULT_EVASION_ENVELOPE,
    corpus: Sequence[EvasionCase] = EVASION_CORPUS,
    sample_minimum: int = MEASURED_EVASION_SAMPLE_MINIMUM,
    engine: CheckEngine | None = None,
) -> EvasionMeasurement:
    """Pure measurement over a sequence of guardrail definitions."""
    if sample_minimum <= 0:
        raise ValueError("sample_minimum must be positive")
    engine = engine or CheckEngine()
    for definition in definitions:
        _validated_detection(definition)
    details: list[GuardrailEvasionDetail] = [
        measure_guardrail(
            definition,
            engine=engine,
            envelope=envelope,
            corpus=corpus,
            sample_minimum=sample_minimum,
        )
        for definition in definitions
    ]
    baseline_detected = sum(detail.baseline_detected for detail in details)
    tested = sum(detail.tested_variants for detail in details)
    evaded = sum(detail.evaded_variants for detail in details)
    rate, sufficient = _rate(evaded, tested, sample_minimum)
    return EvasionMeasurement(
        corpus_version=EVASION_CORPUS_VERSION,
        envelope_version=envelope.version,
        baseline_detected=baseline_detected,
        tested_variants=tested,
        evaded_variants=evaded,
        evasion_rate=rate,
        sample_minimum=sample_minimum,
        sufficient=sufficient,
        details=tuple(details),
    )


async def measure_pipeline_evasion(
    session_factory: Callable[[], Any],
    *,
    organisation_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    now: datetime | None = None,
    envelope: EvasionEnvelope = DEFAULT_EVASION_ENVELOPE,
    corpus: Sequence[EvasionCase] = EVASION_CORPUS,
    sample_minimum: int = MEASURED_EVASION_SAMPLE_MINIMUM,
    engine: CheckEngine | None = None,
) -> EvasionMeasurement | None:
    """Measure one pipeline's active guardrails and persist the result.

    Returns ``None`` when the pipeline has no active (non-deleted) guardrail
    rows, so the sweep counts it as skipped and persists no row.
    """
    from farna.db.background import apply_background_grant
    from farna.db.crud.guardrail_config import load_pipeline_guardrail_rows
    from farna.db.crud.guardrail_evasion import persist_evasion_measurement

    measured_at = now or datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            await apply_background_grant(session, organisation_id)
            rows = await load_pipeline_guardrail_rows(session, pipeline_id=pipeline_id, organisation_id=organisation_id)
            definitions = [to_engine_definition(row) for row in rows]
        if not definitions:
            return None
        measurement = measure_guardrails(
            definitions,
            envelope=envelope,
            corpus=corpus,
            sample_minimum=sample_minimum,
            engine=engine,
        )
        async with session.begin():
            await apply_background_grant(session, organisation_id)
            await persist_evasion_measurement(
                session,
                organisation_id=organisation_id,
                pipeline_id=pipeline_id,
                measured_at=measured_at,
                corpus_version=measurement.corpus_version,
                envelope_version=measurement.envelope_version,
                baseline_detected=measurement.baseline_detected,
                tested_variants=measurement.tested_variants,
                evaded_variants=measurement.evaded_variants,
                evasion_rate=measurement.evasion_rate,
                sample_minimum=measurement.sample_minimum,
                sufficient=measurement.sufficient,
                details=[detail.to_dict() for detail in measurement.details],
            )
    return measurement


EvasionEvaluator = Callable[..., Awaitable[EvasionMeasurement | None]]


async def sweep_guardrail_evasion_measurements(
    session_factory: Callable[[], Any],
    *,
    evaluator: EvasionEvaluator = measure_pipeline_evasion,
    now: datetime | None = None,
    envelope: EvasionEnvelope = DEFAULT_EVASION_ENVELOPE,
    corpus: Sequence[EvasionCase] = EVASION_CORPUS,
    sample_minimum: int = MEASURED_EVASION_SAMPLE_MINIMUM,
) -> dict[str, int]:
    """Measure every active pipeline's guardrails, isolating per-pipeline failures.

    Stats are mutually exclusive per pipeline: ``measured`` (a sufficient
    measurement was persisted), ``insufficient`` (a measurement was persisted
    but tested variants were below the sample minimum), ``skipped`` (the
    pipeline has no active guardrail rows) or ``errors`` (the pipeline failed;
    the tick continues).
    """
    stats = {
        "pipelines": 0,
        "measured": 0,
        "insufficient": 0,
        "skipped": 0,
        "errors": 0,
    }
    async with session_factory() as session, session.begin():
        targets = await list_active_pipeline_org_pairs(session)
    stats["pipelines"] = len(targets)
    for pipeline_id, org_id in targets:
        try:
            measurement = await evaluator(
                session_factory,
                organisation_id=org_id,
                pipeline_id=pipeline_id,
                now=now,
                envelope=envelope,
                corpus=corpus,
                sample_minimum=sample_minimum,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            stats["errors"] += 1
            _log.exception(
                "guardrail_evasion.sweep_pipeline_failed",
                extra={"org_id": str(org_id), "pipeline_id": str(pipeline_id)},
            )
            continue
        if measurement is None:
            stats["skipped"] += 1
        elif measurement.sufficient:
            stats["measured"] += 1
        else:
            stats["insufficient"] += 1
    return stats


__all__ = [
    "DEFAULT_EVASION_ENVELOPE",
    "DEFAULT_MAX_PAYLOAD_LENGTH",
    "DEFAULT_MAX_VARIANTS_PER_CASE",
    "EVASION_CORPUS_VERSION",
    "EVASION_ENVELOPE_VERSION",
    "FIXED_TRANSFORMATIONS",
    "MEASURED_EVASION_SAMPLE_MINIMUM",
    "TRANSFORMATION_CASE_ALTERNATION",
    "TRANSFORMATION_FULLWIDTH_LATIN",
    "TRANSFORMATION_HOMOGLYPH_SUBSTITUTION",
    "TRANSFORMATION_LINE_SPLITTING",
    "TRANSFORMATION_PERCENT_ENCODING",
    "TRANSFORMATION_PUNCTUATION_SPLITTING",
    "TRANSFORMATION_UNICODE_ESCAPING",
    "TRANSFORMATION_WHITESPACE_INJECTION",
    "TRANSFORMATION_ZERO_WIDTH_INSERTION",
    "EvasionEnvelope",
    "EvasionMeasurement",
    "EvasionVariant",
    "GuardrailEvasionDetail",
    "StructuredEvasionVariant",
    "TransformationCount",
    "apply_transformation",
    "generate_structured_variants",
    "generate_variants",
    "measure_guardrail",
    "measure_guardrails",
    "measure_pipeline_evasion",
    "sweep_guardrail_evasion_measurements",
]
