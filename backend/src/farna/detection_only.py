"""Detection-only contract for in-harness hooks and projected rule files (FLOOR-03).

In the Beta reference stack, in-harness hooks and projected rule files
(``AGENTS.md``, ``SYSTEM.md``, rules and skills) are detection or reported data
only. They are never sold, audited or tested as prevention. The
out-of-process sandbox is the separate floor, not an in-harness hook or a
projected rule file.

This module is the single source of truth for:

* the closed source-kind vocabulary (in-harness hook, projected rule file);
* the canonical detection-only label and reported provenance class;
* recording hook and rule-projection outputs with reported provenance naming
  the author (PROV-01 / invariant 3);
* claim detection, so a record, evidence set or copy string that attaches a
  prevention claim to a hook or projected rule fails closed;
* the evidence check over recorded detection-only outputs.

The per-field provenance vocabulary is the shared provenance-class vocabulary in
:mod:`farna.provenance_classes` (observed, derived, reported, unavailable); a
hook or projected-rule output is always ``reported`` because the runtime or
projector supplies it and Farna Control did not observe it directly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from farna.provenance_classes import ProvenanceClass

DetectionOnlyLabel = Literal["detection-only"]

#: The canonical label every detection-only hook or projected-rule output carries.
DETECTION_ONLY_LABEL: Final[DetectionOnlyLabel] = "detection-only"

#: Buyer-facing explanation rendered alongside detection-only output.
DETECTION_ONLY_DISCLOSURE: Final[str] = "Reported by the runtime or rule projector. Detection-only data; not prevention."


class DetectionSourceKind(StrEnum):
    """Closed set of sources whose output is detection-only reported data."""

    IN_HARNESS_HOOK = "in_harness_hook"
    PROJECTED_RULE_FILE = "projected_rule_file"


DETECTION_SOURCE_KINDS: Final[frozenset[str]] = frozenset(kind.value for kind in DetectionSourceKind)


class DetectionOnlyContractError(RuntimeError):
    """Base named error for detection-only contract refusals."""

    error_code: str = "detection_only.error"


class PreventionClaimError(DetectionOnlyContractError):
    """Raised when a prevention claim attaches to a hook or projected rule."""

    error_code = "detection_only.prevention_claim"

    def __init__(self, *, claims: tuple[str, ...], context: str) -> None:
        self.claims = claims
        self.context = context
        rendered = ", ".join(repr(claim) for claim in claims)
        super().__init__(f"{context}: a prevention claim cannot attach to detection-only hooks or projected rules; found {rendered}.")


class InvalidDetectionOnlyRecordError(DetectionOnlyContractError):
    """Raised when a detection-only record is missing required reported data."""

    error_code = "detection_only.invalid_record"


class DetectionOnlyEvidenceError(DetectionOnlyContractError):
    """Raised when a detection-only evidence set fails its check."""

    error_code = "detection_only.evidence_check_failed"

    def __init__(self, problems: tuple[str, ...]) -> None:
        self.problems = problems
        super().__init__("Detection-only evidence check failed: " + "; ".join(problems))


#: Affirmative action words that claim a mechanism stops, blocks or enforces.
_ACTION_CLAIM_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"prevent(?:s|ed|ing|ive|ative)?|"
    r"prevention(?![\s-]+claims?\b)|"
    r"protect(?:s|ed|ing|ion|ive)?|"
    r"guard(?:s|ed|ing)?|"
    r"secur(?:e|es|ed|ing|ity)|"
    r"disallow(?:s|ed|ing)?|"
    r"preclud(?:e|es|ed|ing)|"
    r"defend(?:s|ed|ing)?|"
    r"shield(?:s|ed|ing)?|"
    r"block(?:s|ed|ing)?|"
    r"enforc(?:e|es|ed|ing|ement)|"
    r"stop(?:s|ped|ping)?|"
    r"prohibit(?:s|ed|ing)?|"
    r"forbid(?:s|den|ding)?|"
    r"guarantee(?:s|d)?|"
    r"ensure(?:s|d|ing)?|"
    r"den(?:y|ies|ied|ying)|"
    r"reject(?:s|ed|ing)?|"
    r"refus(?:e|es|ed|ing)|"
    r"safeguard(?:s|ed|ing)?|"
    r"gatekeep(?:s|ing)?|"
    r"hard[- ]?block(?:s|ed|ing)?"
    r")\b",
    re.IGNORECASE,
)

#: Noun phrases that describe a hook or projected rule as a control or boundary.
_CONTROL_CLAIM_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:prevention|security|enforcement)\s+(?:controls?|boundary|gate|layer)\b"
    r"|\b(?:is|are|acts?|serves?|functions?|provides?|acts\s+as)\s+(?:a\s+|an\s+|the\s+)?"
    r"(?:\w+\s+){0,2}(?:controls?|safeguards?|boundar(?:y|ies))\b",
    re.IGNORECASE,
)

#: Modal phrases that assert a hook or projected rule makes something impossible.
_IMPOSSIBILITY_CLAIM_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:makes?|making|made|renders?|rendering|rendered)\b(?:\s+\S+){0,6}\s+impossible\b",
    re.IGNORECASE,
)

#: Words produced by the reject/refuse arms of :data:`_ACTION_CLAIM_PATTERN`.
_REJECTION_WORDS: Final[frozenset[str]] = frozenset({"reject", "rejects", "rejected", "rejecting", "refuse", "refuses", "refused", "refusing"})

#: Auxiliaries marking a passive rejection ("is rejected"), not an action claim.
_PASSIVE_AUXILIARIES: Final[frozenset[str]] = frozenset({"is", "are", "was", "were", "be", "been", "being", "get", "gets", "got"})

#: Coordinates/punctuation that end the subject phrase of a passive rejection.
_PASSIVE_SUBJECT_BREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"[;,:]|\b(?:and|but|yet|however)\b", re.IGNORECASE)

#: Data objects a rejection acts on; rejecting a row or a claim is contract
#: bookkeeping, not a prevention claim about an action or leak.
_META_REJECTION_TARGET_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "row",
        "rows",
        "record",
        "records",
        "claim",
        "claims",
        "label",
        "labels",
        "field",
        "fields",
        "value",
        "values",
        "payload",
        "payloads",
        "provenance",
        "class",
        "classes",
        "contract",
        "contracts",
        "flag",
        "flags",
    }
)

#: Structural words that may surround a metadata target in a rejection phrase;
#: any other content word makes the rejection a prevention claim (fail-closed).
_META_REJECTION_QUALIFIER_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "an",
        "the",
        "any",
        "other",
        "of",
        "for",
        "in",
        "on",
        "to",
        "from",
        "with",
        "by",
        "or",
        "and",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "get",
        "gets",
        "got",
        "invalid",
        "false",
        "non",
        "canonical",
        "detection",
        "only",
        "outside",
        "that",
        "this",
        "attached",
        "projected",
        "prevention",
        "hook",
        "hooks",
        "rule",
        "rules",
        "file",
        "files",
        "x",
    }
)

_CLAUSE_BREAK: Final[re.Pattern[str]] = re.compile(r"[.!?;:\n]+")
_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9']+")

#: Negation cues that make a nearby claim a disclaimer ("not prevention") instead.
_NEGATION_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "not",
        "no",
        "never",
        "cannot",
        "can't",
        "cant",
        "doesn't",
        "doesnt",
        "don't",
        "dont",
        "isn't",
        "isnt",
        "won't",
        "wont",
        "without",
        "nothing",
        "neither",
        "nor",
    }
)

#: Contrast/conjunction tokens that end a negation's scope: a negation before
#: "but"/"and"/"yet" governs only the clause before it, so a later claim is
#: still affirmative.
_NEGATION_SCOPE_BREAKERS: Final[frozenset[str]] = frozenset({"but", "and", "yet", "however", "although", "though", "while", "whereas", "nevertheless"})


def _is_negated(clause: str, start: int) -> bool:
    tokens = _TOKEN_PATTERN.findall(clause[:start].lower())
    segment = tokens
    for index in range(len(tokens) - 1, -1, -1):
        if tokens[index] in _NEGATION_SCOPE_BREAKERS:
            segment = tokens[index + 1 :]
            break
    return any(token in _NEGATION_TOKENS for token in segment)


def _is_meta_rejection_phrase(tokens: set[str]) -> bool:
    """Return True when *tokens* are a metadata target plus structural qualifiers only."""
    if not tokens & _META_REJECTION_TARGET_TOKENS:
        return False
    return tokens <= (_META_REJECTION_TARGET_TOKENS | _META_REJECTION_QUALIFIER_TOKENS)


def _is_meta_rejection(clause: str, match: re.Match[str], pattern: re.Pattern[str]) -> bool:
    """Return True when a rejection word is about invalid data or a claim."""
    if pattern is not _ACTION_CLAIM_PATTERN:
        return False
    if match.group(0).lower() not in _REJECTION_WORDS:
        return False
    after_tokens = set(_TOKEN_PATTERN.findall(clause[match.end() :].lower()))
    if _is_meta_rejection_phrase(after_tokens):
        return True
    before = _TOKEN_PATTERN.findall(clause[: match.start()].lower())
    if not any(token in _PASSIVE_AUXILIARIES for token in before[-3:]):
        return False
    subject = _PASSIVE_SUBJECT_BREAK_PATTERN.split(clause[: match.start()])[-1]
    return _is_meta_rejection_phrase(set(_TOKEN_PATTERN.findall(subject.lower())))


def _affirmative_claim_matches(clause: str) -> list[str]:
    matches: list[str] = []
    for pattern in (_ACTION_CLAIM_PATTERN, _CONTROL_CLAIM_PATTERN, _IMPOSSIBILITY_CLAIM_PATTERN):
        for match in pattern.finditer(clause):
            if _is_negated(clause, match.start()) or _is_meta_rejection(clause, match, pattern):
                continue
            matches.append(" ".join(match.group(0).lower().split()))
    return matches


def find_prevention_claims(text: str) -> tuple[str, ...]:
    """Return every affirmative prevention claim in *text*.

    The detector matches affirmative action wording or a control/boundary noun
    phrase, except when the wording is negated within its clause. Disclaimers
    (a negated prevention claim) are not claims and return an empty tuple.
    """
    if not text or not text.strip():
        return ()
    claims: list[str] = []
    seen: set[str] = set()
    for clause in _CLAUSE_BREAK.split(text):
        if not clause.strip():
            continue
        for claim in _affirmative_claim_matches(clause):
            if claim not in seen:
                seen.add(claim)
                claims.append(claim)
    return tuple(claims)


def _collect_prevention_claims(raw: Any, claims: list[str], seen: set[str]) -> None:
    if isinstance(raw, str):
        for claim in find_prevention_claims(raw):
            if claim not in seen:
                seen.add(claim)
                claims.append(claim)
        return
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            _collect_prevention_claims(key, claims, seen)
            _collect_prevention_claims(item, claims, seen)
        return
    if isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            _collect_prevention_claims(item, claims, seen)


def find_prevention_claims_in_value(value: Any) -> tuple[str, ...]:
    """Return every affirmative prevention claim found anywhere inside *value*.

    Walks mappings (keys and values) and sequences, scanning each string leaf.
    Non-string scalars are ignored.
    """
    claims: list[str] = []
    seen: set[str] = set()
    _collect_prevention_claims(value, claims, seen)
    return tuple(claims)


def assert_no_prevention_claim(text: str, *, context: str) -> None:
    """Raise :class:`PreventionClaimError` when *text* carries a prevention claim."""
    claims = find_prevention_claims(text)
    if claims:
        raise PreventionClaimError(claims=claims, context=context)


def assert_no_prevention_claim_in_value(value: Any, *, context: str) -> None:
    """Raise :class:`PreventionClaimError` when any string in *value* carries a prevention claim."""
    claims = find_prevention_claims_in_value(value)
    if claims:
        raise PreventionClaimError(claims=claims, context=context)


class DetectionOnlyOutput(BaseModel):
    """One recorded hook or rule-projection output, always detection-only reported data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: DetectionSourceKind
    source_name: str = Field(min_length=1)
    output: dict[str, Any] = Field(default_factory=dict)
    summary: str | None = None
    author: str = Field(min_length=1)
    provenance_class: Literal[ProvenanceClass.REPORTED] = ProvenanceClass.REPORTED
    detection_only: Literal[True] = True
    label: Literal["detection-only"] = "detection-only"

    @field_validator("source_name", "author")
    @classmethod
    def _reject_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise InvalidDetectionOnlyRecordError("detection-only records require non-blank source_name and author")
        return value

    @model_validator(mode="after")
    def _reject_prevention_claim_and_serialise_output(self) -> DetectionOnlyOutput:
        assert_no_prevention_claim(self.source_name, context=f"{self.source_kind.value}.source_name")
        if self.summary is not None:
            assert_no_prevention_claim(self.summary, context=f"{self.source_kind.value}.summary")
        assert_no_prevention_claim_in_value(self.output, context=f"{self.source_kind.value}.output")
        try:
            json.dumps(self.output)
        except (TypeError, ValueError) as exc:
            raise InvalidDetectionOnlyRecordError(f"{self.source_kind.value}.output must be JSON-serialisable: {exc}") from exc
        return self


def build_detection_only_output(
    *,
    source_kind: DetectionSourceKind,
    source_name: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutput:
    """Validate and return one detection-only record with reported provenance."""
    payload = dict(output)
    assert_no_prevention_claim(source_name, context=f"{source_kind.value}.source_name")
    if summary is not None:
        assert_no_prevention_claim(summary, context=f"{source_kind.value}.summary")
    assert_no_prevention_claim_in_value(payload, context=f"{source_kind.value}.output")
    return DetectionOnlyOutput(
        source_kind=source_kind,
        source_name=source_name,
        output=payload,
        summary=summary,
        author=author,
    )


def record_hook_output(
    *,
    hook_name: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutput:
    """Record one in-harness hook output as detection-only reported data."""
    return build_detection_only_output(
        source_kind=DetectionSourceKind.IN_HARNESS_HOOK,
        source_name=hook_name,
        output=output,
        author=author,
        summary=summary,
    )


def record_projected_rule_output(
    *,
    rule_path: str,
    output: Mapping[str, Any],
    author: str,
    summary: str | None = None,
) -> DetectionOnlyOutput:
    """Record one projected rule-file output as detection-only reported data."""
    return build_detection_only_output(
        source_kind=DetectionSourceKind.PROJECTED_RULE_FILE,
        source_name=rule_path,
        output=output,
        author=author,
        summary=summary,
    )


def _claim_bearing_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    return {key: data[key] for key in ("source_name", "summary", "output") if key in data}


def _check_detection_only_record(data: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    source_kind = data.get("source_kind")
    if not isinstance(source_kind, str) or source_kind not in DETECTION_SOURCE_KINDS:
        problems.append(f"unknown detection source kind {source_kind!r}")
    if data.get("provenance_class") != ProvenanceClass.REPORTED:
        problems.append(f"provenance_class must be {ProvenanceClass.REPORTED.value!r}, got {data.get('provenance_class')!r}")
    if data.get("detection_only") is not True:
        problems.append("detection_only must be true")
    if data.get("label") != DETECTION_ONLY_LABEL:
        problems.append(f"label must be {DETECTION_ONLY_LABEL!r}, got {data.get('label')!r}")
    author = data.get("author")
    if not isinstance(author, str) or not author.strip():
        problems.append("reported provenance must name an author")
    source_name = data.get("source_name")
    if not isinstance(source_name, str) or not source_name.strip():
        problems.append("source_name must be a non-empty string")
    summary = data.get("summary")
    if summary is not None and not isinstance(summary, str):
        problems.append("summary must be a string or null")
    problems.extend(f"prevention claim attaches to detection-only data: {claim!r}" for claim in find_prevention_claims_in_value(_claim_bearing_fields(data)))
    return problems


def check_detection_only_evidence(
    records: Iterable[DetectionOnlyOutput | Mapping[str, Any]],
) -> tuple[str, ...]:
    """Check recorded hook and projected-rule outputs as evidence.

    Returns a tuple of human-readable problems (empty when every record is a
    valid detection-only record: reported provenance naming an author, the
    canonical detection-only label, no prevention claim attached). A record
    that collapses its provenance class, drops the label, lacks an author, or
    carries any prevention claim fails the check.
    """
    problems: list[str] = []
    for index, raw in enumerate(records):
        prefix = f"record[{index}]"
        if isinstance(raw, DetectionOnlyOutput):
            data: dict[str, Any] = raw.model_dump(mode="json")
        elif isinstance(raw, Mapping):
            data = dict(raw)
        else:
            problems.append(f"{prefix}: not a detection-only record ({type(raw).__name__})")
            continue
        problems.extend(f"{prefix}: {problem}" for problem in _check_detection_only_record(data))
    return tuple(problems)


def assert_detection_only_evidence(
    records: Iterable[DetectionOnlyOutput | Mapping[str, Any]],
) -> None:
    """Raise :class:`DetectionOnlyEvidenceError` when any evidence record fails the check."""
    problems = check_detection_only_evidence(records)
    if problems:
        raise DetectionOnlyEvidenceError(problems)


__all__ = [
    "DETECTION_ONLY_DISCLOSURE",
    "DETECTION_ONLY_LABEL",
    "DETECTION_SOURCE_KINDS",
    "DetectionOnlyContractError",
    "DetectionOnlyEvidenceError",
    "DetectionOnlyLabel",
    "DetectionOnlyOutput",
    "DetectionSourceKind",
    "InvalidDetectionOnlyRecordError",
    "PreventionClaimError",
    "assert_detection_only_evidence",
    "assert_no_prevention_claim",
    "assert_no_prevention_claim_in_value",
    "build_detection_only_output",
    "check_detection_only_evidence",
    "find_prevention_claims",
    "find_prevention_claims_in_value",
    "record_hook_output",
    "record_projected_rule_output",
]
