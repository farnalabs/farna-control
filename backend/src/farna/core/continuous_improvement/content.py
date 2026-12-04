"""Seeded catalogue content for the continuous-improvement entries (FAR-2939).

Two entries ship:

* ``improve-codebase`` — one small improvement per run, delivered as a pull
  request descriptor with the reasoning, the rejected alternatives and the test
  result attached; and
* ``bug-hunter`` — one issue per run, carrying a reproduction, a failing test
  and a candidate fix on a branch, never a pull request.

Both pipeline templates carry a **weekly cron trigger that is present and
disabled**, so nothing fires until the customer enables it and picks the
cadence. The trigger also declares a daily spend cap; the pipeline's monthly
circuit breaker and the org's per-run ceiling are the other two caps the entry
relies on (see :mod:`farna.core.continuous_improvement.spend`).

The deterministic half of each entry lives in the sibling modules; this module is
content only.
"""

from __future__ import annotations

from typing import Any

from farna.core.continuous_improvement.output import ENTRY_BUG_HUNTER, ENTRY_IMPROVE_CODEBASE
from farna.core.continuous_improvement.runtime import (
    ROLE_BUG_HUNTER_OUTPUT,
    ROLE_COVERAGE,
    ROLE_IMPROVE_CODEBASE_OUTPUT,
)

AUTHOR = "Farna Control"

#: Weekly cadence the customer enables and may change. Present and DISABLED.
WEEKLY_CRON_EXPRESSION = "0 9 * * 1"
WEEKLY_CRON_TIMEZONE = "UTC"
#: The trigger's daily cap. Deliberately a small, explicit number so an
#: unattended schedule can never spend without a ceiling.
WEEKLY_DAILY_SPEND_LIMIT = 25

ENTRY_IMPROVE_CODEBASE_SLUG = ENTRY_IMPROVE_CODEBASE
ENTRY_BUG_HUNTER_SLUG = ENTRY_BUG_HUNTER

IMPROVE_CODEBASE_PIPELINE_SLUG = "improve-codebase-pipeline"
BUG_HUNTER_PIPELINE_SLUG = "bug-hunter-pipeline"

IMPROVE_CODEBASE_NODE_ID = "improve-codebase-scout"
BUG_HUNTER_NODE_ID = "bug-hunter-scout"
COVERAGE_NODE_ID = "coverage-report"

_FINDING_ITEM: dict[str, Any] = {
    "type": "object",
    "required": ["path", "title"],
    "properties": {
        "path": {"type": "string", "description": "Repository-relative path the finding is about."},
        "title": {"type": "string", "description": "Short, stable title for the finding."},
        "signature": {"type": "string", "description": "Optional rule id or symbol that disambiguates two findings on the same path and title."},
        "rationale": {"type": "string", "description": "Why this is worth doing or fixing."},
        "rejected_alternatives": {"type": "array", "items": {"type": "string"}},
        "test_result": {"type": "string", "description": "Observed result of the test that proves the fix."},
        "reproduction": {"type": "string", "description": "Bug hunter: the minimal steps that reproduce the bug."},
        "failing_test": {"type": "string", "description": "Bug hunter: the test that fails before the fix and passes after it."},
        "candidate_branch": {"type": "string", "description": "Bug hunter: the branch carrying the candidate fix."},
        "candidate_fix": {"type": "string", "description": "Bug hunter: a description of the candidate fix."},
    },
}

SCOUT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["findings", "checked"],
    "properties": {
        "findings": {"type": "array", "maxItems": 1, "items": _FINDING_ITEM},
        "checked": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The scopes inspected this run, even if nothing was found.",
        },
        "summary": {"type": "string"},
        "reproduction": {"type": "string"},
        "failing_test": {"type": "string"},
        "candidate_branch": {"type": "string"},
        "candidate_fix": {"type": "string"},
        "title": {"type": "string"},
        "body": {"type": "string"},
    },
    "additionalProperties": True,
}

COVERAGE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["checked", "summary"],
    "properties": {
        "checked": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Exactly what this run checked, including when it found nothing.",
        },
        "summary": {"type": "string"},
    },
    "additionalProperties": True,
}

_IMPROVE_PROMPT = (
    "You improve a codebase one small, safe change at a time. Find at most ONE "
    "improvement this run: duplication, a complexity hotspot, dead code, a missing "
    "test for existing behaviour, or a naming/structure problem that makes the code "
    "harder to change.\n\n"
    "Do not propose a new feature. Prefer the smallest change that makes the code "
    "measurably better and is easy to review.\n\n"
    "Return JSON matching the schema:\n"
    "- `findings`: at most one item with `path`, `title`, a stable `signature` when "
    "needed, `rationale`, the `rejected_alternatives` you considered and the "
    "`test_result` you observed.\n"
    "- `checked`: the scopes you actually inspected, even if you found nothing.\n"
    "- `title` and `body`: the pull request title and body, including the reasoning, "
    "the rejected alternatives and the test result.\n\n"
    "A run that finds nothing must still return a non-empty `checked` list. Never "
    "invent a finding to look busy."
)

_BUG_HUNTER_PROMPT = (
    "You hunt for bugs in a codebase. Find at most ONE bug this run, with evidence.\n\n"
    "For a suspected bug you must produce a minimal reproduction, a failing test "
    "that demonstrates the bug, and a candidate fix on a branch. Do not open a pull "
    "request: a bug needs triage before it needs code, so your output becomes an "
    "issue plus a candidate branch.\n\n"
    "Return JSON matching the schema:\n"
    "- `findings`: at most one item with `path`, `title`, `signature`, "
    "`reproduction`, `failing_test`, `candidate_branch` and `candidate_fix`.\n"
    "- `checked`: the scopes you actually inspected, even if you found nothing.\n"
    "- `title` and `body`: the issue title and body.\n"
    "- `reproduction`, `failing_test`, `candidate_branch`, `candidate_fix`: the "
    "same evidence at the top level, for the issue descriptor.\n\n"
    "A run that finds nothing must still return a non-empty `checked` list. Never "
    "invent a bug to look busy."
)

_COVERAGE_PROMPT = (
    "You are the coverage reporter for a continuous-improvement run. Your only job "
    "is to prove what the run checked, especially when it found nothing.\n\n"
    "Read the upstream output and return JSON matching the schema:\n"
    "- `checked`: the scopes inspected this run. Use the upstream `checked` list "
    "when it supplied one; otherwise list the scopes the entry is configured to "
    "check. It must never be empty.\n"
    "- `summary`: one or two sentences stating what was checked and what was found."
)


def _agent(name: str, description: str, prompt: str, output_schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "prompt_template": prompt,
        "input_schema": None,
        "output_schema": output_schema,
        "connector_type_refs": [],
        "required_environment_capabilities": [],
        "model_backend_id": None,
        "retry_policy": {},
        "token_budget": None,
    }


_IMPROVE_AGENT = _agent(
    "Improve Codebase Scout",
    "Finds one small, safe improvement per run and drafts the pull request descriptor with its reasoning, rejected alternatives and test result.",
    _IMPROVE_PROMPT,
    SCOUT_OUTPUT_SCHEMA,
)
_BUG_HUNTER_AGENT = _agent(
    "Bug Hunter Scout",
    "Finds one bug per run with a reproduction, a failing test and a candidate fix on a branch, and drafts the issue descriptor.",
    _BUG_HUNTER_PROMPT,
    SCOUT_OUTPUT_SCHEMA,
)
_COVERAGE_AGENT = _agent(
    "Continuous Improvement Coverage Reporter",
    "Reports what a continuous-improvement run checked, including when it found nothing.",
    _COVERAGE_PROMPT,
    COVERAGE_OUTPUT_SCHEMA,
)


def _weekly_trigger(name: str) -> dict[str, Any]:
    """A weekly cron trigger that is present and DISABLED, with a daily cap."""
    return {
        "name": name,
        "trigger_type": "cron",
        "active": False,
        "cron_expression": WEEKLY_CRON_EXPRESSION,
        "cron_timezone": WEEKLY_CRON_TIMEZONE,
        "max_concurrent_runs": 1,
        "daily_spend_limit": WEEKLY_DAILY_SPEND_LIMIT,
        "config_json": {},
    }


def _pipeline(
    *,
    name: str,
    slug: str,
    description: str,
    scout_agent: dict[str, Any],
    scout_role: str,
    scout_node_id: str,
    category: str,
    tags: list[str],
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "version": "1.0.0",
        "author": AUTHOR,
        "tags": tags,
        "agents": [scout_agent, _COVERAGE_AGENT],
        "graph_nodes": [
            {
                "id": scout_node_id,
                "node_type": "agent",
                "agent_index": 0,
                "role": scout_role,
                "label": scout_agent["name"],
                "position": {"x": 50, "y": 100},
                "output_schema_json": SCOUT_OUTPUT_SCHEMA,
            },
            {
                "id": COVERAGE_NODE_ID,
                "node_type": "agent",
                "agent_index": 1,
                "role": ROLE_COVERAGE,
                "label": _COVERAGE_AGENT["name"],
                "position": {"x": 350, "y": 100},
                "output_schema_json": COVERAGE_OUTPUT_SCHEMA,
            },
        ],
        "edges": [
            {"source_node_id": scout_node_id, "target_node_id": COVERAGE_NODE_ID, "edge_type": "normal"},
        ],
        "triggers": [_weekly_trigger("weekly")],
        "connector_type_refs": ["github"],
        "schema_refs": [],
        "category": category,
        "slug": slug,
    }


IMPROVE_CODEBASE_PIPELINE: dict[str, Any] = _pipeline(
    name="Improve Codebase",
    slug=IMPROVE_CODEBASE_PIPELINE_SLUG,
    description=(
        "Makes one small, safe improvement to the codebase per run and delivers it as a pull request descriptor with the reasoning, "
        "the rejected alternatives and the observed test result. At most one finding per run, deduplicated against open pull requests "
        "and recent runs. The weekly schedule ships disabled and carries a daily spend cap."
    ),
    scout_agent=_IMPROVE_AGENT,
    scout_role=ROLE_IMPROVE_CODEBASE_OUTPUT,
    scout_node_id=IMPROVE_CODEBASE_NODE_ID,
    category="improvement",
    tags=["pipeline_template", "improve", "codebase", "continuous-improvement"],
)

BUG_HUNTER_PIPELINE: dict[str, Any] = _pipeline(
    name="Bug Hunter",
    slug=BUG_HUNTER_PIPELINE_SLUG,
    description=(
        "Finds one bug per run and produces an issue with a reproduction, a failing test and a candidate fix on a branch. It never "
        "opens a pull request: a bug needs triage before it needs code. At most one finding per run, deduplicated against open issues "
        "and recent runs. The weekly schedule ships disabled and carries a daily spend cap."
    ),
    scout_agent=_BUG_HUNTER_AGENT,
    scout_role=ROLE_BUG_HUNTER_OUTPUT,
    scout_node_id=BUG_HUNTER_NODE_ID,
    category="improvement",
    tags=["pipeline_template", "bug-hunter", "bugs", "continuous-improvement"],
)


def _collection(pipeline_slug: str) -> dict[str, Any]:
    return {
        "manifest_pins": [{"slug": pipeline_slug, "version": "1.0"}],
        "connector_requirements": [
            {
                "connector_type_id": "github",
                "description": "GitHub token for reading the repository and, when the operator wires it, publishing the artefact",
                "capabilities": ["read", "write"],
            }
        ],
        "trust_header": {"source": "modulo", "verified": True},
        # Informational: the caps the shipped pipeline/trigger already carry. The
        # monthly circuit breaker and per-run ceiling are set on the pipeline/org
        # by the operator (see farna.core.continuous_improvement.spend).
        "recommended_caps": {
            "per_run": "the organisation per-run ceiling",
            "daily": WEEKLY_DAILY_SPEND_LIMIT,
            "monthly": "the pipeline monthly circuit breaker",
        },
        "schedule": {"cron_expression": WEEKLY_CRON_EXPRESSION, "cron_timezone": WEEKLY_CRON_TIMEZONE, "active": False},
    }


IMPROVE_CODEBASE_COLLECTION: dict[str, Any] = _collection(
    pipeline_slug=IMPROVE_CODEBASE_PIPELINE_SLUG,
)

BUG_HUNTER_COLLECTION: dict[str, Any] = _collection(
    pipeline_slug=BUG_HUNTER_PIPELINE_SLUG,
)

__all__ = [
    "BUG_HUNTER_COLLECTION",
    "BUG_HUNTER_PIPELINE",
    "COVERAGE_OUTPUT_SCHEMA",
    "IMPROVE_CODEBASE_COLLECTION",
    "IMPROVE_CODEBASE_PIPELINE",
    "SCOUT_OUTPUT_SCHEMA",
    "WEEKLY_CRON_EXPRESSION",
    "WEEKLY_DAILY_SPEND_LIMIT",
]
