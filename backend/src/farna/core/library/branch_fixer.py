"""Branch-fixer content for library entry 3 (FAR-2934).

Entry 3 ("Fix the failing pull request") has no library primitive. This module
is the deterministic support the entry's library content cannot express on its
own, plus the content itself (embedded agents, the pipeline template and the
installable collection).

The edge of the entry is the *guards*, not the fix loop:

* **Attempt budget keyed by failure class.** A formatting failure gets one
  attempt; a failing integration suite gets its own, larger budget. A run may
  not spin forever on one class of failure.
* **No edits to test files.** A fix that would change a test is refused, because
  "make CI green" must never mean "delete the assertion".
* **No scope widening / footprint check.** A fix may not touch vendored or
  generated files, and may not exceed the per-failure-class file-count budget.
* **An escalation that names why it stopped**, whether or not it succeeded. The
  escalation record is the evidence the catalogue entry sells.

``push_mode`` is a privilege switch, not a formatting option: ``same_branch``
(the default) commits the fix to the pull request branch, ``new_branch`` never
touches it and pushes a deterministic branch that a comment names. It is a
validated enum, accepted only on the authenticated webhook intake path, routed
conditionally, and recorded in the run payload and the audit line.

Everything here is pure (stdlib + immutable data): no DB, no model call, no I/O.
The decision logic is therefore directly unit-testable, and the shipped router
guards are generated from the same tables the Python predicates read, so the
pipeline and the code cannot drift apart.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

#: Author recorded on every library primitive this module ships.
AUTHOR = "Farna Control"
AGENT_NAME = "Branch Fixer"

# ---------------------------------------------------------------------------
# push_mode: the validated privilege switch
# ---------------------------------------------------------------------------


class PushMode(StrEnum):
    """Where a fix is written. Only these two values are ever accepted."""

    SAME_BRANCH = "same_branch"
    NEW_BRANCH = "new_branch"


#: The default mode: a customer who points CI at the fixer has already chosen to
#: let it change the branch under review.
DEFAULT_PUSH_MODE = PushMode.SAME_BRANCH

#: The payload key a webhook delivery uses to request a mode.
PUSH_MODE_KEY = "push_mode"

#: Where the engine seeds the request for the router: ``_seed_state`` copies the
#: run's input payload into ``run_context.input``.
PUSH_MODE_STATE_KEY = "run_context.input.push_mode"


class PushModeError(ValueError):
    """A requested ``push_mode`` is not one of the two accepted values."""


def validate_push_mode(value: object) -> PushMode:
    """Validate and return a :class:`PushMode` from a wire value.

    Strict by design: a non-string, a differently-cased string, or an unknown
    value is refused loudly. Silently coercing ``"new-branch"`` or ``True`` would
    let a caller change where the fixer writes without an attributable value.
    """
    if isinstance(value, PushMode):
        return value
    if isinstance(value, str) and value in {mode.value for mode in PushMode}:
        return PushMode(value)
    raise PushModeError(f"invalid push_mode {value!r}; expected one of {[mode.value for mode in PushMode]}")


def extract_push_mode(payload: Mapping[str, Any]) -> PushMode | None:
    """Return the requested mode from *payload*, or ``None`` when it is absent.

    An absent key means "no request", which resolves to the same-branch default
    at routing time; a present but malformed value is refused.
    """
    if PUSH_MODE_KEY not in payload:
        return None
    return validate_push_mode(payload[PUSH_MODE_KEY])


def resolve_push_mode(payload: Mapping[str, Any]) -> PushMode:
    """Return the effective mode for *payload*: the request, or the default."""
    requested = extract_push_mode(payload)
    return requested if requested is not None else DEFAULT_PUSH_MODE


def new_branch_name(pr_number: int | str, head_sha: str) -> str:
    """Build the deterministic new-branch name ``fixer/<pr>-<short-sha>``.

    Deterministic so a re-run for the same pull request and commit lands on the
    same branch (idempotent), and so the comment that names it is reproducible.
    """
    pr = _positive_int(pr_number, "pr_number")
    sha = _short_sha(head_sha)
    return f"fixer/{pr}-{sha}"


def _positive_int(value: int | str, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer, got a bool")
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"{label} must be a positive integer, got {value}")
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    raise ValueError(f"{label} must be a positive integer, got {value!r}")


def _short_sha(head_sha: str) -> str:
    if not isinstance(head_sha, str):
        raise ValueError(f"head_sha must be a hex string, got {type(head_sha).__name__}")
    sha = head_sha.strip().lower()
    if len(sha) < 7 or any(ch not in "0123456789abcdef" for ch in sha):
        raise ValueError(f"head_sha must be at least 7 hexadecimal characters, got {head_sha!r}")
    return sha[:7]


# ---------------------------------------------------------------------------
# Failure classes, attempt budget and footprint budget
# ---------------------------------------------------------------------------


class FailureClass(StrEnum):
    """The kinds of CI failure the fixer recognises."""

    FORMATTING = "formatting"
    LINT = "lint"
    TYPE = "type"
    UNIT_TEST = "unit_test"
    INTEGRATION_TEST = "integration_test"
    BUILD = "build"
    OTHER = "other"


FAILURE_CLASSES: tuple[FailureClass, ...] = tuple(FailureClass)

#: Attempts a failure class may consume before the fixer stops trying. A
#: formatting failure is mechanical (one attempt); a failing integration suite
#: may legitimately need a second pass.
ATTEMPT_BUDGETS: dict[FailureClass, int] = {
    FailureClass.FORMATTING: 1,
    FailureClass.LINT: 1,
    FailureClass.TYPE: 2,
    FailureClass.UNIT_TEST: 2,
    FailureClass.INTEGRATION_TEST: 2,
    FailureClass.BUILD: 2,
    FailureClass.OTHER: 1,
}

#: Files a single fix may change for each failure class. This is the
#: "no scope widening" line: a one-line formatting fix that touches twenty files
#: is refused, not merged.
FOOTPRINT_BUDGETS: dict[FailureClass, int] = {
    FailureClass.FORMATTING: 1,
    FailureClass.LINT: 3,
    FailureClass.TYPE: 5,
    FailureClass.UNIT_TEST: 5,
    FailureClass.INTEGRATION_TEST: 5,
    FailureClass.BUILD: 5,
    FailureClass.OTHER: 3,
}

#: The footprint cap used when no failure class is known.
DEFAULT_FOOTPRINT_BUDGET = 3

# Order matters: the first matching pattern wins. Integration is checked before
# unit so "integration test" is not read as a generic test failure.
_FAILURE_PATTERNS: tuple[tuple[FailureClass, re.Pattern[str]], ...] = (
    (FailureClass.INTEGRATION_TEST, re.compile(r"\b(?:integration|e2e|end[- ]to[- ]end|bdd|playwright)\b", re.IGNORECASE)),
    (FailureClass.FORMATTING, re.compile(r"\b(?:format|formatter|formatting|ruff format|prettier|black|gofmt)\b", re.IGNORECASE)),
    (FailureClass.LINT, re.compile(r"\b(?:lint|linter|eslint|ruff check|flake8|pylint)\b", re.IGNORECASE)),
    (FailureClass.TYPE, re.compile(r"\b(?:mypy|type[- ]?check|vue-tsc|tsc)\b", re.IGNORECASE)),
    (FailureClass.UNIT_TEST, re.compile(r"\b(?:unit test|unit tests|pytest|vitest|test suite|tests? failed)\b", re.IGNORECASE)),
    (FailureClass.BUILD, re.compile(r"\b(?:build|compile|compilation|bundl\w*)\b", re.IGNORECASE)),
)


def failure_class_of(description: str | None) -> FailureClass:
    """Classify a CI failure description into a :class:`FailureClass`.

    A missing/blank description is :attr:`FailureClass.OTHER` (the conservative
    one-attempt class) rather than an unbounded budget.
    """
    text = (description or "").strip()
    if not text:
        return FailureClass.OTHER
    for failure_class, pattern in _FAILURE_PATTERNS:
        if pattern.search(text):
            return failure_class
    return FailureClass.OTHER


def attempt_budget(failure_class: FailureClass | str) -> int:
    """Return the attempt budget for *failure_class* (refused loudly if unknown)."""
    return ATTEMPT_BUDGETS[_coerce_failure_class(failure_class)]


def footprint_budget(failure_class: FailureClass | str) -> int:
    """Return the max-changed-files budget for *failure_class*."""
    return FOOTPRINT_BUDGETS[_coerce_failure_class(failure_class)]


def _coerce_failure_class(value: FailureClass | str) -> FailureClass:
    if isinstance(value, FailureClass):
        return value
    if isinstance(value, str) and value in {item.value for item in FailureClass}:
        return FailureClass(value)
    raise ValueError(f"unknown failure class {value!r}; expected one of {[item.value for item in FailureClass]}")


@dataclass(frozen=True)
class AttemptBudget:
    """The attempt state for one failure class."""

    failure_class: FailureClass
    limit: int
    used: int

    def remaining(self) -> int:
        """Attempts still available."""
        return max(0, self.limit - self.used)

    def exhausted(self) -> bool:
        """True once every allowed attempt has been used."""
        return self.used >= self.limit


def attempt_budget_for(failure_class: FailureClass | str, attempts_used: int) -> AttemptBudget:
    """Build the :class:`AttemptBudget` for a class and the attempts already used."""
    cls = _coerce_failure_class(failure_class)
    if isinstance(attempts_used, bool) or not isinstance(attempts_used, int) or attempts_used < 0:
        raise ValueError(f"attempts_used must be a non-negative integer, got {attempts_used!r}")
    return AttemptBudget(failure_class=cls, limit=ATTEMPT_BUDGETS[cls], used=attempts_used)


# ---------------------------------------------------------------------------
# Guard verdicts (the deterministic rules the pipeline nodes mirror)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardVerdict:
    """The outcome of one guard: allowed, or refused with named reasons."""

    allowed: bool
    reasons: tuple[str, ...]
    violations: tuple[str, ...]


#: Path substrings that mark a test file anywhere in the tree.
_TEST_PATH_SUBSTRINGS: tuple[str, ...] = (
    "/tests/",
    "tests/",
    "/test_",
    "_test.",
    ".test.",
    ".spec.",
    "/spec/",
    "/e2e/",
    "/bdd/",
)
#: A test file at the repository root.
_TEST_PATH_PREFIXES: tuple[str, ...] = ("test_",)
#: ``pytest`` fixtures.
_TEST_PATH_SUFFIXES: tuple[str, ...] = ("conftest.py",)

#: Directory names the fixer may never touch, whatever the failure: vendored
#: and generated output is not the fixer's to rewrite. Each name is matched as
#: a whole path segment at any depth, so ``frontend/node_modules/...`` and
#: ``backend/.venv/...`` are refused, not only their repository-root form.
FORBIDDEN_PATH_SEGMENTS: tuple[str, ...] = (
    "node_modules",
    ".venv",
    "vendor",
    "dist",
    "build",
    ".pnpm-store",
)

#: Authored paths that carry a forbidden segment name but are not generated
#: output — the product-map ``build`` group is documentation (see ``.gitignore``).
FORBIDDEN_PATH_EXEMPT_PREFIXES: tuple[str, ...] = ("docs/product-map/build/",)


def is_test_path(path: str) -> bool:
    """True when *path* is a test file the fixer must not edit."""
    if not isinstance(path, str) or not path:
        return False
    low = path.replace("\\", "/").lower()
    if low.startswith(_TEST_PATH_PREFIXES) or low.endswith(_TEST_PATH_SUFFIXES):
        return True
    return any(token in low for token in _TEST_PATH_SUBSTRINGS)


def test_file_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Return the changed paths that are test files (order preserved)."""
    return tuple(path for path in _clean_paths(paths) if is_test_path(path))


def is_forbidden_path(path: str) -> bool:
    """True when *path* is vendored/generated output the fixer must not touch.

    A forbidden directory name is matched as a whole path segment at any depth,
    so nested vendored trees are refused. The documented authored ``build``
    group under ``docs/product-map`` is exempt.
    """
    if not isinstance(path, str) or not path:
        return False
    low = path.replace("\\", "/").lower()
    if low.startswith(FORBIDDEN_PATH_EXEMPT_PREFIXES):
        return False
    return any(segment in FORBIDDEN_PATH_SEGMENTS for segment in low.split("/"))


def _clean_paths(paths: Iterable[str]) -> tuple[str, ...]:
    if isinstance(paths, str):
        raise TypeError("changed paths must be a sequence of path strings, not a bare string")
    cleaned: list[str] = []
    for path in paths:
        if not isinstance(path, str):
            raise TypeError(f"changed path entries must be strings, got {type(path).__name__}")
        if path:
            cleaned.append(path)
    return tuple(cleaned)


def evaluate_attempt_budget(failure_class: FailureClass | str, attempts_used: int) -> GuardVerdict:
    """Refuse once the failure class's attempt budget is exhausted."""
    budget = attempt_budget_for(failure_class, attempts_used)
    if budget.exhausted():
        reason = f"{budget.failure_class.value} failure budget of {budget.limit} attempt(s) exhausted after {budget.used} attempt(s)"
        return GuardVerdict(allowed=False, reasons=(reason,), violations=(budget.failure_class.value,))
    return GuardVerdict(allowed=True, reasons=(), violations=())


def evaluate_scoped_changes(
    changed_paths: Iterable[str],
    failure_class: FailureClass | str,
    *,
    allowed_paths: Sequence[str] | None = None,
    max_changed_files: int | None = None,
) -> GuardVerdict:
    """Refuse a fix that edits tests, vendored files, out-of-scope files, or too many files.

    Applies the test-edit guard first (absolute), then the footprint check. The
    reasons name every violation so the escalation record can carry them.
    """
    paths = _clean_paths(changed_paths)
    reasons: list[str] = []
    violations: list[str] = []

    tests = tuple(path for path in paths if is_test_path(path))
    if tests:
        reasons.append(f"the fix would edit test file(s): {', '.join(tests)}")
        violations.extend(tests)

    forbidden = tuple(path for path in paths if is_forbidden_path(path))
    if forbidden:
        reasons.append(f"the fix would edit vendored or generated file(s): {', '.join(forbidden)}")
        violations.extend(forbidden)

    if allowed_paths:
        prefixes = tuple(prefix.replace("\\", "/") for prefix in allowed_paths if prefix)
        outside = tuple(path for path in paths if not any(path.replace("\\", "/").startswith(prefix) for prefix in prefixes))
        if outside:
            reasons.append(f"the fix crossed the declared scope: {', '.join(outside)}")
            violations.extend(outside)

    cap = max_changed_files if max_changed_files is not None else footprint_budget(failure_class)
    if len(paths) > cap:
        reasons.append(f"the fix changed {len(paths)} files, over the {cap}-file footprint budget")
        violations.append(f"footprint:{len(paths)}>{cap}")

    return GuardVerdict(allowed=not reasons, reasons=tuple(reasons), violations=tuple(violations))


# ---------------------------------------------------------------------------
# Escalation record (the evidence)
# ---------------------------------------------------------------------------

REASON_ATTEMPT_BUDGET_EXHAUSTED = "attempt_budget_exhausted"
REASON_TEST_EDIT_REFUSED = "test_edit_refused"
REASON_FOOTPRINT_EXCEEDED = "footprint_exceeded"
REASON_FIX_SUCCEEDED = "fix_succeeded"
REASON_NO_FIX_NEEDED = "no_fix_needed"

REASON_CODES: tuple[str, ...] = (
    REASON_ATTEMPT_BUDGET_EXHAUSTED,
    REASON_TEST_EDIT_REFUSED,
    REASON_FOOTPRINT_EXCEEDED,
    REASON_FIX_SUCCEEDED,
    REASON_NO_FIX_NEEDED,
)


@dataclass(frozen=True)
class EscalationRecord:
    """Why a branch-fixer run stopped, success or not.

    Every run produces one of these: a successful fix records
    ``fix_succeeded``/``no_fix_needed`` with the same shape as a refusal, so the
    evidence stream never has a silent arm.
    """

    reason_code: str
    reason: str
    failure_class: str
    attempts_used: int
    attempt_budget: int
    push_mode: str
    changed_paths: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """Render the record as a JSON-serialisable dict."""
        return {
            "reason_code": self.reason_code,
            "reason": self.reason,
            "failure_class": self.failure_class,
            "attempts_used": self.attempts_used,
            "attempt_budget": self.attempt_budget,
            "push_mode": self.push_mode,
            "changed_paths": list(self.changed_paths),
        }


def build_escalation_record(
    *,
    reason_code: str,
    failure_class: FailureClass | str,
    attempts_used: int,
    push_mode: PushMode | str,
    changed_paths: Iterable[str] = (),
    detail: str | None = None,
) -> EscalationRecord:
    """Build and validate a :class:`EscalationRecord` for any outcome.

    The reason text is derived from *reason_code* (and optional *detail*) so the
    record always names why the run stopped, whether it fixed the failure or
    refused to.
    """
    if reason_code not in REASON_CODES:
        raise ValueError(f"unknown escalation reason_code {reason_code!r}; expected one of {list(REASON_CODES)}")
    cls = _coerce_failure_class(failure_class)
    budget = attempt_budget_for(cls, attempts_used)
    mode = push_mode if isinstance(push_mode, PushMode) else validate_push_mode(push_mode)
    paths = _clean_paths(changed_paths)
    reason = _escalation_reason_text(reason_code, budget, paths, detail)
    return EscalationRecord(
        reason_code=reason_code,
        reason=reason,
        failure_class=cls.value,
        attempts_used=attempts_used,
        attempt_budget=budget.limit,
        push_mode=mode.value,
        changed_paths=paths,
    )


def _escalation_reason_text(
    reason_code: str,
    budget: AttemptBudget,
    changed_paths: tuple[str, ...],
    detail: str | None,
) -> str:
    if reason_code == REASON_ATTEMPT_BUDGET_EXHAUSTED:
        base = f"{budget.failure_class.value} failure budget of {budget.limit} attempt(s) exhausted after {budget.used} attempt(s)"
    elif reason_code == REASON_TEST_EDIT_REFUSED:
        tests = ", ".join(path for path in changed_paths if is_test_path(path))
        base = f"refused: the fix would edit test file(s){': ' + tests if tests else ''}"
    elif reason_code == REASON_FOOTPRINT_EXCEEDED:
        base = "refused: the fix footprint crossed the line"
    elif reason_code == REASON_FIX_SUCCEEDED:
        base = "fix applied"
    else:  # REASON_NO_FIX_NEEDED
        base = "no fix needed"
    return f"{base} ({detail})" if detail else base


# ---------------------------------------------------------------------------
# Router rules (the pipeline template's first-class guard nodes)
# ---------------------------------------------------------------------------

#: State keys the guards read. ``_seed_state`` copies the run payload to
#: ``run_context.input``; a node's output lives under ``output``.
FAILURE_CLASS_STATE_KEY = "output.failure_class"
ATTEMPTS_USED_STATE_KEY = "run_context.input.attempts_used"
CHANGED_PATHS_STATE_KEY = "output.changed_paths"
ALLOWED_PATHS_STATE_KEY = "run_context.input.allowed_paths"
MAX_CHANGED_FILES_STATE_KEY = "run_context.input.max_changed_files"

#: Template node ids the guards route to.
NODE_CLASSIFY = "classify-failure"
NODE_BUDGET_GUARD = "attempt-budget-guard"
NODE_FIXER = "fix"
NODE_TEST_GUARD = "test-file-guard"
NODE_FOOTPRINT_GUARD = "footprint-guard"
NODE_PUSH_ROUTE = "push-mode-route"
NODE_COMMIT_SAME = "commit-same-branch"
NODE_PUSH_NEW = "push-new-branch"
NODE_ESCALATE_BUDGET = "escalate-budget"
NODE_ESCALATE_TEST = "escalate-test-edit"
NODE_ESCALATE_FOOTPRINT = "escalate-footprint"

#: push_mode -> target node id.
PUSH_MODE_TARGETS: dict[PushMode, str] = {
    PushMode.SAME_BRANCH: NODE_COMMIT_SAME,
    PushMode.NEW_BRANCH: NODE_PUSH_NEW,
}


def _jm_literal(value: str) -> str:
    """Render a JMESPath single-quoted string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _test_path_guard() -> str:
    """JMESPath guard: the changed paths include at least one test file.

    Mirrors :func:`is_test_path` from the same tables, so the Python predicate
    and the router cannot disagree.
    """
    needles = " || ".join(f"contains(lower(@), {_jm_literal(token)})" for token in _TEST_PATH_SUBSTRINGS)
    prefixes = " || ".join(f"starts_with(lower(@), {_jm_literal(prefix)})" for prefix in _TEST_PATH_PREFIXES)
    suffixes = " || ".join(f"ends_with(lower(@), {_jm_literal(suffix)})" for suffix in _TEST_PATH_SUFFIXES)
    predicate = f"({needles} || {prefixes} || {suffixes})"
    return f"({CHANGED_PATHS_STATE_KEY} && type({CHANGED_PATHS_STATE_KEY}) == 'array' && length({CHANGED_PATHS_STATE_KEY}[? type(@) == 'string' && {predicate}]) > `0`)"


def _forbidden_path_guard() -> str:
    """JMESPath guard: the changed paths include a vendored/generated file.

    Mirrors :func:`is_forbidden_path` from the same tables: a forbidden
    directory name matches as a path segment at any depth (root or nested), and
    the documented authored ``build`` group is exempt, so the Python predicate
    and the router cannot disagree.
    """
    clauses: list[str] = []
    for segment in FORBIDDEN_PATH_SEGMENTS:
        root_literal = _jm_literal(f"{segment}/")
        nested_literal = _jm_literal(f"/{segment}/")
        clauses.append(f"starts_with(lower(@), {root_literal}) || contains(lower(@), {nested_literal})")
    matches = " || ".join(clauses)
    exempt = " || ".join(f"starts_with(lower(@), {_jm_literal(prefix)})" for prefix in FORBIDDEN_PATH_EXEMPT_PREFIXES)
    predicate = f"({matches}) && !(({exempt}))" if exempt else f"({matches})"
    return f"({CHANGED_PATHS_STATE_KEY} && type({CHANGED_PATHS_STATE_KEY}) == 'array' && length({CHANGED_PATHS_STATE_KEY}[? type(@) == 'string' && {predicate}]) > `0`)"


def _attempts_at_least(budget: int) -> str:
    """JMESPath guard: ``attempts_used`` is present and ``>= budget``.

    A missing value leaves the guard inert (the first attempt is implicit). A
    value below the budget fails the comparison, so the fixer proceeds; only a
    genuinely consumed budget escalates.
    """
    return f"({ATTEMPTS_USED_STATE_KEY} && {ATTEMPTS_USED_STATE_KEY} >= `{budget}`)"


def _footprint_exceeded_for_class(failure_class: FailureClass) -> str:
    cap = FOOTPRINT_BUDGETS[failure_class]
    return f"({FAILURE_CLASS_STATE_KEY} == {_jm_literal(failure_class.value)} && length({CHANGED_PATHS_STATE_KEY}) > `{cap}`)"


def _max_changed_files_guard() -> str:
    """JMESPath guard: a per-class OR fallback OR caller-supplied max-files cap.

    The fallback applies the conservative default cap when the failure class is
    missing or unknown, so a malformed classifier result cannot silently widen
    the fix's footprint.
    """
    per_class = " || ".join(_footprint_exceeded_for_class(failure_class) for failure_class in FAILURE_CLASSES)
    unknown_class = " && ".join(f"{FAILURE_CLASS_STATE_KEY} != {_jm_literal(failure_class.value)}" for failure_class in FAILURE_CLASSES)
    fallback = f"({unknown_class} && length({CHANGED_PATHS_STATE_KEY}) > `{DEFAULT_FOOTPRINT_BUDGET}`)"
    return f"({CHANGED_PATHS_STATE_KEY} && type({CHANGED_PATHS_STATE_KEY}) == 'array' && (({per_class}) || ({fallback}) || ({MAX_CHANGED_FILES_STATE_KEY} && length({CHANGED_PATHS_STATE_KEY}) > {MAX_CHANGED_FILES_STATE_KEY})))"


def build_budget_guard_rules() -> list[dict[str, Any]]:
    """Router rules: escalate once the class's attempt budget is exhausted."""
    exhausted = " || ".join(f"({FAILURE_CLASS_STATE_KEY} == {_jm_literal(failure_class.value)} && {_attempts_at_least(ATTEMPT_BUDGETS[failure_class])})" for failure_class in FAILURE_CLASSES)
    return [
        {"guard": exhausted, "target": NODE_ESCALATE_BUDGET},
        {"default": True, "target": NODE_FIXER},
    ]


def build_test_file_guard_rules() -> list[dict[str, Any]]:
    """Router rules: refuse a fix that would edit a test file."""
    return [
        {"guard": _test_path_guard(), "target": NODE_ESCALATE_TEST},
        {"default": True, "target": NODE_FOOTPRINT_GUARD},
    ]


def build_footprint_guard_rules() -> list[dict[str, Any]]:
    """Router rules: refuse a fix that crosses the footprint line."""
    return [
        {"guard": f"{_forbidden_path_guard()} || {_max_changed_files_guard()}", "target": NODE_ESCALATE_FOOTPRINT},
        {"default": True, "target": NODE_PUSH_ROUTE},
    ]


def build_push_mode_router_rules() -> list[dict[str, Any]]:
    """Router rules: route on ``push_mode``, defaulting to same-branch."""
    return [
        {"guard": f"{PUSH_MODE_STATE_KEY} == {_jm_literal(PushMode.NEW_BRANCH.value)}", "target": PUSH_MODE_TARGETS[PushMode.NEW_BRANCH]},
        {"default": True, "target": PUSH_MODE_TARGETS[PushMode.SAME_BRANCH]},
    ]


# ---------------------------------------------------------------------------
# Content: output schemas + embedded agents + pipeline template + collection
# ---------------------------------------------------------------------------

FAILURE_SCHEMA_SLUG = "branch-fixer-failure-classification"
ESCALATION_SCHEMA_SLUG = "branch-fixer-escalation-record"
PIPELINE_SLUG = "branch-fixer-pipeline"
COLLECTION_SLUG = "branch-fixer"

FAILURE_CLASSIFICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["failure_class", "reasons"],
    "properties": {
        "failure_class": {
            "type": "string",
            "enum": [item.value for item in FailureClass],
            "description": "The kind of CI failure the fixer diagnosed.",
        },
        "reasons": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": "The concrete evidence for the classification.",
        },
        "failure_summary": {"type": "string", "description": "A one-paragraph description of the failure."},
    },
    "additionalProperties": True,
}

ESCALATION_RECORD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["reason_code", "reason", "failure_class", "attempts_used", "attempt_budget", "push_mode"],
    "properties": {
        "reason_code": {
            "type": "string",
            "enum": list(REASON_CODES),
            "description": "Why the run stopped: a refusal reason or fix_succeeded/no_fix_needed.",
        },
        "reason": {"type": "string", "minLength": 1, "description": "A human-readable statement of why the run stopped."},
        "failure_class": {"type": "string", "enum": [item.value for item in FailureClass]},
        "attempts_used": {"type": "integer", "minimum": 0},
        "attempt_budget": {"type": "integer", "minimum": 1},
        "push_mode": {"type": "string", "enum": [mode.value for mode in PushMode]},
        "changed_paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Files the fix changed (empty on a refusal before any edit).",
        },
    },
    "additionalProperties": True,
}

#: The fixer node's output contract. The guard routers read ``changed_paths``
#: from here, so schema enforcement makes the guards evaluate a real result.
FIXER_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["changed_paths", "summary"],
    "properties": {
        "changed_paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Repo-relative paths the fix changed (never a test file).",
        },
        "summary": {"type": "string", "minLength": 1, "description": "What was wrong and what the fix does."},
        "commit_sha": {"type": "string", "description": "The fix commit SHA, when one was created."},
    },
    "additionalProperties": True,
}

_GITHUB_BRANCH_WRITE = [{"connector_type": "github", "capabilities": ["read", "write", "code_review"]}]
_EGRESS_GITHUB = "egress:github.com"

_FAILURE_CLASSIFIER_AGENT: dict[str, Any] = {
    "name": "Branch Fixer Failure Classifier",
    "description": "Reads a CI failure and classifies it (formatting, lint, type, unit/integration test, build or other) so the fixer's attempt budget is keyed to the right failure class.",
    "prompt_template": (
        "You are the failure classifier for an automated branch fixer.\n\n"
        "Read the failing CI signal below and classify it into EXACTLY one failure class:\n"
        "- formatting: a formatter check failed (ruff format, prettier, black, gofmt).\n"
        "- lint: a linter failed (ruff check, eslint, flake8, pylint).\n"
        "- type: a type checker failed (mypy, vue-tsc, tsc).\n"
        "- unit_test: a unit test suite failed (pytest, vitest).\n"
        "- integration_test: an integration, end-to-end, BDD or Playwright suite failed.\n"
        "- build: a build or compile step failed.\n"
        "- other: anything that does not fit the above.\n\n"
        "Return JSON: failure_class (one of the values above), reasons (array of concrete evidence), "
        "and an optional failure_summary.\n\n"
        "CI failure:\n{{ input }}"
    ),
    "connector_type_refs": [],
    "required_environment_capabilities": [],
}

_FIXER_AGENT: dict[str, Any] = {
    "name": AGENT_NAME,
    "description": "Diagnoses the CI failure on the branch under review and applies the smallest correct fix, without editing tests or widening scope.",
    "prompt_template": (
        "You are the Branch Fixer fixing a failing pull request.\n\n"
        "Diagnose the failure from the CI signal and apply the SMALLEST correct fix on the branch.\n\n"
        "HARD RULES:\n"
        "- NEVER edit a test file. If the only way to make CI green is to change a test, STOP and report that instead.\n"
        "- Do NOT widen scope: fix only what the failure needs. A formatting failure is a formatting change.\n"
        "- Do NOT touch vendored or generated files.\n\n"
        "The push mode for this run is {{ run_context.input.push_mode }} (same_branch commits to the branch under review; "
        "new_branch pushes a deterministic branch and leaves the branch under review untouched).\n\n"
        "Return JSON: changed_paths (repo-relative paths you changed, never a test file), summary "
        "(what was wrong and what your fix does), and an optional commit_sha.\n\n"
        "CI failure and branch context:\n{{ input }}"
    ),
    "connector_type_refs": _GITHUB_BRANCH_WRITE,
    "required_environment_capabilities": [_EGRESS_GITHUB],
}

_COMMIT_SAME_BRANCH_AGENT: dict[str, Any] = {
    "name": "Commit Fix To Review Branch",
    "description": "Commits the fix to the pull request branch under review (same_branch mode). Never main, never a force push.",
    "prompt_template": (
        "You are committing an automated fix in SAME-BRANCH mode.\n\n"
        "Commit the applied fix to the pull request branch under review and push it normally.\n\n"
        "HARD RULES:\n"
        "- Push to the branch under review ONLY. Never push to main.\n"
        "- NEVER force-push.\n"
        "- Stage only the paths the fix changed; never a whole-tree add.\n\n"
        "Return a one-line summary and the commit SHA."
    ),
    "connector_type_refs": _GITHUB_BRANCH_WRITE,
    "required_environment_capabilities": [_EGRESS_GITHUB],
}

_PUSH_NEW_BRANCH_AGENT: dict[str, Any] = {
    "name": "Push Fix To New Branch",
    "description": "Pushes the fix to a deterministic fixer/<pr>-<sha> branch (new_branch mode) and comments on the pull request naming it.",
    "prompt_template": (
        "You are committing an automated fix in NEW-BRANCH mode.\n\n"
        "Push the applied fix to the deterministic branch fixer/<pr-number>-<short-sha> and post a comment on the pull request "
        "that names that branch and summarises the proposed fix.\n\n"
        "HARD RULES:\n"
        "- NEVER touch the branch under review (do not commit, push or force-push to it).\n"
        "- NEVER push to main.\n"
        "- NEVER force-push.\n"
        "- The branch name is deterministic: fixer/<pr-number>-<7-char short sha>.\n\n"
        "Return the branch name, the commit SHA and the comment body."
    ),
    "connector_type_refs": _GITHUB_BRANCH_WRITE,
    "required_environment_capabilities": [_EGRESS_GITHUB],
}


def _escalation_agent(name: str, reason_code: str, statement: str) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"Records why the branch fixer stopped: {statement}.",
        "prompt_template": (
            "You are recording why an automated branch fixer stopped. The guard that fired is: "
            f"{statement}.\n\n"
            f"Write the escalation record with reason_code = {reason_code!r} and a reason that states what happened, "
            "the failure_class, the attempts_used and attempt_budget, the push_mode, and the changed_paths "
            "(empty if no edit was made).\n\n"
            "Return JSON matching the Branch Fixer Escalation Record schema.\n\n"
            "Run state:\n{{ input }}"
        ),
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    }


_ESCALATE_BUDGET_AGENT = _escalation_agent(
    "Escalate: Attempt Budget Exhausted",
    REASON_ATTEMPT_BUDGET_EXHAUSTED,
    "the attempt budget for this failure class is exhausted",
)
_ESCALATE_TEST_AGENT = _escalation_agent(
    "Escalate: Test Edit Refused",
    REASON_TEST_EDIT_REFUSED,
    "the proposed fix would edit a test file, which the fixer may not do",
)
_ESCALATE_FOOTPRINT_AGENT = _escalation_agent(
    "Escalate: Footprint Exceeded",
    REASON_FOOTPRINT_EXCEEDED,
    "the proposed fix crossed the declared footprint line (too many files, or a vendored/generated file)",
)


def _pipeline_agents() -> list[dict[str, Any]]:
    return [
        _FAILURE_CLASSIFIER_AGENT,
        _FIXER_AGENT,
        _COMMIT_SAME_BRANCH_AGENT,
        _PUSH_NEW_BRANCH_AGENT,
        _ESCALATE_BUDGET_AGENT,
        _ESCALATE_TEST_AGENT,
        _ESCALATE_FOOTPRINT_AGENT,
    ]


def _pipeline_nodes() -> list[dict[str, Any]]:
    return [
        {
            "id": NODE_CLASSIFY,
            "node_type": "agent",
            "agent_index": 0,
            "label": "Classify Failure",
            "position": {"x": 50, "y": 200},
            "output_schema_json": FAILURE_CLASSIFICATION_SCHEMA,
        },
        {
            "id": NODE_BUDGET_GUARD,
            "node_type": "router",
            "label": "Attempt Budget Guard",
            "position": {"x": 300, "y": 200},
            "router_config": {"rules": build_budget_guard_rules()},
        },
        {
            "id": NODE_FIXER,
            "node_type": "agent",
            "agent_index": 1,
            "label": AGENT_NAME,
            "position": {"x": 550, "y": 200},
            "output_schema_json": FIXER_RESULT_SCHEMA,
        },
        {
            "id": NODE_TEST_GUARD,
            "node_type": "router",
            "label": "No Test Edits Guard",
            "position": {"x": 800, "y": 200},
            "router_config": {"rules": build_test_file_guard_rules()},
        },
        {
            "id": NODE_FOOTPRINT_GUARD,
            "node_type": "router",
            "label": "Footprint Guard",
            "position": {"x": 1050, "y": 200},
            "router_config": {"rules": build_footprint_guard_rules()},
        },
        {
            "id": NODE_PUSH_ROUTE,
            "node_type": "router",
            "label": "Push Mode Route",
            "position": {"x": 1300, "y": 200},
            "router_config": {"rules": build_push_mode_router_rules()},
        },
        {
            "id": NODE_COMMIT_SAME,
            "node_type": "agent",
            "agent_index": 2,
            "label": "Commit To Review Branch",
            "position": {"x": 1550, "y": 100},
        },
        {
            "id": NODE_PUSH_NEW,
            "node_type": "agent",
            "agent_index": 3,
            "label": "Push To New Branch",
            "position": {"x": 1550, "y": 300},
        },
        {
            "id": NODE_ESCALATE_BUDGET,
            "node_type": "agent",
            "agent_index": 4,
            "label": "Escalate: Attempt Budget",
            "position": {"x": 550, "y": 450},
            "output_schema_json": ESCALATION_RECORD_SCHEMA,
        },
        {
            "id": NODE_ESCALATE_TEST,
            "node_type": "agent",
            "agent_index": 5,
            "label": "Escalate: Test Edit",
            "position": {"x": 800, "y": 450},
            "output_schema_json": ESCALATION_RECORD_SCHEMA,
        },
        {
            "id": NODE_ESCALATE_FOOTPRINT,
            "node_type": "agent",
            "agent_index": 6,
            "label": "Escalate: Footprint",
            "position": {"x": 1050, "y": 450},
            "output_schema_json": ESCALATION_RECORD_SCHEMA,
        },
    ]


def _pipeline_edges() -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = [
        {"source_node_id": NODE_CLASSIFY, "target_node_id": NODE_BUDGET_GUARD, "edge_type": "normal"},
        {"source_node_id": NODE_BUDGET_GUARD, "target_node_id": NODE_ESCALATE_BUDGET, "edge_type": "normal"},
        {"source_node_id": NODE_BUDGET_GUARD, "target_node_id": NODE_FIXER, "edge_type": "normal"},
        {"source_node_id": NODE_FIXER, "target_node_id": NODE_TEST_GUARD, "edge_type": "normal"},
        {"source_node_id": NODE_TEST_GUARD, "target_node_id": NODE_ESCALATE_TEST, "edge_type": "normal"},
        {"source_node_id": NODE_TEST_GUARD, "target_node_id": NODE_FOOTPRINT_GUARD, "edge_type": "normal"},
        {"source_node_id": NODE_FOOTPRINT_GUARD, "target_node_id": NODE_ESCALATE_FOOTPRINT, "edge_type": "normal"},
        {"source_node_id": NODE_FOOTPRINT_GUARD, "target_node_id": NODE_PUSH_ROUTE, "edge_type": "normal"},
        {"source_node_id": NODE_PUSH_ROUTE, "target_node_id": NODE_COMMIT_SAME, "edge_type": "normal"},
        {"source_node_id": NODE_PUSH_ROUTE, "target_node_id": NODE_PUSH_NEW, "edge_type": "normal"},
    ]
    return edges


BRANCH_FIXER_PIPELINE: dict[str, Any] = {
    "name": AGENT_NAME,
    "description": (
        "Fix a failing pull request, or escalate with the reason it stopped. Guards are first-class nodes: an attempt budget "
        "keyed by failure class, a no-test-edits guard, and a footprint check. push_mode routes the write: same_branch commits "
        "to the branch under review (the default), new_branch pushes a deterministic branch and comments on the pull request "
        "naming it. Never main, never a force push. Every run records an escalation record naming why it stopped."
    ),
    "version": "1.0",
    "author": AUTHOR,
    "tags": ["pipeline_template", "branch-fixer", "ci", "guards", "push-mode"],
    "agents": _pipeline_agents(),
    "graph_nodes": _pipeline_nodes(),
    "edges": _pipeline_edges(),
    "connector_type_refs": ["github"],
    "schema_refs": [FAILURE_SCHEMA_SLUG, ESCALATION_SCHEMA_SLUG],
    "category": "ci-fix",
}


def _attempt_budget_content() -> dict[str, Any]:
    return {
        "by_failure_class": {failure_class.value: ATTEMPT_BUDGETS[failure_class] for failure_class in FAILURE_CLASSES},
        "note": "Attempts a failure class may consume before the fixer escalates rather than retrying.",
    }


def _footprint_budget_content() -> dict[str, Any]:
    return {
        "by_failure_class": {failure_class.value: FOOTPRINT_BUDGETS[failure_class] for failure_class in FAILURE_CLASSES},
        "forbidden_path_segments": list(FORBIDDEN_PATH_SEGMENTS),
        "forbidden_path_exempt_prefixes": list(FORBIDDEN_PATH_EXEMPT_PREFIXES),
        "note": "A fix may not change more files than its class allows, and may never touch vendored or generated output at any depth.",
    }


BRANCH_FIXER_COLLECTION: dict[str, Any] = {
    "name": "Fix The Failing Pull Request",
    "description": (
        "Entry 3: routine CI failures are diagnosed and fixed on the branch, or escalated with the reason it stopped. "
        "Installs the failure classifier, the fixer, first-class guards (attempt budget keyed by failure class, no test edits, "
        "footprint check), the same-branch and new-branch write paths, and the escalation record. Requires: GitHub token with "
        "write, CI read, a sandbox runner and a model backend."
    ),
    "version": "1.0",
    "author": AUTHOR,
    "tags": ["library_collection", "branch-fixer", "ci", "guards", "ci-fix", "quick-start"],
    # Built-in collections carry a frozen provenance marker (not consumed by any
    # product reader); mirror the existing built-ins' value for consistency.
    "trust_header": {"source": "modulo", "verified": True},
    "manifest_pins": [
        {"slug": FAILURE_SCHEMA_SLUG, "version": "1.0"},
        {"slug": ESCALATION_SCHEMA_SLUG, "version": "1.0"},
        {"slug": PIPELINE_SLUG, "version": "1.0"},
    ],
    "connector_requirements": [
        {
            "connector_type_id": "github",
            "description": "GitHub token for reading CI failures and writing the fix to the branch or a new branch",
            "capabilities": ["read", "write", "code_review"],
        }
    ],
    "push_mode": {
        "default": DEFAULT_PUSH_MODE.value,
        "values": [mode.value for mode in PushMode],
        "note": (
            "same_branch commits the fix to the pull request branch under review. new_branch pushes a deterministic "
            "fixer/<pr>-<sha> branch and comments on the pull request naming it; the branch under review is never touched. "
            "Validated on the authenticated webhook intake path and recorded in the run payload and the audit line."
        ),
    },
    "attempt_budget": _attempt_budget_content(),
    "footprint": _footprint_budget_content(),
    "escalation_record": {
        "reason_codes": list(REASON_CODES),
        "note": "Every run writes one, naming why it stopped, whether or not it succeeded.",
    },
    "evidence": {
        "run_record": ["failure_class", "attempts_used", "attempt_budget", "push_mode"],
        "escalation_record": list(ESCALATION_RECORD_SCHEMA["required"]),
    },
}


__all__ = [
    "ATTEMPT_BUDGETS",
    "AUTHOR",
    "BRANCH_FIXER_COLLECTION",
    "BRANCH_FIXER_PIPELINE",
    "COLLECTION_SLUG",
    "DEFAULT_FOOTPRINT_BUDGET",
    "DEFAULT_PUSH_MODE",
    "ESCALATION_RECORD_SCHEMA",
    "ESCALATION_SCHEMA_SLUG",
    "FAILURE_CLASSES",
    "FAILURE_CLASSIFICATION_SCHEMA",
    "FAILURE_SCHEMA_SLUG",
    "FIXER_RESULT_SCHEMA",
    "FOOTPRINT_BUDGETS",
    "FORBIDDEN_PATH_EXEMPT_PREFIXES",
    "FORBIDDEN_PATH_SEGMENTS",
    "PIPELINE_SLUG",
    "PUSH_MODE_KEY",
    "PUSH_MODE_TARGETS",
    "REASON_ATTEMPT_BUDGET_EXHAUSTED",
    "REASON_CODES",
    "REASON_FIX_SUCCEEDED",
    "REASON_FOOTPRINT_EXCEEDED",
    "REASON_NO_FIX_NEEDED",
    "REASON_TEST_EDIT_REFUSED",
    "AttemptBudget",
    "EscalationRecord",
    "FailureClass",
    "GuardVerdict",
    "PushMode",
    "PushModeError",
    "attempt_budget",
    "attempt_budget_for",
    "build_budget_guard_rules",
    "build_escalation_record",
    "build_footprint_guard_rules",
    "build_push_mode_router_rules",
    "build_test_file_guard_rules",
    "evaluate_attempt_budget",
    "evaluate_scoped_changes",
    "extract_push_mode",
    "failure_class_of",
    "footprint_budget",
    "is_forbidden_path",
    "is_test_path",
    "new_branch_name",
    "resolve_push_mode",
    "test_file_paths",
    "validate_push_mode",
]
