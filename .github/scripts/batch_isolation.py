#!/usr/bin/env python3
"""Bounded targeted failure isolation and healthy-batch recomposition (FAR-3476).

When a merge-train batch fails validation and the bounded repair cycle does not
succeed, the whole batch is unresolved. This module isolates the cause without
re-running full suites on every split:

* **Targeted evidence only.** The sanitized train evidence names failing test
  files (and optional failing test/node ids). Every split runs ONLY that bounded
  subset of failing tests - never a full backend/frontend suite. An empty,
  unsafe or unbounded evidence set is refused (fail closed).
* **Deterministic halves.** The unresolved batch is split into halves. Each half
  runs the targeted tests. A failing half is split again until a single source
  PR is proven broken; a passing half's source revisions are healthy and can be
  released for a freshly composed batch.
* **Interaction is not blame.** When both halves pass independently, the failure
  is an interaction of the combination, not a broken member: neither half is
  blamed and the unresolved combination is parked as an interaction.
* **Budget hook.** Every split checks an injectable budget hook BEFORE any
  targeted test runs. The hook may be backed by the rolling merge-queue cost
  ledger (FAR-3478) or supplied by a test/caller. Budget exhaustion or an
  unknown/denied verdict stops work immediately: no further split executes and
  the unresolved combination is parked so other eligible work can proceed. The
  built-in ``IsolationBudget`` enforces its own split-count ceiling even when
  the separate cost-ledger module is absent.
* **Durable state.** The concluded result is recorded through the single
  durable ``batch_state`` manifest transition (``record_batch_isolation``):
  broken/interaction/unresolved revisions become ``parked`` (never re-admitted
  unchanged), healthy revisions become ``released`` and available to a new
  batch, and the original batch is terminal (``parked`` or ``partitioned``) and
  can never land. A newer head SHA on the same source PR is new work.

The module is standard library only and has no import-time dependency on
``merge_cost_ledger.py``.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any, cast

SCHEMA_VERSION = 1
MAX_SOURCES = 8
MAX_FAILING_FILES = 20
MAX_FAILING_TESTS = 50
MAX_DETAIL_LENGTH = 500
MAX_SESSION_ID_LENGTH = 128
DEFAULT_MAX_SPLIT_RUNS = 16
FAILING_EVIDENCE_NOT_OBJECT = "failing evidence must be a JSON object"

_PASS_TOKENS = frozenset({"passed", "pass", "ok", "success", "green"})
_FAIL_TOKENS = frozenset({"failed", "fail", "failure", "error", "red"})
_BUDGET_ALLOW_TOKENS = frozenset({"allow", "allowed", "ok", "warn", "warning", "continue", "true", "pass"})
_BUDGET_STOP_TOKENS = frozenset({"stop", "stopped", "block", "blocked", "unknown", "exhausted", "false", "deny", "denied"})
_BUDGET_BLOCK_VERDICTS = frozenset({"block", "blocked", "unknown", "exhausted", "stop", "stopped", "deny", "denied"})
_BUDGET_ALLOW_VERDICTS = frozenset({"ok", "allow", "allowed", "warn", "warning", "continue"})

OUTCOME_PASSED = "passed"
OUTCOME_FAILED = "failed"
OUTCOME_INDETERMINATE = "indeterminate"
SPLIT_OUTCOMES = frozenset({OUTCOME_PASSED, OUTCOME_FAILED, OUTCOME_INDETERMINATE})

MEMBER_BROKEN = "broken"
MEMBER_HEALTHY = "healthy"
MEMBER_INTERACTION = "interaction"
MEMBER_UNRESOLVED = "unresolved"
MEMBER_OUTCOMES = frozenset({MEMBER_BROKEN, MEMBER_HEALTHY, MEMBER_INTERACTION, MEMBER_UNRESOLVED})

CLASSIFICATION_ISOLATED = "isolated_broken"
CLASSIFICATION_INTERACTION = "interaction"
CLASSIFICATION_BUDGET_EXHAUSTED = "budget_exhausted"
CLASSIFICATION_INCONCLUSIVE = "inconclusive"
CLASSIFICATIONS = frozenset({CLASSIFICATION_ISOLATED, CLASSIFICATION_INTERACTION, CLASSIFICATION_BUDGET_EXHAUSTED, CLASSIFICATION_INCONCLUSIVE})

_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ALLOWED_TEST_PATH_RE = re.compile(r"^(?:backend/tests/[A-Za-z0-9_./-]+\.py|frontend/(?:src|tests)/[A-Za-z0-9_./-]+\.(?:ts|tsx|js|jsx))$")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_./:-]+$")

_REPO_ROOT = Path(__file__).resolve().parents[2]


class IsolationError(ValueError):
    """Malformed isolation input or an unsafe/ambiguous isolation request (fail closed)."""


class BudgetExhaustedError(Exception):
    """The isolation budget (or a supplied budget hook) stopped further work."""


BudgetExhausted = BudgetExhaustedError


def _validate_session_id(value: object) -> str:
    if not isinstance(value, str) or not _SESSION_RE.match(value):
        raise IsolationError(f"session_id must match {_SESSION_RE.pattern}")
    return value


def _validate_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.match(value):
        raise IsolationError(f"{field} must be a 40 or 64 character lowercase hex commit SHA")
    return value


def _validate_fingerprint(value: object, field: str) -> str:
    if not isinstance(value, str) or not _FP_RE.match(value):
        raise IsolationError(f"{field} must be a 64-character lowercase SHA-256 fingerprint")
    return value


def _validate_pr_number(value: object, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 2_147_483_647:
        raise IsolationError(f"{field} must be a positive 32-bit integer PR number")
    return value


def _normalise_test_file(raw: object, field: str) -> str:
    if not isinstance(raw, str):
        raise IsolationError(f"{field} must be a repo-relative test file path")
    text = raw.strip().strip("`'\"").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:/", text) or ".." in text.split("/"):
        raise IsolationError(f"{field} is not a safe repo-relative test file: {raw!r}")
    if any(char in text for char in "*?[]{}"):
        raise IsolationError(f"{field} must name a specific test file, not a wildcard: {raw!r}")
    if not _ALLOWED_TEST_PATH_RE.match(text):
        raise IsolationError(f"{field} {text!r} is not a bounded targeted test file (backend/tests/*.py or frontend/{{src,tests}}/*.(ts|tsx|js|jsx))")
    return text


def _normalise_failing_files(raw_files: object) -> list[str]:
    if not isinstance(raw_files, list) or not raw_files:
        raise IsolationError("failing evidence must name at least one failing test file")
    if len(raw_files) > MAX_FAILING_FILES:
        raise IsolationError(f"failing evidence names {len(raw_files)} files; isolation targets at most {MAX_FAILING_FILES}")
    files: list[str] = []
    for index, raw in enumerate(raw_files):
        path = _normalise_test_file(raw, f"failing_files[{index}]")
        if path not in files:
            files.append(path)
    return sorted(files)


def _normalise_failing_tests(raw_tests: object) -> list[str]:
    if raw_tests is None:
        raw_tests = []
    if not isinstance(raw_tests, list) or len(raw_tests) > MAX_FAILING_TESTS or any(not isinstance(item, str) or not item for item in raw_tests):
        raise IsolationError(f"failing_tests must be a list of at most {MAX_FAILING_TESTS} non-empty test identifiers")
    tests: list[str] = []
    for index, raw in enumerate(raw_tests):
        text = str(raw).strip().replace("\\", "/")
        if not text or text.startswith("/") or ".." in text.split("/") or not _NODE_ID_RE.match(text):
            raise IsolationError(f"failing_tests[{index}] is not a safe targeted test identifier: {raw!r}")
        if text not in tests:
            tests.append(text)
    return tests


def _normalise_failed_jobs(raw_jobs: object) -> list[str]:
    if raw_jobs is None:
        raw_jobs = []
    if not isinstance(raw_jobs, list) or any(not isinstance(job, str) or not job for job in raw_jobs):
        raise IsolationError("failed_jobs must be a list of non-empty job names")
    return list(raw_jobs)


def validate_failing_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalise failing-test evidence for targeted isolation.

    Accepts ``failing_files`` (required, 1..MAX_FAILING_FILES specific test
    files) and optional ``failing_tests`` node ids and ``failed_jobs``. Rejects
    empty, wildcard, path-escaping or non-test inputs so an isolation split can
    never silently fall back to running full suites.
    """
    if not isinstance(evidence, Mapping):
        raise IsolationError(FAILING_EVIDENCE_NOT_OBJECT)
    files = _normalise_failing_files(evidence.get("failing_files"))
    tests = _normalise_failing_tests(evidence.get("failing_tests"))
    jobs = _normalise_failed_jobs(evidence.get("failed_jobs"))
    return {"failing_files": files, "failing_tests": tests, "failed_jobs": jobs}


def build_targeted_test_plan(failing_files: Sequence[str]) -> dict[str, Any]:
    """Return the bounded targeted commands for the failing files only."""
    normalised = validate_failing_evidence({"failing_files": list(failing_files)})["failing_files"]
    backend = [path.removeprefix("backend/") for path in normalised if path.startswith("backend/")]
    frontend = [path.removeprefix("frontend/") for path in normalised if path.startswith("frontend/")]
    commands: list[dict[str, Any]] = []
    if backend:
        commands.append(
            {
                "suite": "backend",
                "cwd": "backend",
                "argv": [
                    "uv",
                    "run",
                    "--no-build",
                    "--no-sync",
                    "pytest",
                    *backend,
                    "-q",
                    "--tb=short",
                    "--timeout=120",
                    "--maxfail=20",
                    "-W",
                    "error::pytest.PytestUnraisableExceptionWarning",
                    "--disable-warnings",
                ],
            }
        )
    if frontend:
        commands.append(
            {
                "suite": "frontend",
                "cwd": "frontend",
                "argv": [
                    "pnpm",
                    "exec",
                    "vitest",
                    "run",
                    *frontend,
                    "--pool=threads",
                    "--maxWorkers=2",
                    "--bail=20",
                    "--reporter=default",
                ],
            }
        )
    return {
        "files": normalised,
        "backend_files": backend,
        "frontend_files": frontend,
        "commands": commands,
        "full_suite": False,
        "bounded": True,
    }


# ---------------------------------------------------------------------------
# Budget interface / hook
# ---------------------------------------------------------------------------


def _hook_accepts_payload(hook: Callable[..., Any], payload: Mapping[str, Any]) -> bool:
    try:
        signature = inspect.signature(hook)
    except (TypeError, ValueError):
        return True
    parameters = list(signature.parameters.values())
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters):
        return True
    keyword_names = {parameter.name for parameter in parameters if parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)}
    if keyword_names & set(payload.keys()):
        return True
    positional = [parameter for parameter in parameters if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    return len(positional) == 1 and not keyword_names


def _budget_decision(*, allow: bool, reason: str, exhausted: bool) -> dict[str, Any]:
    return {"allow": allow, "reason": reason, "exhausted": exhausted}


def _normalise_budget_string(raw: str, source: str) -> dict[str, Any]:
    token = raw.strip().lower()
    if token in _BUDGET_ALLOW_TOKENS:
        return _budget_decision(allow=True, reason=f"{source}: {token}", exhausted=False)
    if token in _BUDGET_STOP_TOKENS:
        return _budget_decision(allow=False, reason=f"{source}: {token}", exhausted=True)
    return _budget_decision(allow=False, reason=f"{source}: unrecognised decision {raw!r} (fail closed)", exhausted=True)


def _normalise_budget_mapping(raw: Mapping[str, Any], source: str) -> dict[str, Any]:
    if raw.get("stop") is True:
        reason = str(raw.get("reason") or raw.get("stop_reason") or f"{source}: stop requested")
        return _budget_decision(allow=False, reason=reason, exhausted=True)
    verdict = str(raw.get("verdict") or raw.get("status") or "").strip().lower()
    if verdict in _BUDGET_BLOCK_VERDICTS:
        reason = str(raw.get("reason") or raw.get("reasons") or f"{source}: verdict {verdict} (fail closed)")
        return _budget_decision(allow=False, reason=reason, exhausted=True)
    if raw.get("exhausted") is True:
        return _budget_decision(allow=False, reason=str(raw.get("reason") or f"{source}: exhausted"), exhausted=True)
    if "allow" in raw:
        allowed = raw.get("allow") is True
        return _budget_decision(allow=allowed, reason=str(raw.get("reason") or f"{source}: allow={allowed}"), exhausted=not allowed)
    if isinstance(raw.get("stop"), bool):
        allowed = not raw["stop"]
        return _budget_decision(allow=allowed, reason=str(raw.get("reason") or f"{source}: stop={raw['stop']}"), exhausted=not allowed)
    if verdict in _BUDGET_ALLOW_VERDICTS:
        return _budget_decision(allow=True, reason=str(raw.get("reason") or f"{source}: verdict {verdict}"), exhausted=False)
    return _budget_decision(allow=False, reason=f"{source}: unrecognised decision mapping {sorted(raw.keys())} (fail closed)", exhausted=True)


def _normalise_budget_decision(raw: object, *, source: str = "budget hook") -> dict[str, Any]:
    if raw is None:
        return _budget_decision(allow=True, reason=f"{source} returned no decision (allow)", exhausted=False)
    if isinstance(raw, bool):
        return _budget_decision(allow=raw, reason=f"{source}: {'allowed' if raw else 'stopped'}", exhausted=not raw)
    if isinstance(raw, str):
        return _normalise_budget_string(raw, source)
    if isinstance(raw, Mapping):
        return _normalise_budget_mapping(raw, source)
    reason = f"{source}: unrecognised decision type {type(raw).__name__} (fail closed)"
    return _budget_decision(allow=False, reason=reason, exhausted=True)


def call_budget_hook(hook: Callable[..., Any] | None, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Invoke the budget hook with the payload shape it accepts.

    A hook may accept keyword arguments, one positional payload mapping, or
    raise ``BudgetExhausted``. Any hook error is an accounting unknown and
    fails closed (stops work).
    """
    if hook is None:
        return {"allow": True, "reason": "no budget hook configured", "exhausted": False}
    try:
        raw = hook(**dict(payload)) if _hook_accepts_payload(hook, payload) else hook(dict(payload))
    except BudgetExhausted as exc:
        return {"allow": False, "reason": str(exc) or "budget exhausted", "exhausted": True}
    except Exception as exc:
        return {"allow": False, "reason": f"budget hook failed (fail closed): {exc}", "exhausted": True}
    return _normalise_budget_decision(raw)


class IsolationBudget:
    """Built-in per-session split budget with an injectable stop hook.

    ``limit`` bounds the number of targeted split runs in this isolation
    session. A supplied ``hook`` is consulted before every unit of work and can
    stop work independently (for example the rolling merge-queue cost ledger).
    Limit exhaustion and hook refusal both stop work with ``stopped=True``.
    """

    def __init__(
        self,
        *,
        limit: int = DEFAULT_MAX_SPLIT_RUNS,
        session_id: str = "",
        hook: Callable[..., Any] | None = None,
    ) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise IsolationError("isolation budget limit must be a non-negative integer")
        self.limit = limit
        self.session_id = session_id
        self.hook = hook
        self.consumed = 0
        self.stopped = False
        self.exhausted = False
        self.stop_reason = ""
        self.hook_decisions: list[dict[str, Any]] = []

    def consume(
        self,
        *,
        kind: str = "isolation_split",
        units: int = 1,
        subset: Sequence[int] | None = None,
        detail: str = "",
    ) -> dict[str, Any]:
        if self.stopped:
            return {"allow": False, "reason": self.stop_reason, "exhausted": True}
        if not isinstance(units, int) or isinstance(units, bool) or units < 1:
            raise IsolationError("budget units must be a positive integer")
        if self.consumed + units > self.limit:
            self.stopped = True
            self.exhausted = True
            self.stop_reason = f"isolation budget exhausted ({self.consumed}/{self.limit} split runs used)"
            return {"allow": False, "reason": self.stop_reason, "exhausted": True}
        payload = {
            "kind": kind,
            "units": units,
            "consumed": self.consumed,
            "limit": self.limit,
            "session_id": self.session_id,
            "subset": list(subset or []),
            "detail": detail[:MAX_DETAIL_LENGTH],
        }
        decision = call_budget_hook(self.hook, payload)
        self.hook_decisions.append({"consumed": self.consumed, "subset": payload["subset"], **decision})
        if not decision["allow"]:
            self.stopped = True
            self.exhausted = True
            self.stop_reason = f"budget hook stopped isolation: {decision['reason']}"[:MAX_DETAIL_LENGTH]
            return decision
        self.consumed += units
        return {**decision, "reason": decision.get("reason", "allowed")}

    def summary(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "consumed": self.consumed,
            "remaining": max(0, self.limit - self.consumed),
            "stopped": self.stopped,
            "exhausted": self.exhausted,
            "stop_reason": self.stop_reason,
            "hook_decisions": list(self.hook_decisions),
        }


def _rolling_cost_ledger_decision(
    module: Any,
    *,
    ledger_state: str | Path,
    config_path: str | Path,
    proposed: Mapping[str, Any] | None,
    now: str | None,
) -> dict[str, Any]:
    ledger = module.load_ledger(ledger_state)
    config = module.load_config(config_path)
    proposed_vector = proposed or config["worst_case"].get("diagnostic")
    if not isinstance(proposed_vector, Mapping):
        return {"allow": False, "verdict": "unknown", "reason": "cost ledger worst_case profile is missing"}
    current = module._parse_now(now)
    try:
        module._require_accounting_known(ledger)
        result = module.evaluate_budget(ledger, proposed_vector, now=current, config=config)
    except Exception as exc:
        return {"allow": False, "verdict": "unknown", "reason": f"cost ledger accounting unknown: {exc}"}
    verdict = str(result.get("verdict") or "unknown")
    reasons = "; ".join(result.get("reasons") or [])
    if verdict in {"block", "unknown"}:
        return {"allow": False, "verdict": verdict, "reason": reasons or f"cost ledger verdict {verdict}"}
    if verdict == "warn":
        print(f"::warning::batch_isolation: rolling cost ledger warning: {reasons}", file=sys.stderr)
        return {"allow": True, "verdict": verdict, "reason": reasons or "cost ledger warning"}
    return {"allow": True, "verdict": verdict, "reason": reasons or "cost ledger ok"}


def make_rolling_cost_ledger_hook(
    *,
    ledger_state: str | Path,
    config_path: str | Path,
    proposed: Mapping[str, Any] | None = None,
    script_dir: str | Path | None = None,
    now: str | None = None,
) -> Callable[..., dict[str, Any]] | None:
    """Build an optional budget hook over FAR-3478's rolling cost ledger.

    Returns ``None`` when ``merge_cost_ledger.py`` is not present in the scripts
    directory - callers keep the built-in budget ceiling and never import or
    depend on the separate module. When present, each split checks the
    projected spend against the configured warn/block thresholds; ``block`` or
    ``unknown`` stops isolation, ``warn`` allows with a warning, ``ok`` allows.
    """
    directory = Path(script_dir) if script_dir is not None else Path(__file__).resolve().parent
    ledger_path = directory / "merge_cost_ledger.py"
    if not ledger_path.is_file():
        return None
    loader = SourceFileLoader("batch_isolation_cost_ledger", str(ledger_path))
    spec = spec_from_loader("batch_isolation_cost_ledger", loader)
    if spec is None:
        raise IsolationError(f"cannot load optional cost ledger module from {ledger_path}")
    module = module_from_spec(spec)
    loader.exec_module(module)

    def hook(**_payload: Any) -> dict[str, Any]:
        return _rolling_cost_ledger_decision(
            module,
            ledger_state=ledger_state,
            config_path=config_path,
            proposed=proposed,
            now=now,
        )

    return hook


# ---------------------------------------------------------------------------
# Split / isolation engine
# ---------------------------------------------------------------------------


def split_halves(numbers: Sequence[int]) -> tuple[list[int], list[int]]:
    """Split ``numbers`` into two deterministic non-empty halves."""
    ordered = list(numbers)
    if len(ordered) < 2:
        raise IsolationError("cannot split fewer than two sources")
    mid = (len(ordered) + 1) // 2
    return ordered[:mid], ordered[mid:]


def _normalise_sources(sources: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes)) or not 1 <= len(sources) <= MAX_SOURCES:
        raise IsolationError(f"isolation requires between 1 and {MAX_SOURCES} source revisions")
    normalised: list[dict[str, Any]] = []
    numbers: set[int] = set()
    heads: set[str] = set()
    for index, raw in enumerate(sources):
        if not isinstance(raw, Mapping):
            raise IsolationError(f"sources[{index}] must be an object")
        number = _validate_pr_number(raw.get("number"), f"sources[{index}].number")
        head_sha = _validate_sha(raw.get("head_sha"), f"sources[{index}].head_sha")
        if number in numbers:
            raise IsolationError(f"sources contains duplicate PR #{number}")
        if head_sha in heads:
            raise IsolationError(f"sources contains duplicate revision {head_sha}")
        numbers.add(number)
        heads.add(head_sha)
        item: dict[str, Any] = {"number": number, "head_sha": head_sha}
        squash = raw.get("squash_commit")
        if squash is not None:
            item["squash_commit"] = _validate_sha(squash, f"sources[{index}].squash_commit")
        normalised.append(item)
    return normalised


def _token_outcome(token: str) -> str | None:
    if token in _PASS_TOKENS:
        return OUTCOME_PASSED
    if token in _FAIL_TOKENS:
        return OUTCOME_FAILED
    return None


def _normalise_outcome_value(value: object) -> str:
    if isinstance(value, bool):
        return OUTCOME_PASSED if value else OUTCOME_FAILED
    if isinstance(value, str):
        token = value.strip().lower()
        return _token_outcome(token) or OUTCOME_INDETERMINATE
    return OUTCOME_INDETERMINATE


def _normalise_runner_outcome(raw: object) -> dict[str, Any]:
    if isinstance(raw, bool):
        return {"outcome": OUTCOME_PASSED if raw else OUTCOME_FAILED, "detail": "", "failed_tests": []}
    if isinstance(raw, str):
        outcome = _normalise_outcome_value(raw)
        if outcome != OUTCOME_INDETERMINATE:
            return {"outcome": outcome, "detail": "", "failed_tests": []}
        detail = f"unrecognised runner outcome {raw!r}"[:MAX_DETAIL_LENGTH]
        return {"outcome": OUTCOME_INDETERMINATE, "detail": detail, "failed_tests": []}
    if isinstance(raw, Mapping):
        outcome = _normalise_outcome_value(raw.get("outcome", raw.get("result")))
        detail = str(raw.get("detail") or raw.get("reason") or "")
        failed_raw = raw.get("failed_tests") or []
        failed_tests = [str(item) for item in failed_raw if isinstance(item, str)] if isinstance(failed_raw, list) else []
        return {"outcome": outcome, "detail": detail[:MAX_DETAIL_LENGTH], "failed_tests": failed_tests}
    detail = f"unsupported runner result type {type(raw).__name__}"[:MAX_DETAIL_LENGTH]
    return {"outcome": OUTCOME_INDETERMINATE, "detail": detail, "failed_tests": []}


class _IsolationSession:
    def __init__(
        self,
        *,
        base_sha: str,
        batch_head: str,
        fingerprint: str,
        evidence: Mapping[str, Any],
        plan: Mapping[str, Any],
        session_id: str,
        batch_id: str,
        source_by_number: Mapping[int, Mapping[str, Any]],
        active_budget: IsolationBudget,
        run_subset: Callable[[dict[str, Any]], Any],
    ) -> None:
        self.base_sha = base_sha
        self.batch_head = batch_head
        self.fingerprint = fingerprint
        self.evidence = evidence
        self.plan = plan
        self.session_id = session_id
        self.batch_id = batch_id
        self.source_by_number = source_by_number
        self.active_budget = active_budget
        self.run_subset = run_subset
        self.attempts: list[dict[str, Any]] = []
        self.interactions: list[list[int]] = []

    def unresolved(self, numbers: Sequence[int]) -> dict[int, str]:
        return {int(number): MEMBER_UNRESOLVED for number in numbers}

    def _build_request(self, subset: list[int], attempt_key: str) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "batch_id": self.batch_id,
            "base_sha": self.base_sha,
            "batch_head": self.batch_head,
            "composition_fingerprint": self.fingerprint,
            "attempt_key": attempt_key,
            "subset": subset,
            "sources": [dict(self.source_by_number[number]) for number in subset],
            "failing_files": list(self.evidence["failing_files"]),
            "failing_tests": list(self.evidence["failing_tests"]),
            "plan": self.plan,
        }

    def _evaluate_outcome(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            raw = self.run_subset(request)
        except BudgetExhausted as exc:
            self.active_budget.stopped = True
            self.active_budget.exhausted = True
            self.active_budget.stop_reason = str(exc) or "runner stopped on budget"
            raise
        except Exception as exc:
            detail = f"targeted runner failed: {exc}"[:MAX_DETAIL_LENGTH]
            return {"outcome": OUTCOME_INDETERMINATE, "detail": detail, "failed_tests": []}
        return _normalise_runner_outcome(raw)

    def evaluate(self, numbers: Sequence[int]) -> dict[str, Any]:
        subset = [int(number) for number in numbers]
        attempt_key = f"split-{len(self.attempts) + 1}-{'-'.join(str(number) for number in subset)}"
        decision = self.active_budget.consume(kind="isolation_split", units=1, subset=subset, detail="targeted failing tests")
        if not decision.get("allow"):
            raise BudgetExhausted(str(decision.get("reason") or "isolation budget exhausted"))
        result = self._evaluate_outcome(self._build_request(subset, attempt_key))
        self.attempts.append(
            {
                "attempt_key": attempt_key,
                "subset": subset,
                "outcome": result["outcome"],
                "tests": list(self.evidence["failing_files"]),
                "detail": result["detail"],
            }
        )
        return result

    def try_evaluate(self, numbers: Sequence[int]) -> dict[str, Any] | None:
        try:
            return self.evaluate(numbers)
        except BudgetExhausted:
            return None

    def _solve_left_passed(
        self,
        subset: list[int],
        left: list[int],
        right: list[int],
    ) -> dict[int, str]:
        right_result = self.try_evaluate(right)
        if right_result is None:
            return self.unresolved(subset)
        if right_result["outcome"] == OUTCOME_PASSED:
            self.interactions.append(subset)
            return dict.fromkeys(subset, MEMBER_INTERACTION)
        if right_result["outcome"] == OUTCOME_INDETERMINATE:
            return self.unresolved(subset)
        return {**dict.fromkeys(left, MEMBER_HEALTHY), **self.solve_failed(right)}

    def _solve_left_failed(self, left: list[int], right: list[int]) -> dict[int, str]:
        left_outcomes = self.solve_failed(left)
        if self.active_budget.stopped:
            return {**left_outcomes, **self.unresolved(right)}
        right_result = self.try_evaluate(right)
        if right_result is None:
            return {**left_outcomes, **self.unresolved(right)}
        if right_result["outcome"] == OUTCOME_PASSED:
            return {**left_outcomes, **dict.fromkeys(right, MEMBER_HEALTHY)}
        if right_result["outcome"] == OUTCOME_INDETERMINATE:
            return {**left_outcomes, **self.unresolved(right)}
        right_outcomes = self.solve_failed(right)
        return {**left_outcomes, **right_outcomes}

    def solve_failed(self, numbers: Sequence[int]) -> dict[int, str]:
        subset = [int(number) for number in numbers]
        if len(subset) == 1:
            return {subset[0]: MEMBER_BROKEN}
        left, right = split_halves(subset)
        left_result = self.try_evaluate(left)
        if left_result is None:
            return self.unresolved(subset)
        if left_result["outcome"] == OUTCOME_INDETERMINATE:
            return self.unresolved(subset)
        if left_result["outcome"] == OUTCOME_PASSED:
            return self._solve_left_passed(subset, left, right)
        return self._solve_left_failed(left, right)


def _partition_outcomes(
    outcomes: Mapping[int, str],
    interactions: Sequence[Sequence[int]],
) -> dict[str, Any]:
    unresolved = sorted(number for number, outcome in outcomes.items() if outcome == MEMBER_UNRESOLVED)
    broken = sorted(number for number, outcome in outcomes.items() if outcome == MEMBER_BROKEN)
    healthy = sorted(number for number, outcome in outcomes.items() if outcome == MEMBER_HEALTHY)
    interaction_members = sorted(number for number, outcome in outcomes.items() if outcome == MEMBER_INTERACTION)
    parked = sorted(number for number, outcome in outcomes.items() if outcome in {MEMBER_BROKEN, MEMBER_INTERACTION, MEMBER_UNRESOLVED})
    return {
        "unresolved": unresolved,
        "broken": broken,
        "healthy": healthy,
        "interaction_members": interaction_members,
        "parked": parked,
    }


def _classify_isolation(
    *,
    active_budget: IsolationBudget,
    partitions: Mapping[str, Any],
    interactions: Sequence[Sequence[int]],
) -> tuple[str, str]:
    unresolved = partitions["unresolved"]
    interaction_members = partitions["interaction_members"]
    broken = partitions["broken"]
    healthy = partitions["healthy"]
    if active_budget.stopped:
        reason = (active_budget.stop_reason or "isolation budget exhausted") + "; unresolved combination parked so other eligible work can proceed"
        return CLASSIFICATION_BUDGET_EXHAUSTED, reason
    if unresolved:
        return CLASSIFICATION_INCONCLUSIVE, f"isolation could not conclude for PR(s) {unresolved}; unresolved combination parked"
    if interaction_members:
        groups = ", ".join("[" + ", ".join(str(n) for n in group) + "]" for group in interactions) or str(interaction_members)
        return CLASSIFICATION_INTERACTION, f"interaction detected in combination {groups}: both halves passed independently, neither is blamed"
    if broken:
        return CLASSIFICATION_ISOLATED, f"isolated broken PR(s) {broken}; released healthy PR(s) {healthy}"
    return CLASSIFICATION_INCONCLUSIVE, "isolation produced no conclusive outcome; unresolved combination parked"


def run_isolation(
    *,
    base_sha: str,
    batch_head: str,
    composition_fingerprint: str,
    sources: Sequence[Mapping[str, Any]],
    failing_files: Sequence[str],
    run_subset: Callable[[dict[str, Any]], Any],
    session_id: str = "",
    batch_id: str = "",
    failing_tests: Sequence[str] = (),
    failed_jobs: Sequence[str] = (),
    budget: IsolationBudget | None = None,
    budget_hook: Callable[..., Any] | None = None,
    max_split_runs: int = DEFAULT_MAX_SPLIT_RUNS,
) -> dict[str, Any]:
    """Run bounded targeted failure isolation over an unresolved failed batch.

    ``run_subset`` is called once per split subset with a request mapping
    containing ``subset``, ``sources``, ``attempt_key``, ``failing_files``,
    ``failing_tests`` and the bounded ``plan`` (targeted files/commands). It
    returns a passed/failed/indeterminate outcome (or a mapping with
    ``outcome``). The budget is consumed BEFORE every call, so exhaustion or a
    stopping hook means no split runs and the unresolved combination is parked.
    """
    if not callable(run_subset):
        raise IsolationError("run_subset must be callable")
    base_sha = _validate_sha(base_sha, "base_sha")
    batch_head = _validate_sha(batch_head, "batch_head")
    fingerprint = _validate_fingerprint(composition_fingerprint, "composition_fingerprint")
    normalised_sources = _normalise_sources(sources)
    evidence = validate_failing_evidence({"failing_files": list(failing_files), "failing_tests": list(failing_tests), "failed_jobs": list(failed_jobs)})
    plan = build_targeted_test_plan(evidence["failing_files"])
    if not session_id:
        derived = f"iso-{batch_id}" if batch_id else f"iso-{batch_head[:12]}"
        session_id = derived[:MAX_SESSION_ID_LENGTH]
    session_id = _validate_session_id(session_id)
    active_budget = budget if budget is not None else IsolationBudget(limit=max_split_runs, session_id=session_id, hook=budget_hook)
    if active_budget.session_id and active_budget.session_id != session_id:
        # Keep the caller's budget identity but do not silently relabel a session.
        session_id = active_budget.session_id
    elif not active_budget.session_id:
        active_budget.session_id = session_id
    source_by_number = {int(source["number"]): source for source in normalised_sources}
    order = [int(source["number"]) for source in normalised_sources]
    session = _IsolationSession(
        base_sha=base_sha,
        batch_head=batch_head,
        fingerprint=fingerprint,
        evidence=evidence,
        plan=plan,
        session_id=session_id,
        batch_id=batch_id,
        source_by_number=source_by_number,
        active_budget=active_budget,
        run_subset=run_subset,
    )

    # The full singleton composition already failed validation: it is the
    # broken member without spending a split run.
    outcomes: dict[int, str] = {order[0]: MEMBER_BROKEN} if len(order) == 1 else session.solve_failed(order)

    # A half that was never resolved because the budget stopped earlier must be
    # present in the outcome map.
    for number in order:
        outcomes.setdefault(number, MEMBER_UNRESOLVED)

    budget_summary = active_budget.summary()
    partitions = _partition_outcomes(outcomes, session.interactions)
    classification, reason = _classify_isolation(
        active_budget=active_budget,
        partitions=partitions,
        interactions=session.interactions,
    )
    reason = reason[:MAX_DETAIL_LENGTH]
    member_outcomes = {str(number): outcomes[number] for number in order}
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "batch_id": batch_id,
        "base_sha": base_sha,
        "batch_head": batch_head,
        "composition_fingerprint": fingerprint,
        "failing_files": list(evidence["failing_files"]),
        "failing_tests": list(evidence["failing_tests"]),
        "attempts": session.attempts,
        "classification": classification,
        "member_outcomes": member_outcomes,
        "broken": partitions["broken"],
        "healthy": partitions["healthy"],
        "parked": partitions["parked"],
        "unresolved": partitions["unresolved"],
        "interactions": [list(group) for group in session.interactions],
        "reason": reason,
        "budget": budget_summary,
    }


def _normalise_member_outcomes(outcomes_raw: object) -> dict[str, str]:
    if not isinstance(outcomes_raw, Mapping):
        raise IsolationError("isolation result has no member_outcomes mapping")
    outcomes: dict[str, str] = {}
    for key, value in outcomes_raw.items():
        text_key = str(key)
        if not text_key.isdigit():
            raise IsolationError(f"member_outcomes key {key!r} is not a PR number")
        if not isinstance(value, str) or value not in MEMBER_OUTCOMES:
            raise IsolationError(f"member_outcomes[{text_key!r}] is not a recognised outcome: {value!r}")
        outcomes[text_key] = value
    return outcomes


def _normalise_isolation_attempts(attempts_raw: object) -> list[dict[str, Any]]:
    if not isinstance(attempts_raw, list):
        raise IsolationError("isolation result has no attempts list")
    attempts: list[dict[str, Any]] = []
    for index, raw in enumerate(attempts_raw):
        if not isinstance(raw, Mapping):
            raise IsolationError(f"attempts[{index}] must be an object")
        subset = raw.get("subset")
        if not isinstance(subset, list):
            raise IsolationError(f"attempts[{index}].subset must be a list")
        attempts.append(
            {
                "attempt_key": str(raw.get("attempt_key") or ""),
                "subset": [int(number) for number in subset],
                "outcome": str(raw.get("outcome") or ""),
                "tests": [str(name) for name in (raw.get("tests") or [])],
                "detail": str(raw.get("detail") or "")[:MAX_DETAIL_LENGTH],
            }
        )
    return attempts


def _normalise_isolation_files(files_raw: object) -> list[str]:
    if not isinstance(files_raw, list) or not files_raw:
        raise IsolationError("isolation result has no failing_files")
    return [str(name) for name in files_raw]


def _normalise_isolation_classification(classification: object) -> str:
    if classification not in CLASSIFICATIONS:
        raise IsolationError(f"isolation result classification {classification!r} is not recognised")
    return str(classification)


def isolation_record(result: Mapping[str, Any]) -> dict[str, Any]:
    """Strip a ``run_isolation`` result to the durable batch-state schema."""
    if not isinstance(result, Mapping):
        raise IsolationError("isolation result must be an object")
    outcomes = _normalise_member_outcomes(result.get("member_outcomes"))
    attempts = _normalise_isolation_attempts(result.get("attempts"))
    files = _normalise_isolation_files(result.get("failing_files"))
    classification = _normalise_isolation_classification(result.get("classification"))
    return {
        "session_id": str(result.get("session_id") or ""),
        "base_sha": str(result.get("base_sha") or ""),
        "batch_head": str(result.get("batch_head") or ""),
        "composition_fingerprint": str(result.get("composition_fingerprint") or ""),
        "failing_files": files,
        "attempts": attempts,
        "classification": classification,
        "member_outcomes": outcomes,
        "reason": str(result.get("reason") or "")[:MAX_DETAIL_LENGTH],
    }


# ---------------------------------------------------------------------------
# Durable state recording (reuses batch_state locking/lease transition)
# ---------------------------------------------------------------------------


def _load_sibling(script_name: str, module_name: str) -> Any:
    path = Path(__file__).with_name(script_name)
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    if spec is None or spec.loader is None:
        raise IsolationError(f"cannot load sibling module {path}")
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


batch_state = _load_sibling("batch_state.py", "batch_state_for_isolation")


def apply_isolation_to_state(state: dict[str, Any], *, batch_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
    """Apply a concluded isolation result to an in-memory manifest (no I/O)."""
    return cast("dict[str, Any]", batch_state.record_batch_isolation(state, batch_id, isolation=isolation_record(result)))


def record_isolation(
    *,
    batch_id: str,
    result: Mapping[str, Any],
    state_path: str | Path,
    ref_path: str | Path,
    repo_root: str | Path = ".",
    remote: str = "origin",
    state_branch: str = "merge-train-state",
    path_in_branch: str = "batch_state.json",
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Record a concluded isolation in the durable single-writer manifest."""
    if not isinstance(result, Mapping):
        raise IsolationError("isolation result must be a mapping")
    record = isolation_record(dict(result))

    def operation(manifest: dict[str, Any]) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            batch_state.record_batch_isolation(manifest, batch_id, isolation=record),
        )

    manifest, transition_result, state_ref = batch_state.apply_state_transition(
        state_path,
        ref_path,
        repo_root=repo_root,
        remote=remote,
        branch=state_branch,
        path_in_branch=path_in_branch,
        operation=operation,
        message=f"batch_state: record failure isolation for {batch_id}",
    )
    return manifest, transition_result, state_ref


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_json_file(path: str | Path, label: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise IsolationError(f"{label} {path!r} is not readable JSON: {exc}") from exc


def _write_github_output(path: str, pairs: Sequence[tuple[str, str]]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.writelines(f"{key}={value}\n" for key, value in pairs)


def _parse_outcomes(path: str | Path) -> dict[str, str]:
    raw = _load_json_file(path, "outcome evidence")
    if not isinstance(raw, dict):
        raise IsolationError("outcome evidence must be an object mapping subset -> outcome")
    outcomes: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise IsolationError("outcome evidence keys must be non-empty")
        if not isinstance(value, (str, bool, dict)):
            raise IsolationError(f"outcome evidence for {key!r} is invalid")
        if isinstance(value, str):
            outcomes[key.strip()] = value
        elif isinstance(value, bool):
            outcomes[key.strip()] = OUTCOME_PASSED if value else OUTCOME_FAILED
        else:
            outcomes[key.strip()] = json.dumps(value, sort_keys=True)
    return outcomes


def _subset_key(numbers: Sequence[int]) -> str:
    return ",".join(str(number) for number in sorted(int(number) for number in numbers))


def _make_outcome_runner(outcomes: Mapping[str, str]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def runner(request: dict[str, Any]) -> dict[str, Any]:
        subset = request.get("subset") or []
        key = _subset_key(subset)
        if key not in outcomes:
            return {"outcome": OUTCOME_INDETERMINATE, "detail": f"no split outcome recorded for subset {key}"}
        value = outcomes[key]
        return value if isinstance(value, dict) else {"outcome": str(value)}

    return runner


def _make_command_runner(command: str, *, cwd: str | Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    argv = shlex.split(command)
    if not argv:
        raise IsolationError("runner command must not be empty")

    def runner(request: dict[str, Any]) -> dict[str, Any]:
        env = dict(os.environ)
        env["ISOLATION_REQUEST_JSON"] = json.dumps(request, sort_keys=True)
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            input=json.dumps(request, sort_keys=True),
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if proc.returncode != 0:
            return {
                "outcome": OUTCOME_INDETERMINATE,
                "detail": f"runner command exited {proc.returncode}: {(proc.stderr or proc.stdout or '').strip()[:300]}",
            }
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return {"outcome": OUTCOME_INDETERMINATE, "detail": "runner command did not print JSON outcome"}
        return _normalise_runner_outcome(payload)

    return runner


def _split_failing_files(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\n,;]+", raw) if item.strip()]


def _evidence_from_args(args: argparse.Namespace) -> dict[str, Any]:
    evidence: object = _load_json_file(args.evidence, "failing evidence") if args.evidence else {}
    if not isinstance(evidence, Mapping):
        raise IsolationError(FAILING_EVIDENCE_NOT_OBJECT)
    payload = dict(evidence)
    if args.failing_files:
        payload = {**payload, "failing_files": _split_failing_files(args.failing_files)}
    return payload


def _cost_ledger_hook_from_args(args: argparse.Namespace) -> Callable[..., Any] | None:
    if not (args.cost_ledger_state and args.cost_ledger_config):
        return None
    return make_rolling_cost_ledger_hook(
        ledger_state=args.cost_ledger_state,
        config_path=args.cost_ledger_config,
        script_dir=args.scripts_dir or None,
        now=args.now or None,
    )


def _runner_from_args(args: argparse.Namespace) -> Callable[[dict[str, Any]], dict[str, Any]]:
    if args.outcomes:
        return _make_outcome_runner(_parse_outcomes(args.outcomes))
    if args.runner_cmd:
        return _make_command_runner(args.runner_cmd, cwd=args.repo_root)
    raise IsolationError("run requires --outcomes or --runner-cmd (no untracked/ambiguous runner fallback)")


def _cmd_validate_evidence(args: argparse.Namespace) -> int:
    evidence = _evidence_from_args(args)
    normalised = validate_failing_evidence(evidence)
    plan = build_targeted_test_plan(normalised["failing_files"])
    payload = {"failing_evidence": normalised, "targeted_plan": plan}
    if args.out:
        Path(args.out).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload, sort_keys=True))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    sources_raw = _load_json_file(args.sources, "sources")
    if not isinstance(sources_raw, list):
        raise IsolationError("sources file must be a JSON list of {number, head_sha} records")
    evidence = _evidence_from_args(args)
    budget_hook = _cost_ledger_hook_from_args(args)
    runner = _runner_from_args(args)
    result = run_isolation(
        base_sha=args.base_sha,
        batch_head=args.batch_head,
        composition_fingerprint=args.composition_fingerprint,
        sources=sources_raw,
        failing_files=list(evidence.get("failing_files") or []),
        failing_tests=list(evidence.get("failing_tests") or []),
        failed_jobs=list(evidence.get("failed_jobs") or []),
        run_subset=runner,
        session_id=args.session_id,
        batch_id=args.batch_id,
        budget=IsolationBudget(limit=args.max_split_runs, session_id=args.session_id, hook=budget_hook),
    )
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _write_github_output(
        args.github_output,
        [
            ("classification", str(result["classification"])),
            ("parked", ",".join(str(number) for number in result["parked"])),
            ("healthy", ",".join(str(number) for number in result["healthy"])),
            ("stop_reason", str(result["budget"].get("stop_reason") or "")),
        ],
    )
    print(json.dumps(result, sort_keys=True))
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    result = _load_json_file(args.result, "isolation result")
    if not isinstance(result, Mapping):
        raise IsolationError("isolation result must be a JSON object")
    _manifest, transition, state_ref = record_isolation(
        batch_id=args.batch_id,
        result=result,
        state_path=args.state,
        ref_path=args.ref_file,
        repo_root=args.repo_root,
        remote=args.remote,
        state_branch=args.state_branch,
        path_in_branch=args.path_in_branch,
    )
    _write_github_output(
        args.github_output,
        [
            ("batch_id", args.batch_id),
            ("status", str(transition.get("status") or "")),
            ("partitioned", "true" if transition.get("partitioned") else "false"),
            ("parked_count", str(transition.get("parked_count", 0))),
            ("released_count", str(transition.get("released_count", 0))),
            ("changed", "true" if transition.get("changed") else "false"),
            ("state_ref", state_ref),
        ],
    )
    print(f"batch_isolation: recorded {args.batch_id} status={transition.get('status')} parked={transition.get('parked_count', 0)} released={transition.get('released_count', 0)} changed={bool(transition.get('changed'))}")
    return 0


def _add_state_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", required=True)
    parser.add_argument("--ref-file", required=True)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--state-branch", default="merge-train-state")
    parser.add_argument("--path-in-branch", default="batch_state.json")
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--github-output", default="")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Bounded targeted failure isolation and healthy-batch recomposition (FAR-3476)")
    sub = parser.add_subparsers(dest="command", required=True)

    evidence_parser = sub.add_parser("validate-evidence", help="Validate and plan bounded targeted failing-test evidence")
    evidence_parser.add_argument("--evidence", default="", help="failing evidence JSON file")
    evidence_parser.add_argument("--failing-files", default="", help="comma/newline separated failing test files (overrides evidence file)")
    evidence_parser.add_argument("--out", default="")
    evidence_parser.set_defaults(func=_cmd_validate_evidence)

    run_parser = sub.add_parser("run", help="Plan and run bounded targeted split isolation")
    run_parser.add_argument("--sources", required=True, help="JSON list of source {number, head_sha} records")
    run_parser.add_argument("--evidence", required=True, help="failing evidence JSON file")
    run_parser.add_argument("--failing-files", default="")
    run_parser.add_argument("--base-sha", required=True)
    run_parser.add_argument("--batch-head", required=True)
    run_parser.add_argument("--composition-fingerprint", required=True)
    run_parser.add_argument("--session-id", default="")
    run_parser.add_argument("--batch-id", default="")
    run_parser.add_argument("--repo-root", default=".")
    run_parser.add_argument("--max-split-runs", type=int, default=DEFAULT_MAX_SPLIT_RUNS)
    run_parser.add_argument("--outcomes", default="", help="JSON mapping subset key -> precomputed outcome")
    run_parser.add_argument("--runner-cmd", default="", help="external runner command receiving request JSON on stdin and printing JSON outcome")
    run_parser.add_argument("--cost-ledger-state", default="")
    run_parser.add_argument("--cost-ledger-config", default="")
    run_parser.add_argument("--scripts-dir", default="")
    run_parser.add_argument("--now", default="")
    run_parser.add_argument("--out", default="")
    run_parser.add_argument("--github-output", default="")
    run_parser.set_defaults(func=_cmd_run)

    record_parser = sub.add_parser("record", help="Record a concluded isolation result in the durable batch manifest")
    _add_state_args(record_parser)
    record_parser.add_argument("--result", required=True)
    record_parser.set_defaults(func=_cmd_record)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (batch_state.BatchStateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"::error::batch_isolation: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
