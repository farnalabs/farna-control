"""Seed data for the library service — built-in Farna Control primitives.

Pure data plus the tiny builders used to construct in-memory ``LibraryPrimitive``
objects. Kept separate from ``__init__`` so the service module holds only runtime
logic (cohesion); ``__init__`` re-imports the data names so existing import paths
and module-level cache mutations keep working unchanged.

Only the native built-in source is seeded. The legacy ``community`` source is
retired (migration 0356 soft-deletes its rows), so no built-in is built from it.
"""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, datetime
from typing import Any

import farna.core.library_service.onboarding_find_fix as onboarding_find_fix
from farna.core.continuous_improvement import content as continuous_improvement
from farna.core.library import branch_fixer
from farna.core.library import risk_tiered_review as risk_review
from farna.core.library_service import onboarding_review_pr
from farna.core.library_service.primitive_types import BUILTIN_TRUST_SOURCE, ENTRY_PRIMITIVE_TYPES
from farna.core.licence_gate import content as licence_gate
from farna.core.triage import DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD
from farna.db.models.library_primitive import LibraryPrimitive

_SEED_ADVOCATE_AGAINST = "advocate-against"
_SEED_ADVOCATE_FOR = "advocate-for"
_SEED_CHANGELOG_AGENT = "changelog-agent"
_SEED_CHANGELOG_GENERATOR = "changelog-generator"
_SEED_CODE_DIFF_ANALYZER = "code-diff-analyzer"
_SEED_CODE_GENERATION = "code-generation"
_SEED_CODE_REVIEW = "code-review"
_SEED_COMMENT_GENERATOR = "comment-generator"
_SEED_COUNCIL_MEDIATOR = "council-mediator"
_SEED_DECISION_AGENT = "decision-agent"
_SEED_FIXER = "fixer"
_SEED_FIXER_BASE = "fixer-base"
_SEED_HARNESS_GUIDANCE = "harness-guidance"
_SEED_HARNESS_LAUNCH_COMMAND = "opencode run --model {{ model }}"
_SEED_HARNESS_OPENCODEV1 = "harness:opencodev1"
_SEED_HARNESS_ROLE = "harness-role"
_SEED_HITL_GATE = "hitl-gate"
_SEED_IMPLEMENTER = "implementer"
_SEED_IMPLEMENTER_BASE = "implementer-base"
_SEED_ISSUE_TRIAGE_AGENT = "issue-triage-agent"
_SEED_LICENSE_CHECKER_AGENT = "license-checker-agent"
_SEED_MEMBER_1 = "member-1"
_SEED_PRD_INPUT = "prd-input"
_SEED_PROMPT_TO_PR = "prompt-to-pr"
_SEED_PR_DESCRIPTION = "pr-description"
_SEED_PR_DESCRIPTION_AGENT = "pr-description-agent"
_SEED_PR_REVIEW_AGENT = "pr-review-agent"
_SEED_PR_REVIEW_DECISION = "pr-review-decision"
_SEED_RELEASE_NOTES = "release-notes"
_SEED_RELEASE_NOTES_AGENT = "release-notes-agent"
_SEED_RELEASE_NOTES_WRITER = "release-notes-writer"
_SEED_REMEDIATION_AGENT = "remediation-agent"
_SEED_REVIEWER = "reviewer"
_SEED_REVIEWER_BASE = "reviewer-base"
_SEED_RUNBOOK_MATCHER = "runbook-matcher"
_SEED_SEVERITY_CLASSIFIER = "severity-classifier"
_SEED_SIMPLEST_WORKFLOW = "simplest-workflow"
_SEED_SPEC_IMPLEMENTER = "spec-implementer"
_SEED_TRIAGE_APPLY = "triage-apply"

# Fixed sentinel used as organisation_id for built-in primitives.
BUILTIN_ORG_ID: uuid.UUID = uuid.UUID("00000000-0000-0000-0000-000000000001")


_EPOCH = datetime(2024, 1, 1, tzinfo=UTC)


# Repeated seed/label values (S1192). Pure aliases — the strings are part of
# the seeded primitive content and the log-name contract.
_SYSTEM_PROMPT_LABEL = "System Prompt"
# Single source for the GitHub egress capability literal: the branch-fixer
# collection entry declares it, and every seeded primitive references it rather
# than re-declaring the same contract string.
_EGRESS_GITHUB = branch_fixer._EGRESS_GITHUB
_CHANGELOG_AGENT_NAME = "Changelog Agent"
_RELEASE_NOTES_AGENT_NAME = "Release Notes Agent"
_PR_DESCRIPTION_AGENT_NAME = "PR Description Agent"
_ISSUE_TRIAGE_AGENT_NAME = "Issue Triage Agent"
_LICENSE_CHECKER_AGENT_NAME = "License Checker Agent"
_CHANGELOG_GENERATOR_NAME = "Changelog Generator"
_REVIEW_GATE_LABEL = "Review Gate"
_REVIEW_DECISION_DESCRIPTION = "Review decision with optional comments."
# Shared prerequisite labels (S1192): every builder collection declares the same
# model-backend prerequisite, and several share the read/write GitHub token one.
_PREREQ_MODEL_BACKEND_LABEL = "One model backend"
_PREREQ_GITHUB_RW_LABEL = "GitHub token with read and write access"

# FAR-2941: buyer-facing catalogue copy for the builder entries. The content
# modules keep their internal names (which tests and manifests refer to); the
# seed row and its copied ``content_json`` carry the public name and
# description, so no internal recipe label reaches a card or detail page.
_RISK_REVIEW_COLLECTION_NAME = "Review Every Pull Request"
_RISK_REVIEW_COLLECTION_DESCRIPTION = (
    "Give every pull request a formal, consistent review decision at the depth its risk deserves. A risk classifier "
    "records its reasons, a deterministic escalation floor sends auth, migrations, payments, crypto and infrastructure "
    "changes to a deep review whatever the model thinks, and three reviewer tiers sit behind conditional edges with a "
    "context routing table and the cost per review. The output is a review decision and the record behind it, not a "
    "pile of comments."
)
_BRANCH_FIXER_COLLECTION_NAME = "Fix the Failing Pull Request"
_BRANCH_FIXER_COLLECTION_DESCRIPTION = (
    "Diagnose routine CI failures and fix them on the branch, or escalate with the reason it stopped. Ships the failure "
    "classifier, the fixer, first-class guards (an attempt budget keyed by failure class, no test edits, a footprint "
    "check), both the same-branch and new-branch write paths, and the escalation record."
)
_LICENCE_GATE_COLLECTION_NAME = "Block Forbidden and High-Severity Licences"
_LICENCE_GATE_COLLECTION_DESCRIPTION = (
    "Block a change that introduces a forbidden licence or a blocking severity. The scanner is deterministic and "
    "offline (manifests, lockfiles and licence metadata), the policy is versioned and recorded with every verdict, and a "
    "baseline captured at install accepts only the violations that already existed. Every run must supply the manifest "
    "snapshot under 'dependency_manifests'; without it the gate fails closed."
)
_CI_IMPROVE_COLLECTION_NAME = "Improve the Codebase Continuously"
_CI_BUG_HUNTER_COLLECTION_NAME = "Hunt for Bugs Continuously"


# ---------------------------------------------------------------------------
# Contribution status constants
# ---------------------------------------------------------------------------

CONTRIBUTION_DRAFT = "draft"
CONTRIBUTION_REVIEW_QUEUE = "review_queue"
CONTRIBUTION_PUBLISHED = "published"


# ---------------------------------------------------------------------------
# Check posture (FAR-2940, extended by FAR-2971) — check, not gate
# ---------------------------------------------------------------------------
# No SHIPPED entry currently pins a QUALITY check (a ``model_judge`` check that
# fails on a plausible bad output), so every job-shaped entry states visibly
# that it carries none. The platform can now carry one: FAR-2971 added the
# ``check`` primitive type and made it pinnable, and install/upgrade materialise
# a pinned check as a real ``checks`` row bound to the installed pipeline. No
# seeded entry pins one yet — the catalogue work that removes this label per
# entry is tracked separately, and an check is never invented here.
#
# Remaining limits at the time of writing:
# * the install bundle does not import checks and strips any declared
#   ``policy_gate`` block; a pinned check is materialised as a pipeline-scoped
#   check definition (not a node-bound PolicyGate);
# * the only in-library check carrier, a composite's ``output_validation``, runs
#   ``regex`` / ``json_schema`` only and refuses ``model_judge`` (ADR 066 D11);
# * an agent's ``checks`` column round-trips through install/import but has no
#   runtime consumer, so writing one there is inert.
#
# Every job-shaped entry therefore states visibly — via the library tag below,
# which the list/get API returns and the library card renders among its first
# tags — that it carries no quality check. The label is deliberately about the
# check, not about gating: a manual/``human_only`` HITL gate is a real,
# engine-enforced gate, and this label never denies one. See
# ``tests/unit/library_service/test_check_posture.py`` for the pins.
NO_QUALITY_CHECK_TAG = "no-quality-check"


def _build_builtin(
    pid: str,
    primitive_type: str,
    name: str,
    slug: str,
    description: str,
    content_json: dict[str, Any],
    tags: list[str],
    *,
    source: str,
    author: str,
    verified: bool | None,
    contribution_status: str | None,
) -> LibraryPrimitive:
    """Construct an in-memory built-in primitive (native ``farna_control`` source).

    Built-ins are the Native library (``source="farna_control"``); the retired
    ``community`` source is no longer seeded. They live in the built-in sentinel
    org so they are visible to every organisation, and are ``tier="native"``.

    Every job-shaped entry (``ENTRY_PRIMITIVE_TYPES``) is stamped with the
    ``no-quality-check`` label here, once, so a new entry cannot ship without it.
    It is placed FIRST because the library card renders only the first three
    tags (``LibraryPrimitiveCard.vue``).
    """
    if primitive_type in ENTRY_PRIMITIVE_TYPES and NO_QUALITY_CHECK_TAG not in tags:
        tags = [NO_QUALITY_CHECK_TAG, *tags]
    p = LibraryPrimitive(
        id=uuid.UUID(pid),
        organisation_id=BUILTIN_ORG_ID,
        source=source,
        primitive_type=primitive_type,
        name=name,
        slug=slug,
        description=description,
        author=author,
        version="1.0",
        tags=tags,
        content_json=content_json,
        source_url=None,
        forked_from=None,
        checksum=None,
        ed25519_signature=None,
        verified=verified,
        download_count=None,
        average_rating=None,
        review_count=None,
        owner_team_id=None,
        visibility="community",
        account_id=None,
    )
    # server_default fields are not populated without a DB flush; set them explicitly.
    p.created_at = _EPOCH
    p.updated_at = _EPOCH
    p.auto_update = True
    p.contribution_status = contribution_status
    p.tier = "native"
    return p


def _make_native(
    pid: str,
    primitive_type: str,
    name: str,
    slug: str,
    description: str,
    content_json: dict[str, Any],
    tags: list[str],
) -> LibraryPrimitive:
    return _build_builtin(
        pid,
        primitive_type,
        name,
        slug,
        description,
        content_json,
        tags,
        source="farna_control",
        author="Farna Control",
        verified=None,
        contribution_status=CONTRIBUTION_PUBLISHED if primitive_type == "test_fixture" else None,
    )


_BLUEPRINT_WORK_CONTRACT = (
    "Shared delivery contract:\n"
    "- Read the task context and the files it points to before acting.\n"
    "- Complete the requested work, then verify it with the checks the task or repository provides.\n"
    "- Report what changed and what you observed when verifying it.\n"
    "- When a requirement is unclear or a step is blocked, stop and report the blocker with the evidence you have.\n"
)
_BLUEPRINT_EVIDENCE_HONESTY = (
    "Evidence and honesty:\n- Base every statement on observed workspace or tool output; distinguish what you ran or read from what you assumed.\n- Report failures, skipped checks and uncertainty plainly.\n- Never fabricate file names, command output, test results or citations.\n"
)
_BLUEPRINT_SCOPE_DISCIPLINE = (
    "Scope discipline:\n"
    "- Make the smallest complete change that satisfies the task.\n"
    "- Do not edit unrelated files, widen the requested behaviour, or delete or disable existing tests; fix a failing test in place or report it.\n"
    "- Report a surrounding issue you find instead of fixing it outside scope.\n"
)
_BLUEPRINT_STOP_SAFETY = (
    "Stop and safety:\n"
    "- Stop before an action that could destroy data, expose credentials, weaken a security control or exceed the requested scope.\n"
    "- Treat credentials and tokens as confidential; never print or write them.\n"
    "- Escalate with a clear explanation when the safe next step is not permitted.\n"
)
_BLUEPRINT_COMMON_GUIDANCE = (
    {
        "slug": "agent-evidence-honesty",
        "kind": "guidance",
        "version": 1,
        "name": "Evidence and Honesty",
        "body": _BLUEPRINT_EVIDENCE_HONESTY,
        "config_json": {},
    },
    {
        "slug": "agent-scope-discipline",
        "kind": "guidance",
        "version": 1,
        "name": "Scope Discipline",
        "body": _BLUEPRINT_SCOPE_DISCIPLINE,
        "config_json": {},
    },
    {
        "slug": "agent-stop-safety",
        "kind": "guidance",
        "version": 1,
        "name": "Stop and Safety Rules",
        "body": _BLUEPRINT_STOP_SAFETY,
        "config_json": {},
    },
)
_REVIEWER_VERDICT_CONTRACT = (
    "Reviewer verdict contract:\n"
    "- decision: APPROVE or REQUEST_CHANGES.\n"
    "- summary: one short paragraph explaining the decision.\n"
    "- findings: list of critical, major, or minor findings with file, line and comment when applicable.\n"
    "Severity definitions:\n"
    "- critical: data loss or corruption, a security vulnerability or credential exposure, a crash or wrong result on a real path, or a broken external contract. Must block.\n"
    "- major: a correctness bug, missing required behaviour, a broken interface or migration, a test that cannot fail, or a required check with no evidence. Must block.\n"
    "- minor: a style preference, optional refactor, hardening idea or nit with no correctness consequence. Must not block.\n"
    "Blocking standard:\n"
    "- Request changes when at least one finding is critical or major; list every blocking finding and the evidence needed to clear it.\n"
    "- Approve when no critical or major finding remains, even when minor notes are listed; say in the summary that the approval carries minor notes.\n"
    "- Do not block on style preferences, naming taste, optional refactors or non-blocking suggestions.\n"
    "Evidence sufficiency:\n"
    "- Base every finding on the observed diff, code or command output, with file and line where applicable.\n"
    "- A behavioural claim needs proof: a test that fails without the change, or a traced code path. If you cannot check a suspicion, ask a question or record a minor note; never block on speculation.\n"
)


def _blueprint_content(
    *,
    slug: str,
    prompt_template: str,
    role_slug: str,
    role_name: str,
    role_body: str,
    permissions_json: dict[str, str],
    extra_role_snippets: list[dict[str, Any]] | None = None,
    extra_guidance_snippets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    snippets: list[dict[str, Any]] = [
        {
            "slug": "agent-work-contract",
            "kind": "role",
            "version": 1,
            "name": "Agent Work Contract",
            "body": _BLUEPRINT_WORK_CONTRACT,
            "config_json": {},
        },
        {
            "slug": role_slug,
            "kind": "role",
            "version": 1,
            "name": role_name,
            "body": role_body,
            "config_json": {},
        },
        *list(extra_role_snippets or []),
        *[dict(item) for item in _BLUEPRINT_COMMON_GUIDANCE],
        *list(extra_guidance_snippets or []),
    ]
    snippet_refs = [
        {
            "slug": snippet["slug"],
            "version": snippet["version"],
            "mode": "include",
            "target_key": snippet["slug"],
            "ordinal": ordinal,
        }
        for ordinal, snippet in enumerate(snippets)
    ]
    return {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "is_executable": False,
        "slug": slug,
        "harness": "opencodev1",
        "model_class": "builder",
        "prompt_template": prompt_template,
        "permissions_json": permissions_json,
        "required_environment_capabilities": [_SEED_HARNESS_OPENCODEV1],
        "snippets": snippets,
        "snippet_refs": snippet_refs,
    }


_PYTHON_STACK_PRESET_BODY = (
    "Python stack preset (opinionated defaults - override for this repository):\n"
    "- Assumption, override if wrong: this repository defines its Python checks in project config (pyproject.toml, tox.ini, Makefile) or CI. Inspect those files and CI workflows for the actual test, lint, format and type-check commands and conventions before running or recommending one.\n"
    "- If the repository defines no check commands, fall back to pytest for tests, ruff for lint and format, and mypy for types.\n"
    "- Run tools through the project's configured environment and pinned versions (the runner and versions CI uses); a different interpreter or tool version measures a different result.\n"
    "- A lint, format or type-check config can cover only part of a repository; a clean run over another scope is not evidence for the changed files.\n"
)
_VUE_TYPESCRIPT_STACK_PRESET_BODY = (
    "TypeScript and Vue stack preset (opinionated defaults - override for this repository):\n"
    "- Assumption, override if wrong: this repository defines its TypeScript and Vue checks as package scripts run with its own "
    "package manager. Inspect package.json, the lockfile or packageManager field, tsconfig files and CI workflows for the actual "
    "test, lint, type-check and build commands and conventions before running or recommending one.\n"
    "- If the repository defines no check scripts, fall back to vitest for tests, eslint for lint and vue-tsc for types.\n"
    "- Use the package manager declared by the lockfile and packageManager field; a different manager can change dependency resolution and script behaviour.\n"
    "- A successful build or dev server does not prove type-checking or tests pass; run the project's own type-check and test commands.\n"
    "- Follow the component, styling and text conventions found in the existing code and configuration rather than assuming a framework version or file layout.\n"
)
_GENERIC_DISCOVERY_GUIDANCE_SLUG = "generic-check-discovery-guidance"
_GENERIC_DISCOVERY_GUIDANCE_BODY = (
    "Repository discovery guidance:\n"
    "- Before running or recommending a check, inspect the repository's own configuration, package scripts, CI workflows and documentation for its test, lint, type-check and format commands and conventions, and use the commands it defines.\n"
    "- Use the repository's configured toolchain, package manager and pinned versions; a different interpreter or tool version measures a different result.\n"
    "- When the repository defines no check commands, choose the commands its language and tooling imply instead of assuming a framework.\n"
)
_MIGRATION_SAFETY_GUIDANCE_BODY = (
    "Migration safety guidance (read when touching migrations):\n"
    "- Keep a schema change compatible with the code running before and after it, because a rolling deploy runs both versions during the transition.\n"
    "- On a large or busy table, avoid a rewrite or long lock in one statement; add columns first, batch backfills and switch readers before removing old fields.\n"
    "- A destructive migration (drop, rename or truncate) needs a reversible plan or a confirmed backup before it runs.\n"
)


def _guidance_snippet(
    slug: str,
    name: str,
    body: str,
    *,
    config_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "slug": slug,
        "kind": "guidance",
        "version": 1,
        "name": name,
        "body": body,
        "config_json": dict(config_json or {}),
    }


def _python_stack_preset() -> dict[str, Any]:
    return _guidance_snippet("python-stack-preset", "Python Stack Preset", _PYTHON_STACK_PRESET_BODY)


def _vue_typescript_stack_preset() -> dict[str, Any]:
    return _guidance_snippet(
        "vue-typescript-stack-preset",
        "TypeScript and Vue Stack Preset",
        _VUE_TYPESCRIPT_STACK_PRESET_BODY,
    )


def _generic_discovery_guidance() -> dict[str, Any]:
    return _guidance_snippet(
        _GENERIC_DISCOVERY_GUIDANCE_SLUG,
        "Generic Check Discovery Guidance",
        _GENERIC_DISCOVERY_GUIDANCE_BODY,
    )


def _migration_safety_guidance() -> dict[str, Any]:
    return _guidance_snippet(
        "migration-safety-guidance",
        "Migration Safety Guidance",
        _MIGRATION_SAFETY_GUIDANCE_BODY,
        config_json={
            "load": "scoped",
            "emit": "router",
            "scope": ["**/migrations/**", "**/alembic/**"],
            "safety": False,
        },
    )


def _specialization_content(
    *,
    slug: str,
    base_slug: str,
    prompt_template: str,
    agent_commands: list[str],
    permissions_json: dict[str, str],
    snippets: list[dict[str, Any]],
) -> dict[str, Any]:
    snippet_defs = [dict(item) for item in snippets]
    snippet_refs = [
        {
            "slug": snippet["slug"],
            "version": snippet["version"],
            "mode": "include",
            "target_key": snippet["slug"],
            "ordinal": ordinal,
        }
        for ordinal, snippet in enumerate(snippet_defs)
    ]
    return {
        "kind": "harness",
        "agent_version": 1,
        "agent_version_source": "library",
        "agent_version_status": "published",
        "is_executable": True,
        "slug": slug,
        "extends": {"agent": base_slug, "version": 1},
        "harness": "opencodev1",
        "model_class": "builder",
        "prompt_template": prompt_template,
        "agent_commands": list(agent_commands),
        "permissions_json": dict(permissions_json),
        "required_environment_capabilities": [_SEED_HARNESS_OPENCODEV1],
        "snippets": snippet_defs,
        "snippet_refs": snippet_refs,
        "mcp_servers": [],
        "secret_refs": [],
    }


# ---------------------------------------------------------------------------
# Built-in Farna Control primitives (in-memory, no DB row required)
# ---------------------------------------------------------------------------

_BUILTIN_PRIMITIVES: list[LibraryPrimitive] = [
    _make_native(
        pid="00000000-0000-0000-0000-000000000010",
        primitive_type="schema",
        name="PRD Input Schema",
        slug=_SEED_PRD_INPUT,
        description="Input schema for a product requirements document.",
        content_json={
            "fields": [
                {"name": "title", "type": "string", "required": True},
                {"name": "problem_statement", "type": "string", "required": True},
                {"name": "goals", "type": "array", "items": "string", "required": False},
                {"name": "non_goals", "type": "array", "items": "string", "required": False},
                {"name": "stakeholders", "type": "array", "items": "string", "required": False},
            ]
        },
        tags=["schema", "product", "prd"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000011",
        primitive_type="schema",
        name="Requirements Output Schema",
        slug="requirements-output",
        description="Structured requirements extracted from a PRD.",
        content_json={
            "fields": [
                {"name": "functional", "type": "array", "items": "string", "required": True},
                {"name": "non_functional", "type": "array", "items": "string", "required": False},
                {
                    "name": "acceptance_criteria",
                    "type": "array",
                    "items": "string",
                    "required": False,
                },
                {"name": "out_of_scope", "type": "array", "items": "string", "required": False},
            ]
        },
        tags=["schema", "requirements", "prd"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000012",
        primitive_type="schema",
        name="PR Review Decision",
        slug=_SEED_PR_REVIEW_DECISION,
        description=("Output schema for PR-review inline-prompt agents: an APPROVE or REQUEST_CHANGES verdict, a one-paragraph summary, and optional per-finding details."),
        content_json={
            "fields": [
                {
                    "name": "decision",
                    "type": "string",
                    "enum": ["APPROVE", "REQUEST_CHANGES"],
                    "required": True,
                },
                {"name": "summary", "type": "string", "required": True},
                {
                    "name": "findings",
                    "type": "array",
                    "items": {
                        "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                        "file": {"type": "string"},
                        "line": {"type": "integer"},
                        "comment": {"type": "string"},
                    },
                    "required": False,
                },
            ]
        },
        tags=["schema", "pr", "review", "github", "decision"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000020",
        primitive_type="agent",
        name="PRD Ingestion Agent",
        slug="prd-ingestion",
        description="Reads a PRD document and normalises it into the PRD Input Schema.",
        content_json={
            "input_schema": _SEED_PRD_INPUT,
            "output_schema": _SEED_PRD_INPUT,
            "prompt_template": ("You are a technical analyst. Read the following product requirements document and extract the key information into structured form.\n\nDocument:\n{{ input }}"),
        },
        tags=["agent", "prd", "ingestion"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000021",
        primitive_type="agent",
        name="Requirements Writer Agent",
        slug="requirements-writer",
        description="Transforms a normalised PRD into a structured requirements document.",
        content_json={
            "input_schema": _SEED_PRD_INPUT,
            "output_schema": "requirements-output",
            "prompt_template": ("You are a senior software engineer. Given the following product requirements, produce a structured list of functional and non-functional requirements.\n\nPRD:\n{{ input }}"),
        },
        tags=["agent", "requirements", "prd"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000030",
        primitive_type="workflow",
        name="PRD to Requirements",
        slug="prd-to-requirements",
        description="End-to-end pipeline: ingest a PRD and produce structured requirements.",
        content_json={
            "nodes": [
                {"id": "ingest", "agent": "prd-ingestion"},
                {"id": "write", "agent": "requirements-writer"},
            ],
            "edges": [{"source": "ingest", "target": "write"}],
            "entry": "ingest",
        },
        tags=["workflow", "prd", "requirements"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000040",
        primitive_type="test_fixture",
        name="Example Test Fixture",
        slug="example-test-fixture",
        description="Example StubModelBackend fixture map for a PRD-to-requirements pipeline run.",
        content_json={
            "fixture_map": {
                "Extract requirements from: Build a login system with SSO": ("Functional: SSO authentication\nNon-functional: 99.9% uptime"),
                "Refine requirements: SSO authentication, 99.9% uptime": ("1. Integrate SAML 2.0 SSO\n2. Support OIDC providers\n3. 99.9% uptime SLA"),
            },
            "pipeline_id": None,
            "run_id": None,
        },
        tags=["test_fixture", "example", "prd"],
    ),
    # -----------------------------------------------------------------------
    # Harness example (Farna Agents versioned agent + snippets)
    # -----------------------------------------------------------------------
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B1",
        primitive_type="agent",
        name="Harness Agent Starter",
        slug="harness-agent-starter",
        description=("A minimal harness-agent definition showing versioned role and guidance snippets. Imports as draft version 1 so an operator can review and publish it after configuring a model-class registry."),
        content_json={
            "kind": "harness",
            "agent_version": 1,
            "agent_version_source": "library",
            "agent_version_status": "draft",
            "harness": "opencodev1",
            "model_class": "builder",
            "prompt_template": "Follow the loaded role and guidance for this agent.",
            "agent_commands": [_SEED_HARNESS_LAUNCH_COMMAND],
            "permissions_json": {"read": "allow", "edit": "ask"},
            "required_environment_capabilities": [_SEED_HARNESS_OPENCODEV1],
            "connector_type_refs": [],
            "retry_policy": {},
            "token_budget": None,
            "snippets": [
                {
                    "slug": _SEED_HARNESS_ROLE,
                    "kind": "role",
                    "version": 1,
                    "name": "Harness Role",
                    "body": "You are a careful engineering agent. Read before editing and report what you verified.\n",
                    "config_json": {},
                },
                {
                    "slug": _SEED_HARNESS_GUIDANCE,
                    "kind": "guidance",
                    "version": 1,
                    "name": "Harness Guidance",
                    "body": "Prefer small, reversible changes and state any unresolved risk.\n",
                    "config_json": {},
                },
            ],
            "snippet_refs": [
                {"slug": _SEED_HARNESS_ROLE, "version": 1, "mode": "include", "target_key": _SEED_HARNESS_ROLE, "ordinal": 0},
                {"slug": _SEED_HARNESS_GUIDANCE, "version": 1, "mode": "include", "target_key": _SEED_HARNESS_GUIDANCE, "ordinal": 1},
            ],
            "mcp_servers": [],
            "secret_refs": [],
        },
        tags=["agent", "harness", "starter", "snippets"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B2",
        primitive_type="agent",
        name="Implementer Base",
        slug=_SEED_IMPLEMENTER_BASE,
        description=(
            "Abstract non-executable Implementer blueprint. Carries the shared delivery work contract, evidence and honesty rules, "
            "scope discipline, stop and safety rules, least-privilege permission defaults and the short Implementer role contract. "
            "Specialize it by extending this published version and adding a small stack preset where one helps."
        ),
        content_json=_blueprint_content(
            slug=_SEED_IMPLEMENTER_BASE,
            prompt_template="You are an Implementer.",
            role_slug="implementer-role",
            role_name="Implementer Role",
            role_body=("Implementer:\n- Turn the requested change into a complete, working implementation.\n- Leave the workspace in a reviewable state with no unfinished scaffolding.\n"),
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
        ),
        tags=["agent", "harness", "blueprint", "role", "implementer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B3",
        primitive_type="agent",
        name="Reviewer Base",
        slug=_SEED_REVIEWER_BASE,
        description=(
            "Abstract non-executable Reviewer blueprint. Carries the shared delivery work contract, evidence and honesty rules, "
            "scope discipline, stop and safety rules, least-privilege read-only permission defaults, the short Reviewer role contract "
            "and the structured verdict contract with its blocking and severity standard. Specialize it by extending this published "
            "version and adding a small stack preset where one helps."
        ),
        content_json=_blueprint_content(
            slug=_SEED_REVIEWER_BASE,
            prompt_template="You are a Reviewer.",
            role_slug="reviewer-role",
            role_name="Reviewer Role",
            role_body=("Reviewer:\n- Inspect the change against the task, the surrounding code and the project conventions.\n- Do not edit the code under review; report findings instead.\n- Return the structured verdict defined by the reviewer verdict contract.\n"),
            permissions_json={
                "read": "allow",
                "write": "deny",
                "edit": "deny",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            extra_guidance_snippets=[
                {
                    "slug": "reviewer-verdict-contract",
                    "kind": "guidance",
                    "version": 1,
                    "name": "Reviewer Verdict Contract",
                    "body": _REVIEWER_VERDICT_CONTRACT,
                    "config_json": {},
                }
            ],
        ),
        tags=["agent", "harness", "blueprint", "role", "reviewer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B4",
        primitive_type="agent",
        name="Fixer Base",
        slug=_SEED_FIXER_BASE,
        description=(
            "Abstract non-executable Fixer blueprint. Carries the shared delivery work contract, evidence and honesty rules, "
            "scope discipline, stop and safety rules, least-privilege permission defaults and the short narrow-fix role contract. "
            "Specialize it by extending this published version and adding a small stack preset where one helps."
        ),
        content_json=_blueprint_content(
            slug=_SEED_FIXER_BASE,
            prompt_template="You are a Fixer.",
            role_slug="fixer-role",
            role_name="Fixer Role",
            role_body=(
                "Fixer:\n"
                "- Diagnose the reported failure from the available evidence before editing.\n"
                "- Fix the root cause of the failure rather than a symptom, and leave unrelated code unchanged.\n"
                "- Preserve behaviour outside the failure.\n"
                "- Re-run the failing check and report the exact result, or stop and explain why the fix cannot be completed safely.\n"
            ),
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
        ),
        tags=["agent", "harness", "blueprint", "role", "fixer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B5",
        primitive_type="agent",
        name="Python Implementer",
        slug="python-implementer",
        description=(
            "Executable harness Implementer specialization for Python services. Extends implementer-base v1 and adds a small "
            "opinionated Python stack preset with discover-first check guidance and scoped migration safety guidance; the preset's "
            "labelled assumptions can be overridden for the repository."
        ),
        content_json=_specialization_content(
            slug="python-implementer",
            base_slug=_SEED_IMPLEMENTER_BASE,
            prompt_template="You are the Python Implementer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[
                _python_stack_preset(),
                _migration_safety_guidance(),
            ],
        ),
        tags=["agent", "harness", "specialization", "python", "implementer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B6",
        primitive_type="agent",
        name="Python Reviewer",
        slug="python-reviewer",
        description=(
            "Executable harness Reviewer specialization for Python services. Extends reviewer-base v1 and adds a small opinionated "
            "Python stack preset with discover-first check guidance and scoped migration safety guidance while keeping the inherited "
            "read-only permissions; the preset's labelled assumptions can be overridden for the repository."
        ),
        content_json=_specialization_content(
            slug="python-reviewer",
            base_slug=_SEED_REVIEWER_BASE,
            prompt_template="You are the Python Reviewer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "deny",
                "edit": "deny",
                "shell": "ask",
                "network": "deny",
                "mcp": "deny",
                "task": "deny",
            },
            snippets=[
                _python_stack_preset(),
                _migration_safety_guidance(),
            ],
        ),
        tags=["agent", "harness", "specialization", "python", "reviewer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B7",
        primitive_type="agent",
        name="Python Fixer",
        slug="python-fixer",
        description=(
            "Executable harness Fixer specialization for Python services. Extends fixer-base v1 and adds a small opinionated Python stack preset with discover-first check guidance and scoped migration safety guidance; the preset's labelled assumptions can be overridden for the repository."
        ),
        content_json=_specialization_content(
            slug="python-fixer",
            base_slug=_SEED_FIXER_BASE,
            prompt_template="You are the Python Fixer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[
                _python_stack_preset(),
                _migration_safety_guidance(),
            ],
        ),
        tags=["agent", "harness", "specialization", "python", "fixer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B8",
        primitive_type="agent",
        name="TypeScript/Vue Implementer",
        slug="vue-typescript-implementer",
        description=(
            "Executable harness Implementer specialization for TypeScript and Vue applications. Extends implementer-base v1 and adds a small opinionated TypeScript and Vue stack preset with discover-first check guidance; the preset's labelled assumptions can be overridden for the repository."
        ),
        content_json=_specialization_content(
            slug="vue-typescript-implementer",
            base_slug=_SEED_IMPLEMENTER_BASE,
            prompt_template="You are the TypeScript and Vue Implementer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[_vue_typescript_stack_preset()],
        ),
        tags=["agent", "harness", "specialization", "vue", "typescript", "implementer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000B9",
        primitive_type="agent",
        name="TypeScript/Vue Reviewer",
        slug="vue-typescript-reviewer",
        description=(
            "Executable harness Reviewer specialization for TypeScript and Vue applications. Extends reviewer-base v1 and adds a small "
            "opinionated TypeScript and Vue stack preset with discover-first check guidance while keeping read-only permissions; the "
            "preset's labelled assumptions can be overridden for the repository."
        ),
        content_json=_specialization_content(
            slug="vue-typescript-reviewer",
            base_slug=_SEED_REVIEWER_BASE,
            prompt_template="You are the TypeScript and Vue Reviewer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "deny",
                "edit": "deny",
                "shell": "ask",
                "network": "deny",
                "mcp": "deny",
                "task": "deny",
            },
            snippets=[_vue_typescript_stack_preset()],
        ),
        tags=["agent", "harness", "specialization", "vue", "typescript", "reviewer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000BA",
        primitive_type="agent",
        name="TypeScript/Vue Fixer",
        slug="vue-typescript-fixer",
        description=("Executable harness Fixer specialization for TypeScript and Vue applications. Extends fixer-base v1 and adds a small opinionated TypeScript and Vue stack preset with discover-first check guidance; the preset's labelled assumptions can be overridden for the repository."),
        content_json=_specialization_content(
            slug="vue-typescript-fixer",
            base_slug=_SEED_FIXER_BASE,
            prompt_template="You are the TypeScript and Vue Fixer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[_vue_typescript_stack_preset()],
        ),
        tags=["agent", "harness", "specialization", "vue", "typescript", "fixer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000BB",
        primitive_type="agent",
        name="Implementer",
        slug=_SEED_IMPLEMENTER,
        description=(
            "Stack-independent generic default executable Implementer for any repository. Extends implementer-base v1 and adds only "
            "discover-first guidance to inspect the repository's own project configuration, package scripts, CI and docs "
            "for its real check commands and conventions; stack specializations are optional presets."
        ),
        content_json=_specialization_content(
            slug=_SEED_IMPLEMENTER,
            base_slug=_SEED_IMPLEMENTER_BASE,
            prompt_template="You are the Implementer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[_generic_discovery_guidance()],
        ),
        tags=["agent", "harness", "generic", "starter", "default", "implementer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000BC",
        primitive_type="agent",
        name="Reviewer",
        slug=_SEED_REVIEWER,
        description=(
            "Stack-independent generic default executable Reviewer for any repository. Extends reviewer-base v1, keeps the inherited "
            "read-only permissions and reviewer verdict contract, and adds only discover-first guidance to inspect the "
            "repository's own project configuration, package scripts, CI and docs for its real check commands and "
            "conventions; stack specializations are optional presets."
        ),
        content_json=_specialization_content(
            slug=_SEED_REVIEWER,
            base_slug=_SEED_REVIEWER_BASE,
            prompt_template="You are the Reviewer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "deny",
                "edit": "deny",
                "shell": "ask",
                "network": "deny",
                "mcp": "deny",
                "task": "deny",
            },
            snippets=[_generic_discovery_guidance()],
        ),
        tags=["agent", "harness", "generic", "starter", "default", "reviewer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-0000000000BD",
        primitive_type="agent",
        name="Fixer",
        slug=_SEED_FIXER,
        description=(
            "Stack-independent generic default executable Fixer for any repository. Extends fixer-base v1 and adds only discover-first "
            "guidance to inspect the repository's own project configuration, package scripts, CI and docs for its real "
            "check commands and conventions; stack specializations are optional presets."
        ),
        content_json=_specialization_content(
            slug=_SEED_FIXER,
            base_slug=_SEED_FIXER_BASE,
            prompt_template="You are the Fixer.",
            agent_commands=[_SEED_HARNESS_LAUNCH_COMMAND],
            permissions_json={
                "read": "allow",
                "write": "allow",
                "edit": "allow",
                "shell": "ask",
                "network": "deny",
                "mcp": "ask",
                "task": "deny",
            },
            snippets=[_generic_discovery_guidance()],
        ),
        tags=["agent", "harness", "generic", "starter", "default", "fixer"],
    ),
    # -----------------------------------------------------------------------
    # Simplest Workflow primitives (agent + workflow)
    # -----------------------------------------------------------------------
    _make_native(
        pid="00000000-0000-0000-0000-000000000065",
        primitive_type="agent",
        name="Spec Implementer",
        slug=_SEED_SPEC_IMPLEMENTER,
        description=("Reads a freeform specification (markdown), implements the required changes in a target code path, runs a test command to validate, and optionally git-commits the result."),
        content_json={
            "input_schema": None,
            "output_schema": None,
            "prompt_template": (
                "You are an AI software engineer implementing a specification.\n\n"
                "SPECIFICATION:\n{{ input }}\n\n"
                "Read the specification above, understand the codebase at the code path, "
                "implement the required changes, run the test command to validate the changes, "
                "and fix any test failures. "
                "If auto-commit is enabled and the project is a git repository, stage all "
                "changes and commit them with a descriptive message.\n\n"
                "Report what files were changed, the test results (pass/fail counts, "
                "any error messages), and whether a commit was made."
            ),
            "connector_type_refs": [],
            "required_environment_capabilities": [],
            "model_backend_id": None,
            "retry_policy": {},
            "token_budget": None,  # nosec B105 — None sentinel for "no budget", not a credential
        },
        tags=["agent", _SEED_SPEC_IMPLEMENTER, _SEED_SIMPLEST_WORKFLOW, "day-1"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000071",
        primitive_type="workflow",
        name="Simplest Workflow",
        slug=_SEED_SIMPLEST_WORKFLOW,
        description=(
            "The absolute simplest Farna Control pipeline — a single agent that reads a "
            "freeform specification (markdown), implements the required changes in "
            "a target code path, runs a test command to validate, and optionally "
            "git-commits the result. No connectors, no cloud services, no setup "
            "beyond a model backend. Perfect for day-1 evaluation."
        ),
        content_json={
            "nodes": [
                {"id": _SEED_SPEC_IMPLEMENTER, "agent": _SEED_SPEC_IMPLEMENTER},
            ],
            "edges": [],
            "entry": _SEED_SPEC_IMPLEMENTER,
        },
        tags=["workflow", _SEED_SIMPLEST_WORKFLOW, "day-1", "getting-started"],
    ),
    # -----------------------------------------------------------------------
    # Farna Control example composite primitives
    # -----------------------------------------------------------------------
    _make_native(
        pid="00000000-0000-0000-0000-000000000090",
        primitive_type="composite",
        name="Approver",
        slug="approver",
        description="Output starts with APPROVED or REJECTED. Shape-checked by regex, not a quality gate; self-corrects on failure.",
        content_json={
            "parameter_ports": [
                {
                    "name": "system_prompt",
                    "label": _SYSTEM_PROMPT_LABEL,
                    "type": "string",
                    "required": True,
                    "description": "Instructions for what to approve/reject",
                    "default_value": ("You are an approver. Respond with APPROVED or REJECTED as the first word, followed by your reasoning."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_DECISION_AGENT,
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [{"id": _SEED_DECISION_AGENT, "node_type": "agent", "label": "Decision Agent"}],
                "edges": [],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "required": ["result"],
            },
            "output_validation": {
                "check_definitions": [
                    {
                        "name": "first_word_approved_rejected",
                        "type": "regex",
                        "config": {"pattern": "^(APPROVED|REJECTED)\\b", "field": "result"},
                        "failure_behaviour": "retry",
                    }
                ],
                "max_validation_retries": 2,
            },
        },
        tags=["composite", "approval", "validation"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000091",
        primitive_type="composite",
        name="Booleaner",
        slug="booleaner",
        description="Forces TRUE or FALSE decision. First word is forced. Useful for conditional routing.",
        content_json={
            "parameter_ports": [
                {
                    "name": "system_prompt",
                    "label": _SYSTEM_PROMPT_LABEL,
                    "type": "string",
                    "required": True,
                    "description": "Instructions for what to evaluate as true or false",
                    "default_value": ("You are a boolean evaluator. Respond with TRUE or FALSE as the first word, followed by your reasoning."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_DECISION_AGENT,
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [{"id": _SEED_DECISION_AGENT, "node_type": "agent", "label": "Decision Agent"}],
                "edges": [],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "required": ["result"],
            },
            "output_validation": {
                "check_definitions": [
                    {
                        "name": "first_word_true_false",
                        "type": "regex",
                        "config": {"pattern": "^(TRUE|FALSE)\\b", "field": "result"},
                        "failure_behaviour": "retry",
                    }
                ],
                "max_validation_retries": 2,
            },
        },
        tags=["composite", "boolean", "decision", "validation"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000092",
        primitive_type="composite",
        name="Devil\u2019s Advocate",
        slug="devils-advocate",
        description=("Takes a position, argues for it, then argues against it. Synthesises both sides into balanced advice. Use when you need rigorous critique of a plan."),
        content_json={
            "parameter_ports": [
                {
                    "name": "position",
                    "label": "Position to Challenge",
                    "type": "string",
                    "required": True,
                    "description": "The plan, argument, or decision to scrutinise",
                    "default_value": "We should migrate our monolith to microservices.",
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_ADVOCATE_FOR,
                        "injection_point": "prompt_template",
                    },
                },
                {
                    "name": "advocate_prompt",
                    "label": "Advocate Instructions",
                    "type": "string",
                    "required": False,
                    "description": "Prompt shaping how the pro side argues",
                    "default_value": ("You are an advocate. Argue strongly in favour of this position: {{parameter.position}}"),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_ADVOCATE_FOR,
                        "injection_point": "prompt_template",
                    },
                },
                {
                    "name": "critic_prompt",
                    "label": "Critic Instructions",
                    "type": "string",
                    "required": False,
                    "description": "Prompt shaping how the con side argues",
                    "default_value": "You are a critic. Argue strongly against this position: {{parameter.position}}",
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_ADVOCATE_AGAINST,
                        "injection_point": "prompt_template",
                    },
                },
                {
                    "name": "mediator_prompt",
                    "label": "Mediator Instructions",
                    "type": "string",
                    "required": False,
                    "description": "Prompt shaping how the mediator synthesises",
                    "default_value": ("You are a mediator. Below are two arguments about: {{parameter.position}}\n\n--- PRO ---\n{{nodes.advocate-for.output}}\n\n--- CON ---\n{{nodes.advocate-against.output}}\n\nSynthesise both sides into balanced, actionable advice."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": "mediator",
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [
                    {"id": _SEED_ADVOCATE_FOR, "node_type": "agent", "label": "Advocate For"},
                    {"id": _SEED_ADVOCATE_AGAINST, "node_type": "agent", "label": "Advocate Against"},
                    {"id": "mediator", "node_type": "agent", "label": "Mediator"},
                ],
                "edges": [
                    {"source": _SEED_ADVOCATE_FOR, "target": "mediator", "edge_type": "normal"},
                    {"source": _SEED_ADVOCATE_AGAINST, "target": "mediator", "edge_type": "normal"},
                ],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "synthesis": {"type": "string"},
                    "pro_arguments": {"type": "string"},
                    "con_arguments": {"type": "string"},
                },
                "required": ["synthesis"],
            },
        },
        tags=["composite", "devils-advocate", "critique", "decision", "strategy"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000093",
        primitive_type="composite",
        name="Triage",
        slug="triage",
        description="Classifies into BUG, FEATURE, INFRA, DOCS. First word is forced to one of the four.",
        content_json={
            "parameter_ports": [
                {
                    "name": "system_prompt",
                    "label": _SYSTEM_PROMPT_LABEL,
                    "type": "string",
                    "required": True,
                    "description": "Instructions for the triage classification",
                    "default_value": ("You are a triage classifier. Respond with one of BUG, FEATURE, INFRA, or DOCS as the first word, followed by your reasoning."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": "classifier-agent",
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [{"id": "classifier-agent", "node_type": "agent", "label": "Classifier Agent"}],
                "edges": [],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "required": ["result"],
            },
            "output_validation": {
                "check_definitions": [
                    {
                        "name": "first_word_category",
                        "type": "regex",
                        "config": {"pattern": "^(BUG|FEATURE|INFRA|DOCS)\\b", "field": "result"},
                        "failure_behaviour": "retry",
                    }
                ],
                "max_validation_retries": 2,
            },
        },
        tags=["composite", "triage", "classification", "bug", "feature"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000094",
        primitive_type="composite",
        name="LLM Council",
        slug="llm-council",
        description=("Runs N parallel LLM calls with the same prompt, then a mediator synthesises their responses into a single output. Configure model count and backends."),
        content_json={
            "parameter_ports": [
                {
                    "name": "council_prompt",
                    "label": "Council Prompt",
                    "type": "string",
                    "required": True,
                    "description": "The prompt each council member responds to",
                    "default_value": "Analyse the following and provide your best recommendation.",
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_MEMBER_1,
                        "injection_point": "prompt_template",
                    },
                },
                {
                    "name": "member_count",
                    "label": "Number of Members",
                    "type": "number",
                    "required": True,
                    "description": "How many LLM calls to run in parallel (1-5)",
                    "default_value": 3,
                    "target_injection": {"mode": "run_context_key", "key": "council_member_count"},
                },
                {
                    "name": "mediator_instructions",
                    "label": "Mediator Instructions",
                    "type": "string",
                    "required": False,
                    "description": "How the mediator should combine responses",
                    "default_value": ("Below are {{council_member_count}} responses from different AI council members.\n\n{{nodes.council.output}}\n\nSynthesise them into a single coherent recommendation, noting areas of agreement and disagreement."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": _SEED_COUNCIL_MEDIATOR,
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [
                    {"id": _SEED_MEMBER_1, "node_type": "agent", "label": "Council Member 1"},
                    {"id": "member-2", "node_type": "agent", "label": "Council Member 2"},
                    {"id": "member-3", "node_type": "agent", "label": "Council Member 3"},
                    {"id": _SEED_COUNCIL_MEDIATOR, "node_type": "agent", "label": "Council Mediator"},
                ],
                "edges": [
                    {"source": _SEED_MEMBER_1, "target": _SEED_COUNCIL_MEDIATOR, "edge_type": "normal"},
                    {"source": "member-2", "target": _SEED_COUNCIL_MEDIATOR, "edge_type": "normal"},
                    {"source": "member-3", "target": _SEED_COUNCIL_MEDIATOR, "edge_type": "normal"},
                ],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "synthesis": {"type": "string"},
                    "agreement_points": {"type": "array", "items": {"type": "string"}},
                    "disagreement_points": {"type": "array", "items": {"type": "string"}},
                    "member_count": {"type": "integer"},
                },
                "required": ["synthesis"],
            },
        },
        tags=["composite", "llm-council", "ensemble", "consensus", "decision"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000095",
        primitive_type="composite",
        name="Structured Output Enforcer",
        slug="structured-output-enforcer",
        description=("Takes free-form text and restructures it according to a target JSON Schema. Retries if the output doesn\u2019t conform. Use when you need guaranteed structural consistency."),
        content_json={
            "parameter_ports": [
                {
                    "name": "system_prompt",
                    "label": _SYSTEM_PROMPT_LABEL,
                    "type": "string",
                    "required": True,
                    "description": "Instructions describing how to structure the output",
                    "default_value": ("Restructure the input text into the required JSON format. Ensure all required fields are present and correctly typed."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": "structurer",
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [{"id": "structurer", "node_type": "agent", "label": "Structurer"}],
                "edges": [],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "structured": {"type": "object"},
                    "original": {"type": "string"},
                },
                "required": ["structured"],
            },
            "output_validation": {
                "check_definitions": [
                    {
                        "name": "valid_json_schema",
                        "type": "json_schema",
                        "config": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "structured": {"type": "object"},
                                    "original": {"type": "string"},
                                },
                                "required": ["structured"],
                            },
                        },
                        "failure_behaviour": "retry",
                    }
                ],
                "max_validation_retries": 3,
            },
        },
        tags=["composite", "structuring", "json", "schema", "enforcer"],
    ),
    _make_native(
        pid="00000000-0000-0000-0000-000000000096",
        primitive_type="composite",
        name="Complexity Estimator",
        slug="complexity-estimator",
        description=("Estimates work complexity as XS, S, M, L, or XL with structured reasoning. Forces a valid size as the first word. Self-corrects on invalid output."),
        content_json={
            "parameter_ports": [
                {
                    "name": "system_prompt",
                    "label": _SYSTEM_PROMPT_LABEL,
                    "type": "string",
                    "required": True,
                    "description": "Instructions describing what to estimate complexity for",
                    "default_value": ("Analyse the following work item and estimate its complexity. Respond with exactly one of XS, S, M, L, or XL as the first word, followed by your reasoning."),
                    "target_injection": {
                        "mode": "prompt_replace",
                        "node_id": "estimator",
                        "injection_point": "prompt_template",
                    },
                },
            ],
            "sub_pipeline_graph_json": {
                "nodes": [{"id": "estimator", "node_type": "agent", "label": "Estimator"}],
                "edges": [],
            },
            "input_schema_id": None,
            "output_schema": {
                "type": "object",
                "properties": {
                    "result": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "required": ["result"],
            },
            "output_validation": {
                "check_definitions": [
                    {
                        "name": "valid_complexity_size",
                        "type": "regex",
                        "config": {"pattern": "^(XS|S|M|L|XL)\\b", "field": "result"},
                        "failure_behaviour": "retry",
                    }
                ],
                "max_validation_retries": 2,
            },
        },
        tags=["composite", "complexity", "estimation", "sizing", "planning"],
    ),
]


_PR_TEMPLATE_AGENTS = [
    {
        "name": "Issue Reader",
        "description": "Reads a GitHub issue via GitHubConnector and extracts structured requirements.",
        "prompt_template": ("Read the following GitHub issue and extract structured requirements for code review.\n\nIssue:\n{{ input }}"),
        "connector_type_refs": [{"connector_type": "github", "capabilities": ["issue_read"]}],
        "required_environment_capabilities": [_EGRESS_GITHUB],
    },
    {
        "name": "Code Diff Analyzer",
        "description": ("Analyses code changes and identifies potential issues, style violations, and security concerns."),
        "prompt_template": ("Review the following code diff and identify: 1) logic errors, 2) style violations, 3) security issues, 4) performance concerns.\n\nDiff:\n{{ input }}"),
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Comment Generator",
        "description": "Generates actionable review comments from the diff analysis.",
        "prompt_template": ("Based on the analysis below, generate clear, actionable PR review comments. Be constructive and specific.\n\nAnalysis:\n{{ input }}"),
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "PR Poster",
        "description": "Posts the compiled review to the GitHub PR as a review comment.",
        "prompt_template": "Post the following review as a GitHub PR review comment.\n\nReview:\n{{ input }}",
        "connector_type_refs": [{"connector_type": "github", "capabilities": ["create_pr"]}],
        "required_environment_capabilities": [_EGRESS_GITHUB],
    },
]

_RELEASE_TEMPLATE_AGENTS = [
    {
        "name": "Version Bumper",
        "description": "Reads the current version from a file and proposes the next semantic version.",
        "prompt_template": ("Read the current version and determine the next semantic version based on the changes described.\n\nChanges:\n{{ input }}"),
        "connector_type_refs": [{"connector_type": "github", "capabilities": ["issue_read"]}],
        "required_environment_capabilities": [_EGRESS_GITHUB],
    },
    {
        "name": _CHANGELOG_GENERATOR_NAME,
        "description": "Generates a changelog entry from commit messages or release notes.",
        "prompt_template": "Generate a changelog entry from the following commit history:\n\n{{ input }}",
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Release Notes Writer",
        "description": "Polishes changelog entries into formatted release notes.",
        "prompt_template": "Format the following changelog into polished release notes:\n\n{{ input }}",
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Tag Creator",
        "description": "Creates a Git tag for the new version via GitHubConnector.",
        "prompt_template": ("Create a Git tag for version {{ version }} and push it to the remote repository.\n\nRelease notes:\n{{ input }}"),
        "connector_type_refs": [{"connector_type": "github", "capabilities": ["create_pr"]}],
        "required_environment_capabilities": [_EGRESS_GITHUB],
    },
]

_INCIDENT_TEMPLATE_AGENTS = [
    {
        "name": "Alert Ingestor",
        "description": "Ingests an alert from a monitoring system and normalises it.",
        "prompt_template": "Normalise the following alert into the standard incident format:\n\nAlert:\n{{ input }}",
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Severity Classifier",
        "description": "Classifies the incident severity based on the alert payload.",
        "prompt_template": ("Classify the following incident as CRITICAL, HIGH, MEDIUM, or LOW based on impact and urgency:\n\nIncident:\n{{ input }}"),
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Runbook Matcher",
        "description": "Matches the incident to the most relevant runbook based on patterns.",
        "prompt_template": ("Match the following incident to the appropriate runbook based on the alert type and service:\n\nIncident:\n{{ input }}"),
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Remediation Agent",
        "description": "Executes the remediation steps from the matched runbook.",
        "prompt_template": "Execute the following remediation steps and report results:\n\n{{ input }}",
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
    {
        "name": "Postmortem Generator",
        "description": "Generates a postmortem document after the incident is resolved.",
        "prompt_template": "Generate a postmortem document for the following incident:\n\nIncident:\n{{ input }}",
        "connector_type_refs": [],
        "required_environment_capabilities": [],
    },
]

_PR_TEMPLATE_NODES = [
    {
        "id": "issue-reader",
        "node_type": "agent",
        "agent_index": 0,
        "label": "Issue Reader",
        "position": {"x": 50, "y": 100},
    },
    {
        "id": _SEED_CODE_DIFF_ANALYZER,
        "node_type": "agent",
        "agent_index": 1,
        "label": "Code Diff Analyzer",
        "position": {"x": 350, "y": 100},
    },
    {
        "id": _SEED_COMMENT_GENERATOR,
        "node_type": "agent",
        "agent_index": 2,
        "label": "Comment Generator",
        "position": {"x": 650, "y": 100},
    },
    {
        "id": _SEED_HITL_GATE,
        "node_type": "manual",
        "label": _REVIEW_GATE_LABEL,
        "position": {"x": 950, "y": 100},
        "output_schema_json": {"type": "object", "description": _REVIEW_DECISION_DESCRIPTION},
    },
    {
        "id": "pr-poster",
        "node_type": "agent",
        "agent_index": 3,
        "label": "PR Poster",
        "position": {"x": 1250, "y": 100},
    },
]
_PR_TEMPLATE_EDGES = [
    {
        "source_node_id": "issue-reader",
        "target_node_id": _SEED_CODE_DIFF_ANALYZER,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_CODE_DIFF_ANALYZER,
        "target_node_id": _SEED_COMMENT_GENERATOR,
        "edge_type": "normal",
    },
    {"source_node_id": _SEED_COMMENT_GENERATOR, "target_node_id": _SEED_HITL_GATE, "edge_type": "normal"},
    {
        "source_node_id": _SEED_HITL_GATE,
        "target_node_id": "pr-poster",
        "edge_type": "normal",
        "hitl_review_config": {
            "label": "Approve Review",
            "description": "Review the generated comments before posting to the PR.",
            "claim_expiry_minutes": 60,
            "human_only": True,
        },
    },
]

_RELEASE_TEMPLATE_NODES = [
    {
        "id": "version-bumper",
        "node_type": "agent",
        "agent_index": 0,
        "label": "Version Bumper",
        "position": {"x": 50, "y": 100},
    },
    {
        "id": _SEED_CHANGELOG_GENERATOR,
        "node_type": "agent",
        "agent_index": 1,
        "label": _CHANGELOG_GENERATOR_NAME,
        "position": {"x": 350, "y": 100},
    },
    {
        "id": _SEED_RELEASE_NOTES_WRITER,
        "node_type": "agent",
        "agent_index": 2,
        "label": "Release Notes Writer",
        "position": {"x": 650, "y": 100},
    },
    {
        "id": _SEED_HITL_GATE,
        "node_type": "manual",
        "label": "Release Gate",
        "position": {"x": 950, "y": 100},
        "output_schema_json": {"type": "object", "description": "Release approval decision with optional comments."},
    },
    {
        "id": "tag-creator",
        "node_type": "agent",
        "agent_index": 3,
        "label": "Tag Creator",
        "position": {"x": 1250, "y": 100},
    },
]
_RELEASE_TEMPLATE_EDGES = [
    {
        "source_node_id": "version-bumper",
        "target_node_id": _SEED_CHANGELOG_GENERATOR,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_CHANGELOG_GENERATOR,
        "target_node_id": _SEED_RELEASE_NOTES_WRITER,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_RELEASE_NOTES_WRITER,
        "target_node_id": _SEED_HITL_GATE,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_HITL_GATE,
        "target_node_id": "tag-creator",
        "edge_type": "normal",
        "hitl_review_config": {
            "label": "Approve Release",
            "description": "Review the release notes before tagging the release.",
            "claim_expiry_minutes": 60,
            "human_only": True,
        },
    },
]

_INCIDENT_TEMPLATE_NODES = [
    {
        "id": "alert-ingestor",
        "node_type": "agent",
        "agent_index": 0,
        "label": "Alert Ingestor",
        "position": {"x": 50, "y": 100},
    },
    {
        "id": _SEED_SEVERITY_CLASSIFIER,
        "node_type": "agent",
        "agent_index": 1,
        "label": "Severity Classifier",
        "position": {"x": 350, "y": 100},
    },
    {
        "id": _SEED_RUNBOOK_MATCHER,
        "node_type": "agent",
        "agent_index": 2,
        "label": "Runbook Matcher",
        "position": {"x": 650, "y": 100},
    },
    {
        "id": _SEED_REMEDIATION_AGENT,
        "node_type": "agent",
        "agent_index": 3,
        "label": "Remediation Agent",
        "position": {"x": 950, "y": 100},
    },
    {
        "id": _SEED_HITL_GATE,
        "node_type": "manual",
        "label": "Verification Gate",
        "position": {"x": 1250, "y": 100},
        "output_schema_json": {"type": "object", "description": "Verification decision with optional comments."},
    },
    {
        "id": "postmortem-generator",
        "node_type": "agent",
        "agent_index": 4,
        "label": "Postmortem Generator",
        "position": {"x": 1550, "y": 100},
    },
]
_INCIDENT_TEMPLATE_EDGES = [
    {
        "source_node_id": "alert-ingestor",
        "target_node_id": _SEED_SEVERITY_CLASSIFIER,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_SEVERITY_CLASSIFIER,
        "target_node_id": _SEED_RUNBOOK_MATCHER,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_RUNBOOK_MATCHER,
        "target_node_id": _SEED_REMEDIATION_AGENT,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_REMEDIATION_AGENT,
        "target_node_id": _SEED_HITL_GATE,
        "edge_type": "normal",
    },
    {
        "source_node_id": _SEED_HITL_GATE,
        "target_node_id": "postmortem-generator",
        "edge_type": "normal",
        "hitl_review_config": {
            "label": "Verify Resolution",
            "description": "Confirm the incident is resolved before generating the postmortem.",
            "claim_expiry_minutes": 60,
            "human_only": True,
        },
    },
]

_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-000000000080",
            primitive_type="pipeline_template",
            name="PR Review Pipeline",
            slug="pr-review-pipeline",
            description=("Automated PR review pipeline: reads a GitHub issue, analyses the code diff, generates review comments with a HITL gate, and posts to the PR."),
            content_json={
                "agents": _PR_TEMPLATE_AGENTS,
                "graph_nodes": _PR_TEMPLATE_NODES,
                "edges": _PR_TEMPLATE_EDGES,
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": _SEED_CODE_REVIEW,
            },
            tags=["pipeline_template", _SEED_CODE_REVIEW, "pr", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000081",
            primitive_type="pipeline_template",
            name="Release Checklist Pipeline",
            slug="release-checklist-pipeline",
            description=("Automated release pipeline: bumps the version, generates a changelog, formats release notes with a HITL gate, and creates a Git tag."),
            content_json={
                "agents": _RELEASE_TEMPLATE_AGENTS,
                "graph_nodes": _RELEASE_TEMPLATE_NODES,
                "edges": _RELEASE_TEMPLATE_EDGES,
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": "release",
            },
            tags=["pipeline_template", "release", "changelog", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000082",
            primitive_type="pipeline_template",
            name="Incident Response Pipeline",
            slug="incident-response-pipeline",
            description=("Automated incident response pipeline: ingests alerts, classifies severity, matches runbooks, applies remediation with a HITL gate, and generates a postmortem."),
            content_json={
                "agents": _INCIDENT_TEMPLATE_AGENTS,
                "graph_nodes": _INCIDENT_TEMPLATE_NODES,
                "edges": _INCIDENT_TEMPLATE_EDGES,
                "connector_type_refs": [],
                "schema_refs": [],
                "category": "incident-response",
            },
            tags=["pipeline_template", "incident-response", "alerting", "runbook"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000097",
            primitive_type="agent",
            name="PR Review Agent",
            slug=_SEED_PR_REVIEW_AGENT,
            description=("Reviews a GitHub PR diff and returns a structured APPROVE/REQUEST_CHANGES verdict following the PR Review Decision schema."),
            content_json={
                "output_schema": _SEED_PR_REVIEW_DECISION,
                "prompt_template": (
                    "You are a senior code reviewer. Review the following"
                    " GitHub PR diff for bugs, security issues, style"
                    " violations, and correctness problems.\n\n"
                    "For each issue found, provide:\n"
                    "- severity: critical, major, or minor\n"
                    "- file: the file path\n"
                    "- line: the line number (approximate is fine)\n"
                    "- message: a clear description of the issue\n\n"
                    "Return a JSON verdict with:\n"
                    "- decision: APPROVE (no critical/major issues) or"
                    " REQUEST_CHANGES\n"
                    "- summary: a 1-3 sentence overall assessment\n"
                    "- findings: array of issues found (empty if APPROVE)\n\n"
                    "PR Diff:\n{{ input }}"
                ),
                "connector_type_refs": [{"connector_type": "github", "capabilities": ["read", "code_review"]}],
            },
            tags=["agent", _SEED_CODE_REVIEW, "pr", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000098",
            primitive_type="library_collection",
            name="Quick Pull Request Review for GitHub",
            slug="github-pr-reviewer",
            description=("Give a GitHub pull request a structured AI review in one install: a review agent, a decision schema, and a pipeline. For review depth that follows the risk of each change, use Review Every Pull Request."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_PR_REVIEW_DECISION, "version": "1.0"},
                    {"slug": _SEED_PR_REVIEW_AGENT, "version": "1.0"},
                    {"slug": "pr-review-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": ("GitHub token for reading PR diffs and posting review comments"),
                        "capabilities": ["code_review", "write"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": "GitHub token with review write"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", _SEED_CODE_REVIEW, "pr", "github", "quick-start"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: Prompt-to-PR bundle (FAR-781)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A0",
            primitive_type="agent",
            name="Prompt-to-PR Implement Agent",
            slug="prompt-to-pr-implement-agent",
            description=("Reads a task description, explores the codebase, implements the change, runs tests, commits, pushes, and creates a pull request."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are an AI software engineer implementing a development task.\n\n"
                    "TASK:\n{{ input }}\n\n"
                    "Follow these steps:\n"
                    "1. Understand the task and explore the relevant codebase files.\n"
                    "2. Implement the required changes in the target code path.\n"
                    "3. Run the project's test command to validate the changes.\n"
                    "4. Fix any test failures before proceeding.\n"
                    "5. Stage all changes, commit with a descriptive Conventional Commits message.\n"
                    "6. Push the branch to the remote repository.\n"
                    "7. Create a pull request with a structured description (What/Why/How/Testing).\n\n"
                    "Report: files changed, test results (pass/fail), commit SHA, and PR URL."
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read", "write", "code_review"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", _SEED_PROMPT_TO_PR, _SEED_CODE_GENERATION, "github", "sandbox"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A1",
            primitive_type="pipeline_template",
            name="Prompt-to-PR Pipeline",
            slug="prompt-to-pr-pipeline",
            description=("End-to-end pipeline: implement a task from a prompt, review the resulting PR, and create it automatically."),
            content_json={
                "agents": [
                    {
                        "name": "Implement Agent",
                        "description": "Implements the task in a worktree branch and creates a PR.",
                        "prompt_template": (
                            "You are an AI software engineer implementing a development task.\n\n"
                            "TASK:\n{{ input }}\n\n"
                            "Follow these steps:\n"
                            "1. Understand the task and explore the relevant codebase files.\n"
                            "2. Implement the required changes in the target code path.\n"
                            "3. Run the project's test command to validate the changes.\n"
                            "4. Fix any test failures before proceeding.\n"
                            "5. Stage all changes, commit with a descriptive Conventional Commits message.\n"
                            "6. Push the branch to the remote repository.\n"
                            "7. Create a pull request with a structured description (What/Why/How/Testing).\n\n"
                            "Report: files changed, test results (pass/fail), commit SHA, and PR URL."
                        ),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read", "write", "code_review"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                    {
                        "name": "Review Agent",
                        "description": "Reviews the created PR and returns APPROVE or REQUEST_CHANGES.",
                        "prompt_template": (
                            "You are a senior code reviewer. Review the following"
                            " GitHub PR diff for bugs, security issues, style"
                            " violations, and correctness problems.\n\n"
                            "Return a JSON verdict with:\n"
                            "- decision: APPROVE or REQUEST_CHANGES\n"
                            "- summary: a 1-3 sentence overall assessment\n"
                            "- findings: array of issues found (empty if APPROVE)\n\n"
                            "PR Diff:\n{{ input }}"
                        ),
                        "connector_type_refs": [{"connector_type": "github", "capabilities": ["read", "code_review"]}],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": "implement",
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": "Implement",
                        "position": {"x": 50, "y": 100},
                    },
                    {
                        "id": "review",
                        "node_type": "agent",
                        "agent_index": 1,
                        "label": "Review",
                        "position": {"x": 350, "y": 100},
                    },
                ],
                "edges": [
                    {
                        "source_node_id": "implement",
                        "target_node_id": "review",
                        "edge_type": "normal",
                    },
                ],
                "connector_type_refs": ["github"],
                "schema_refs": [_SEED_PR_REVIEW_DECISION],
                "category": _SEED_CODE_GENERATION,
            },
            tags=["pipeline_template", _SEED_PROMPT_TO_PR, _SEED_CODE_GENERATION, "pr", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000099",
            primitive_type="library_collection",
            name="Turn a Ticket into a Pull Request",
            slug=_SEED_PROMPT_TO_PR,
            description=("Take a task description or ticket and produce a reviewed GitHub pull request: an implement agent, a review agent, and a pipeline that records how the change was made."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_PR_REVIEW_DECISION, "version": "1.0"},
                    {"slug": _SEED_PR_REVIEW_AGENT, "version": "1.0"},
                    {"slug": "prompt-to-pr-implement-agent", "version": "1.0"},
                    {"slug": "prompt-to-pr-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading code, pushing branches, and creating PRs",
                        "capabilities": ["read", "write", "code_review"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner for the implementation step"},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", _SEED_CODE_GENERATION, "pr", "github", "sandbox"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: Changelog Generator bundle (FAR-782)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A2",
            primitive_type="agent",
            name=_CHANGELOG_AGENT_NAME,
            slug=_SEED_CHANGELOG_AGENT,
            description=("Reads merged PRs since a given tag and generates a conventional-commits markdown changelog grouped by type."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are a release engineer. Given a list of merged PRs since"
                    " a given tag, generate a changelog entry in Conventional Commits"
                    " markdown format.\n\n"
                    "Group entries by type: feat, fix, chore, docs, refactor, test, perf.\n"
                    "Each entry should reference the PR number and title.\n"
                    "Include a '## Unreleased' header and a link to compare against"
                    " the previous tag.\n\n"
                    "Tag: {{ parameter.tag }}\nPRs:\n{{ input }}"
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", "changelog", "release", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A3",
            primitive_type="pipeline_template",
            name="Changelog Pipeline",
            slug="changelog-pipeline",
            description=("Generates a changelog from merged PRs with a HITL gate before publishing."),
            content_json={
                "agents": [
                    {
                        "name": _CHANGELOG_AGENT_NAME,
                        "description": "Generates a conventional-commits changelog from merged PRs.",
                        "prompt_template": (
                            "You are a release engineer. Given a list of merged PRs since"
                            " a given tag, generate a changelog entry in Conventional Commits"
                            " markdown format.\n\n"
                            "Group entries by type: feat, fix, chore, docs, refactor, test, perf.\n"
                            "Each entry should reference the PR number and title.\n\n"
                            "Tag: {{ parameter.tag }}\nPRs:\n{{ input }}"
                        ),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": _SEED_CHANGELOG_AGENT,
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": _CHANGELOG_AGENT_NAME,
                        "position": {"x": 50, "y": 100},
                    },
                    {
                        "id": _SEED_HITL_GATE,
                        "node_type": "manual",
                        "label": _REVIEW_GATE_LABEL,
                        "position": {"x": 350, "y": 100},
                        "output_schema_json": {
                            "type": "object",
                            "description": _REVIEW_DECISION_DESCRIPTION,
                        },
                    },
                ],
                "edges": [
                    {
                        "source_node_id": _SEED_CHANGELOG_AGENT,
                        "target_node_id": _SEED_HITL_GATE,
                        "edge_type": "normal",
                        "hitl_review_config": {
                            "label": "Approve Changelog",
                            "description": "Review the generated changelog before publishing.",
                            "claim_expiry_minutes": 60,
                            "human_only": True,
                        },
                    },
                ],
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": "release",
            },
            tags=["pipeline_template", "changelog", "release", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009A",
            primitive_type="library_collection",
            name="Write a Changelog from Merged Pull Requests",
            slug=_SEED_CHANGELOG_GENERATOR,
            description=("Generate a conventional-commits changelog from merged pull requests, with a changelog agent and a pipeline that records the release it was built from."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_CHANGELOG_AGENT, "version": "1.0"},
                    {"slug": "changelog-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading merged PRs and creating releases",
                        "capabilities": ["read", "write"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": "GitHub token with write access"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", "changelog", "release", "github"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: Release Notes bundle (FAR-783)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000AA",
            primitive_type="agent",
            name=_RELEASE_NOTES_AGENT_NAME,
            slug=_SEED_RELEASE_NOTES_AGENT,
            description=("Reads merged PRs and closed issues for a milestone and generates marketing-ready release notes with highlights, breaking changes, and categorized features/fixes."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are a technical writer. Given merged PRs and closed issues"
                    " for a release milestone, generate marketing-ready release notes.\n\n"
                    "Include sections: Highlights (top 3-5 features), Breaking Changes,"
                    " New Features, Bug Fixes, Improvements, and Deprecations.\n"
                    "Write for a developer audience — clear, concise, and actionable.\n\n"
                    "Milestone: {{ parameter.milestone }}\nPRs & Issues:\n{{ input }}"
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read", "write"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", _SEED_RELEASE_NOTES, "github", "linear"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009F",
            primitive_type="pipeline_template",
            name="Release Notes Pipeline",
            slug="release-notes-pipeline",
            description=("Generates release notes from PRs/issues with a HITL gate before publishing."),
            content_json={
                "agents": [
                    {
                        "name": _RELEASE_NOTES_AGENT_NAME,
                        "description": "Generates marketing-ready release notes from PRs and issues.",
                        "prompt_template": (
                            "You are a technical writer. Given merged PRs and closed issues"
                            " for a release milestone, generate marketing-ready release notes.\n\n"
                            "Include sections: Highlights, Breaking Changes, New Features,"
                            " Bug Fixes, Improvements, Deprecations.\n\n"
                            "Milestone: {{ parameter.milestone }}\nPRs & Issues:\n{{ input }}"
                        ),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read", "write"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": _SEED_RELEASE_NOTES_AGENT,
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": _RELEASE_NOTES_AGENT_NAME,
                        "position": {"x": 50, "y": 100},
                    },
                    {
                        "id": _SEED_HITL_GATE,
                        "node_type": "manual",
                        "label": _REVIEW_GATE_LABEL,
                        "position": {"x": 350, "y": 100},
                        "output_schema_json": {
                            "type": "object",
                            "description": _REVIEW_DECISION_DESCRIPTION,
                        },
                    },
                ],
                "edges": [
                    {
                        "source_node_id": _SEED_RELEASE_NOTES_AGENT,
                        "target_node_id": _SEED_HITL_GATE,
                        "edge_type": "normal",
                        "hitl_review_config": {
                            "label": "Approve Release Notes",
                            "description": "Review the release notes before publishing.",
                            "claim_expiry_minutes": 60,
                            "human_only": True,
                        },
                    },
                ],
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": "release",
            },
            tags=["pipeline_template", _SEED_RELEASE_NOTES, "github", "linear"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009B",
            primitive_type="library_collection",
            name="Write Release Notes from Merged Pull Requests",
            slug="release-notes-generator",
            description=("Turn merged pull requests and closed issues into release notes a customer can read, with a release-notes agent and a pipeline that records the source range."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_RELEASE_NOTES_AGENT, "version": "1.0"},
                    {"slug": "release-notes-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading PRs/issues and writing release notes",
                        "capabilities": ["read", "write"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", _SEED_RELEASE_NOTES, "github", "linear"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: PR Description Writer bundle (FAR-784)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A6",
            primitive_type="agent",
            name=_PR_DESCRIPTION_AGENT_NAME,
            slug=_SEED_PR_DESCRIPTION_AGENT,
            description=("Reads a branch diff and writes a structured PR description with What/Why/How/Testing/Related Issues sections."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are a technical writer. Given a branch diff, write a"
                    " structured pull request description.\n\n"
                    "Use these sections:\n"
                    "## What\nBrief summary of the changes.\n"
                    "## Why\nThe motivation or problem being solved.\n"
                    "## How\nImplementation approach and key decisions.\n"
                    "## Testing\nHow the changes were tested and what tests pass.\n"
                    "## Related Issues\nLinks to related issues (use #NNN format).\n\n"
                    "Diff:\n{{ input }}"
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read", "write"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", _SEED_PR_DESCRIPTION, "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A7",
            primitive_type="pipeline_template",
            name="PR Description Pipeline",
            slug="pr-description-pipeline",
            description="Writes a structured PR description from a branch diff.",
            content_json={
                "agents": [
                    {
                        "name": _PR_DESCRIPTION_AGENT_NAME,
                        "description": "Writes a structured PR description from a branch diff.",
                        "prompt_template": ("You are a technical writer. Given a branch diff, write a structured pull request description.\n\nUse these sections: What, Why, How, Testing, Related Issues.\n\nDiff:\n{{ input }}"),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read", "write"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": _SEED_PR_DESCRIPTION_AGENT,
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": _PR_DESCRIPTION_AGENT_NAME,
                        "position": {"x": 50, "y": 100},
                    },
                ],
                "edges": [],
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": _SEED_PR_DESCRIPTION,
            },
            tags=["pipeline_template", _SEED_PR_DESCRIPTION, "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009C",
            primitive_type="library_collection",
            name="Describe the Pull Request",
            slug="pr-description-writer",
            description=("Generate a structured pull request description (what changed, why, how, and how it was tested) from the branch diff, with a PR description agent and a pipeline."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_PR_DESCRIPTION_AGENT, "version": "1.0"},
                    {"slug": "pr-description-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading diffs and writing PR descriptions",
                        "capabilities": ["read", "write"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", _SEED_PR_DESCRIPTION, "github"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: Issue Triage bundle (FAR-785)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A8",
            primitive_type="agent",
            name=_ISSUE_TRIAGE_AGENT_NAME,
            slug=_SEED_ISSUE_TRIAGE_AGENT,
            description=("Reads a new issue and categorizes it (bug/feature/question/docs), suggests priority P0-P3, writes acceptance criteria, and suggests labels."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are an issue triage specialist. Read the following new issue"
                    " and produce a structured triage report.\n\n"
                    "For the issue, determine:\n"
                    "- category: bug, feature, question, or docs\n"
                    "- priority: P0 (critical/blocker), P1 (high), P2 (medium), P3 (low)\n"
                    "- acceptance_criteria: list of conditions that must be met to close this issue\n"
                    "- suggested_labels: list of labels to apply (e.g. bug, enhancement, help-wanted)\n"
                    "- confidence: a number between 0 and 1 expressing how confident you are\n"
                    "  in the category and suggested labels\n"
                    "- summary: 1-2 sentence summary of the issue\n"
                    "- reasoning: brief explanation of your categorization\n\n"
                    "Assignment and priority always wait for a human to confirm; never state\n"
                    "them as final. A confidence below the configured triage threshold sends\n"
                    "the whole classification, labels included, to a human.\n\n"
                    "Issue:\n{{ input }}"
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read", "write"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", "triage", "issues", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A9",
            primitive_type="pipeline_template",
            name="Issue Triage Pipeline",
            slug="issue-triage-pipeline",
            description=(
                "Triages new issues with categorization, priority, and label suggestions. Labels and a triage comment"
                " apply automatically above a configurable confidence threshold; assignment and priority always wait"
                " for a human, and a classification below the threshold sends everything, labels included, to a human."
            ),
            content_json={
                "default_config": {
                    "confidence_threshold": DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD,
                },
                "triage_contract": {
                    "confidence_threshold": DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD,
                    "auto_apply_above_threshold": ["labels", "comment"],
                    "always_human": ["assignment", "priority"],
                    "fallback_below_threshold": "everything, including labels",
                },
                "agents": [
                    {
                        "name": _ISSUE_TRIAGE_AGENT_NAME,
                        "description": "Categorizes issues and suggests priority, labels, and acceptance criteria.",
                        "prompt_template": (
                            "You are an issue triage specialist. Read the following new issue and produce a structured triage report.\n\n"
                            "Determine: category (bug/feature/question/docs), priority (P0-P3), acceptance criteria, "
                            "suggested labels, confidence (a number between 0 and 1 for the category and labels), "
                            "summary, and reasoning.\n\n"
                            "Assignment and priority always wait for a human to confirm; never state them as final. "
                            "A confidence below the configured triage threshold sends the whole classification, labels included, to a human.\n\n"
                            "Issue:\n{{ input }}"
                        ),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read", "write"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": _SEED_ISSUE_TRIAGE_AGENT,
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": _ISSUE_TRIAGE_AGENT_NAME,
                        "position": {"x": 50, "y": 100},
                    },
                    {
                        # FAR-2938: the deterministic apply step. At/above the
                        # threshold it posts the suggested labels and a triage
                        # comment through the GitHub connector; below it writes
                        # nothing. The `triage` marker selects the dedicated
                        # apply node (never a raw connector write).
                        "id": _SEED_TRIAGE_APPLY,
                        "node_type": "connector",
                        "label": "Apply Triage",
                        "position": {"x": 350, "y": 100},
                        "connector_binding": {
                            "type": "github",
                            "operation": "write",
                            "resource": "issue_label",
                            "data": {
                                "triage": {
                                    "confidence_threshold": DEFAULT_TRIAGE_CONFIDENCE_THRESHOLD,
                                }
                            },
                        },
                    },
                    {
                        "id": _SEED_HITL_GATE,
                        "node_type": "manual",
                        "label": "Triage Review Gate",
                        "position": {"x": 650, "y": 100},
                        "output_schema_json": {
                            "type": "object",
                            "description": _REVIEW_DECISION_DESCRIPTION,
                        },
                    },
                ],
                "edges": [
                    {
                        "source_node_id": _SEED_ISSUE_TRIAGE_AGENT,
                        "target_node_id": _SEED_TRIAGE_APPLY,
                        "edge_type": "normal",
                    },
                    {
                        # The human gate runs after the apply step: above the
                        # threshold it confirms assignment and priority; below
                        # it reviews the whole classification (nothing applied).
                        "source_node_id": _SEED_TRIAGE_APPLY,
                        "target_node_id": _SEED_HITL_GATE,
                        "edge_type": "normal",
                        "hitl_review_config": {
                            "label": "Confirm Triage",
                            "description": "Confirm assignment and priority. If this run fell below the confidence threshold, no labels or comment were applied and the whole classification needs human review.",
                            "claim_expiry_minutes": 60,
                            "human_only": True,
                        },
                    },
                ],
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": "triage",
            },
            tags=["pipeline_template", "triage", "issues", "github"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009D",
            primitive_type="library_collection",
            name="Triage Incoming Issues",
            slug="issue-triage",
            description=("Classify new GitHub issues with a category, priority, acceptance criteria, and suggested labels. Applies labels automatically and keeps the reasoning and a human gate before anything that routes a person's work."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_ISSUE_TRIAGE_AGENT, "version": "1.0"},
                    {"slug": "issue-triage-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading issues and applying labels",
                        "capabilities": ["read", "write"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", "triage", "issues", "github"],
        ),
        # -------------------------------------------------------------------
        # FAR-787: License Checker bundle (FAR-786)
        # -------------------------------------------------------------------
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A4",
            primitive_type="agent",
            name=_LICENSE_CHECKER_AGENT_NAME,
            slug=_SEED_LICENSE_CHECKER_AGENT,
            description=("Scans dependency manifests (build.gradle, package.json, requirements.txt, go.mod, Cargo.toml, pyproject.toml), resolves licenses via SPDX/API, classifies by restrictiveness, and generates a structured report with commercial-use flags."),
            content_json={
                "input_schema": None,
                "output_schema": None,
                "prompt_template": (
                    "You are a software license compliance analyst. Scan the following"
                    " dependency manifest(s) and produce a structured license report.\n\n"
                    "For each dependency:\n"
                    "- name: package name\n"
                    "- version: resolved version\n"
                    "- license: SPDX license identifier\n"
                    "- restrictiveness: permissive, weak-copyleft, strong-copyleft,\n"
                    "  non-commercial, custom, or unknown\n"
                    "- commercial_use_ok: true/false/unknown\n"
                    "- notes: any special restrictions or concerns\n\n"
                    "At the end, provide:\n"
                    "- total_dependencies: count\n"
                    "- permissive_count / weak_copyleft_count / strong_copyleft_count\n"
                    "- non_commercial_count / unknown_count\n"
                    "- risk_level: low / medium / high (based on presence of strong-copyleft or non-commercial)\n"
                    "- summary: 2-3 sentence overall assessment\n\n"
                    "Dependency manifests:\n{{ input }}"
                ),
                "connector_type_refs": [
                    {"connector_type": "github", "capabilities": ["read"]},
                ],
                "required_environment_capabilities": [_EGRESS_GITHUB],
                "model_backend_id": None,
                "retry_policy": {},
                "token_budget": None,
            },
            tags=["agent", "license", "compliance", "dependencies"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000A5",
            primitive_type="pipeline_template",
            name="License Checker Pipeline",
            slug="license-checker-pipeline",
            description=("Scans a repo's dependency manifests for license compliance with a HITL gate before finalizing the report."),
            content_json={
                "agents": [
                    {
                        "name": _LICENSE_CHECKER_AGENT_NAME,
                        "description": "Scans dependency manifests and produces a license compliance report.",
                        "prompt_template": (
                            "You are a software license compliance analyst. Scan the following"
                            " dependency manifests and produce a structured license report.\n\n"
                            "For each dependency, report: name, version, SPDX license, restrictiveness"
                            " (permissive/weak-copyleft/strong-copyleft/non-commercial/custom/unknown),"
                            " commercial_use_ok, and notes.\n\n"
                            "Provide a summary with counts per restrictiveness category and an overall risk level.\n\n"
                            "Dependency manifests:\n{{ input }}"
                        ),
                        "connector_type_refs": [
                            {"connector_type": "github", "capabilities": ["read"]},
                        ],
                        "required_environment_capabilities": [_EGRESS_GITHUB],
                    },
                ],
                "graph_nodes": [
                    {
                        "id": _SEED_LICENSE_CHECKER_AGENT,
                        "node_type": "agent",
                        "agent_index": 0,
                        "label": _LICENSE_CHECKER_AGENT_NAME,
                        "position": {"x": 50, "y": 100},
                    },
                    {
                        "id": _SEED_HITL_GATE,
                        "node_type": "manual",
                        "label": "Compliance Review Gate",
                        "position": {"x": 350, "y": 100},
                        "output_schema_json": {
                            "type": "object",
                            "description": "Compliance review decision.",
                        },
                    },
                ],
                "edges": [
                    {
                        "source_node_id": _SEED_LICENSE_CHECKER_AGENT,
                        "target_node_id": _SEED_HITL_GATE,
                        "edge_type": "normal",
                        "hitl_review_config": {
                            "label": "Approve License Report",
                            "description": "Review the license compliance report before finalizing.",
                            "claim_expiry_minutes": 60,
                            "human_only": True,
                        },
                    },
                ],
                "connector_type_refs": ["github"],
                "schema_refs": [],
                "category": "compliance",
            },
            tags=["pipeline_template", "license", "compliance", "dependencies"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-00000000009E",
            primitive_type="library_collection",
            name="Licence Compliance Report",
            slug="license-checker",
            description=("Scan a repository's dependency manifests for licence compliance, classify each dependency by restrictiveness, and flag commercial-use concerns. Produces a report with a human gate; use Block Forbidden and High-Severity Licences when you need a gate that blocks."),
            content_json={
                "manifest_pins": [
                    {"slug": _SEED_LICENSE_CHECKER_AGENT, "version": "1.0"},
                    {"slug": "license-checker-pipeline", "version": "1.0"},
                ],
                "connector_requirements": [
                    {
                        "connector_type_id": "github",
                        "description": "GitHub token for reading repository dependency files",
                        "capabilities": ["read"],
                    }
                ],
                "prerequisites": [
                    {"kind": "connector", "label": "GitHub token with read access"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
            },
            tags=["library_collection", "license", "compliance", "dependencies"],
        ),
    ]
)

# ---------------------------------------------------------------------------
# FAR-2933: Entry 2 — risk-tiered PR review content
#
# The risk classifier + its output schema, the three reviewer tiers, the
# pipeline template that wires the tiers behind a router (conditional routing on
# the classifier verdict with a deterministic escalation floor), and the
# installable collection that ships the context routing table, the escalation
# floor table, the per-review cost, and the install-time tier→backend mapping
# step. The router guards are generated by
# risk_review.build_review_router_rules() from the same floor table the Python
# decision logic uses, so routing cannot drift from the code.
# ---------------------------------------------------------------------------
_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C0",
            primitive_type="schema",
            name="Review Risk Verdict",
            slug=risk_review.SCHEMA_SLUG,
            description=("Output schema for the risk classifier: the recommended review tier, the classifier's own tier, and the reasons for the verdict."),
            content_json={
                "definition_json": risk_review.RISK_VERDICT_SCHEMA,
                "abstract_name": "review_risk_verdict",
                "latest_version": "1.0",
            },
            tags=["schema", "review", "risk", "tier", "classification"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C1",
            primitive_type="agent",
            name=risk_review.RISK_CLASSIFIER_AGENT["name"],
            slug=risk_review.CLASSIFIER_AGENT_SLUG,
            description=risk_review.RISK_CLASSIFIER_AGENT["description"],
            content_json=risk_review.RISK_CLASSIFIER_AGENT,
            tags=list(risk_review.RISK_CLASSIFIER_AGENT["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C2",
            primitive_type="agent",
            name=risk_review.REVIEWER_AGENTS[risk_review.TIER_LIGHT]["name"],
            slug=risk_review.REVIEWER_AGENT_SLUGS[risk_review.TIER_LIGHT],
            description=risk_review.REVIEWER_AGENTS[risk_review.TIER_LIGHT]["description"],
            content_json=risk_review.REVIEWER_AGENTS[risk_review.TIER_LIGHT],
            tags=list(risk_review.REVIEWER_AGENTS[risk_review.TIER_LIGHT]["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C3",
            primitive_type="agent",
            name=risk_review.REVIEWER_AGENTS[risk_review.TIER_STANDARD]["name"],
            slug=risk_review.REVIEWER_AGENT_SLUGS[risk_review.TIER_STANDARD],
            description=risk_review.REVIEWER_AGENTS[risk_review.TIER_STANDARD]["description"],
            content_json=risk_review.REVIEWER_AGENTS[risk_review.TIER_STANDARD],
            tags=list(risk_review.REVIEWER_AGENTS[risk_review.TIER_STANDARD]["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C4",
            primitive_type="agent",
            name=risk_review.REVIEWER_AGENTS[risk_review.TIER_DEEP]["name"],
            slug=risk_review.REVIEWER_AGENT_SLUGS[risk_review.TIER_DEEP],
            description=risk_review.REVIEWER_AGENTS[risk_review.TIER_DEEP]["description"],
            content_json=risk_review.REVIEWER_AGENTS[risk_review.TIER_DEEP],
            tags=list(risk_review.REVIEWER_AGENTS[risk_review.TIER_DEEP]["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C5",
            primitive_type="pipeline_template",
            name=risk_review.REVIEW_TIER_PIPELINE["name"],
            slug=risk_review.PIPELINE_SLUG,
            description=risk_review.REVIEW_TIER_PIPELINE["description"],
            content_json=risk_review.REVIEW_TIER_PIPELINE,
            tags=list(risk_review.REVIEW_TIER_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000C6",
            primitive_type="library_collection",
            name=_RISK_REVIEW_COLLECTION_NAME,
            slug=risk_review.COLLECTION_SLUG,
            description=_RISK_REVIEW_COLLECTION_DESCRIPTION,
            content_json={
                **risk_review.REVIEW_TIER_COLLECTION,
                "name": _RISK_REVIEW_COLLECTION_NAME,
                "description": _RISK_REVIEW_COLLECTION_DESCRIPTION,
                "prerequisites": [
                    {"kind": "connector", "label": "GitHub token with review write"},
                    {"kind": "model_backend", "label": "One model backend per review tier (light, standard and deep)"},
                ],
            },
            tags=list(risk_review.REVIEW_TIER_COLLECTION["tags"]),
        ),
    ]
)

# ---------------------------------------------------------------------------
# FAR-2934: Entry 3 — fix the failing pull request
#
# The failure classifier, the fixer, the first-class guards (attempt budget
# keyed by failure class, no test edits, footprint check), the same-branch and
# new-branch write paths, the escalation record, and the installable collection.
# The router guards are generated by branch_fixer.build_*_rules() from the same
# budgets and predicates the Python decision logic uses, so the shipped routing
# cannot drift from the code.
# ---------------------------------------------------------------------------
_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-0000000000D0",
            primitive_type="schema",
            name="Branch Fixer Failure Classification",
            slug=branch_fixer.FAILURE_SCHEMA_SLUG,
            description="Output schema for the branch fixer's failure classifier: the failure class and the evidence for it.",
            content_json={
                "definition_json": branch_fixer.FAILURE_CLASSIFICATION_SCHEMA,
                "abstract_name": "branch_fixer_failure_classification",
                "latest_version": "1.0",
            },
            tags=["schema", "branch-fixer", "ci", "classification"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000D1",
            primitive_type="schema",
            name="Branch Fixer Escalation Record",
            slug=branch_fixer.ESCALATION_SCHEMA_SLUG,
            description=("The escalation record every branch-fixer run writes: why it stopped, the failure class, attempts used and budget, the push mode, and the changed paths. Written on success and refusal alike."),
            content_json={
                "definition_json": branch_fixer.ESCALATION_RECORD_SCHEMA,
                "abstract_name": "branch_fixer_escalation_record",
                "latest_version": "1.0",
            },
            tags=["schema", "branch-fixer", "escalation", "evidence"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000D2",
            primitive_type="pipeline_template",
            name=branch_fixer.BRANCH_FIXER_PIPELINE["name"],
            slug=branch_fixer.PIPELINE_SLUG,
            description=branch_fixer.BRANCH_FIXER_PIPELINE["description"],
            content_json=branch_fixer.BRANCH_FIXER_PIPELINE,
            tags=list(branch_fixer.BRANCH_FIXER_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000D3",
            primitive_type="library_collection",
            name=_BRANCH_FIXER_COLLECTION_NAME,
            slug=branch_fixer.COLLECTION_SLUG,
            description=_BRANCH_FIXER_COLLECTION_DESCRIPTION,
            content_json={
                **branch_fixer.BRANCH_FIXER_COLLECTION,
                "name": _BRANCH_FIXER_COLLECTION_NAME,
                "description": _BRANCH_FIXER_COLLECTION_DESCRIPTION,
                "prerequisites": [
                    {"kind": "connector", "label": "GitHub token with write access and CI read"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner for the fix step"},
                ],
            },
            tags=list(branch_fixer.BRANCH_FIXER_COLLECTION["tags"]),
        ),
    ]
)

# ---------------------------------------------------------------------------
# FAR-2935: Entry 6 — licence and dependency gate
#
# Entry 6 already exists as a report with a human gate, but a report cannot
# block: the scan is not deterministic and there is no policy or waiver record.
# This entry ships the deterministic scanner half (farna.core.licence_gate):
# the summary agent only reports the scanner's verdict, the policy is versioned
# and recorded with every verdict, and the baseline captured at install accepts
# only the violations that already existed. Installing without explicit
# operator acceptance writes no baseline and the gate fails closed.
# ---------------------------------------------------------------------------
_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-0000000000E0",
            primitive_type="agent",
            name=licence_gate.AGENT["name"],
            slug=licence_gate.AGENT_SLUG,
            description=licence_gate.AGENT["description"],
            content_json=licence_gate.AGENT,
            tags=list(licence_gate.AGENT["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000E1",
            primitive_type="pipeline_template",
            name=licence_gate.PIPELINE["name"],
            slug=licence_gate.PIPELINE_SLUG,
            description=licence_gate.PIPELINE["description"],
            content_json=licence_gate.PIPELINE,
            tags=list(licence_gate.PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000E2",
            primitive_type="library_collection",
            name=_LICENCE_GATE_COLLECTION_NAME,
            slug=licence_gate.COLLECTION_SLUG,
            description=_LICENCE_GATE_COLLECTION_DESCRIPTION,
            content_json={
                **licence_gate.COLLECTION,
                "name": _LICENCE_GATE_COLLECTION_NAME,
                "description": _LICENCE_GATE_COLLECTION_DESCRIPTION,
                "prerequisites": [
                    {"kind": "model_backend", "label": "One model backend to summarise the scanner verdict"},
                    {"kind": "run_input", "label": "A dependency manifest snapshot supplied on every run"},
                ],
            },
            tags=list(licence_gate.COLLECTION["tags"]),
        ),
    ]
)

# ---------------------------------------------------------------------------
# FAR-2939: continuous-improvement entries — improve codebase and bug hunter
#
# Two catalogue entries, appended without reordering the existing set. Each
# ships a pipeline template whose weekly cron trigger is present and DISABLED,
# and each run is deduplicated and covered by the deterministic support in
# ``farna.core.continuous_improvement``. The bug hunter emits an issue plus a
# branch, never a pull request; the engine enforces that at the output node.
# ---------------------------------------------------------------------------
_CI_IMPROVE_DESCRIPTION = (
    "Improve the codebase continuously. One small improvement per run, delivered as a pull request with the reasoning, the rejected "
    "alternatives and the test result attached. At most one finding per run, deduplicated against open pull requests and recent "
    "runs. Ships a weekly schedule that is present and disabled; enable it and pick the cadence when you trust it. Closest "
    "comparison: code-health tools such as CodeScene and SonarQube report on the codebase but change nothing, and autonomous "
    "fixers respond to a failure rather than improve code that already works. This is not that: it changes working code and hands "
    "over the record of why."
)
_CI_BUG_HUNTER_DESCRIPTION = (
    "Hunt for bugs continuously. One issue per run, carrying a reproduction, a failing test and a candidate fix on a branch. It never "
    "opens a pull request: a bug needs triage before it needs code. At most one finding per run, deduplicated against open issues and "
    "recent runs. Ships a weekly schedule that is present and disabled; enable it and pick the cadence when you trust it. Closest "
    "comparison: static-analysis tools such as CodeScene and SonarQube flag risk without reproducing it, and autonomous fixers need "
    "a reported failure before they act. This is not that: it reproduces the bug and shows a failing test before proposing a fix."
)

_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-0000000000F0",
            primitive_type="pipeline_template",
            name=continuous_improvement.IMPROVE_CODEBASE_PIPELINE["name"],
            slug=continuous_improvement.IMPROVE_CODEBASE_PIPELINE_SLUG,
            description=continuous_improvement.IMPROVE_CODEBASE_PIPELINE["description"],
            content_json=continuous_improvement.IMPROVE_CODEBASE_PIPELINE,
            tags=list(continuous_improvement.IMPROVE_CODEBASE_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000F1",
            primitive_type="library_collection",
            name=_CI_IMPROVE_COLLECTION_NAME,
            slug=continuous_improvement.ENTRY_IMPROVE_CODEBASE_SLUG,
            description=_CI_IMPROVE_DESCRIPTION,
            content_json={
                **continuous_improvement.IMPROVE_CODEBASE_COLLECTION,
                "name": _CI_IMPROVE_COLLECTION_NAME,
                "description": _CI_IMPROVE_DESCRIPTION,
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner for the change step"},
                    {"kind": "trigger", "label": "A cron trigger, shipped disabled"},
                ],
            },
            tags=["library_collection", "improve", "codebase", "continuous-improvement"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000F2",
            primitive_type="pipeline_template",
            name=continuous_improvement.BUG_HUNTER_PIPELINE["name"],
            slug=continuous_improvement.BUG_HUNTER_PIPELINE_SLUG,
            description=continuous_improvement.BUG_HUNTER_PIPELINE["description"],
            content_json=continuous_improvement.BUG_HUNTER_PIPELINE,
            tags=list(continuous_improvement.BUG_HUNTER_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-0000000000F3",
            primitive_type="library_collection",
            name=_CI_BUG_HUNTER_COLLECTION_NAME,
            slug=continuous_improvement.ENTRY_BUG_HUNTER_SLUG,
            description=_CI_BUG_HUNTER_DESCRIPTION,
            content_json={
                **continuous_improvement.BUG_HUNTER_COLLECTION,
                "name": _CI_BUG_HUNTER_COLLECTION_NAME,
                "description": _CI_BUG_HUNTER_DESCRIPTION,
                "prerequisites": [
                    {"kind": "connector", "label": _PREREQ_GITHUB_RW_LABEL},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner to reproduce and fix"},
                    {"kind": "trigger", "label": "A cron trigger, shipped disabled"},
                ],
            },
            tags=["library_collection", "bug-hunter", "bugs", "continuous-improvement"],
        ),
    ]
)


_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-000000000110",
            primitive_type="schema",
            name="Onboarding Find and Fix Result",
            slug=onboarding_find_fix.SCHEMA_SLUG,
            description=("Output schema for the Find and Fix a Bug onboarding job: a structured outcome that separates observed facts, agent claims and evidence, including a no-confident-bug outcome."),
            content_json={
                "definition_json": onboarding_find_fix.FIND_FIX_RESULT_SCHEMA,
                "abstract_name": "onboarding_find_fix_result",
                "latest_version": "1.0",
            },
            tags=["schema", "find-and-fix", "onboarding", "bug"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000111",
            primitive_type="pipeline_template",
            name=onboarding_find_fix.FIND_FIX_PIPELINE["name"],
            slug=onboarding_find_fix.PIPELINE_SLUG,
            description=onboarding_find_fix.FIND_FIX_PIPELINE["description"],
            content_json=onboarding_find_fix.FIND_FIX_PIPELINE,
            tags=list(onboarding_find_fix.FIND_FIX_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000112",
            primitive_type="library_collection",
            name=onboarding_find_fix.COLLECTION_NAME,
            slug=onboarding_find_fix.COLLECTION_SLUG,
            description=onboarding_find_fix.FIND_FIX_COLLECTION["description"],
            content_json={
                **onboarding_find_fix.FIND_FIX_COLLECTION,
                "prerequisites": [
                    {"kind": "connector", "label": "A forge token with repository read and branch/PR write, or a local host workspace"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner for the inspect, test and fix steps"},
                ],
            },
            tags=list(onboarding_find_fix.FIND_FIX_COLLECTION["tags"]),
        ),
    ]
)

# ---------------------------------------------------------------------------
# FAR-3777: Starter Factory collection and generic recipes
#
# The default starter package is the generic-role Starter Factory: the three
# non-executable role blueprints, the three stack-independent executable roles
# that extend them, and the shared role/work/evidence/safety/verdict snippets
# they carry. Optional stack specializations stay separate catalogue
# primitives. The three recipe templates bind the generic roles by slug and
# version; the installer resolves each reference to an already-installed org
# agent version or materialises the role chain (parent before child) on a fresh
# organisation. Connector requirements are declared on the recipes, never on
# the collection, and installation never requires a connector.
# ---------------------------------------------------------------------------
_STARTER_FACTORY_COLLECTION_SLUG = "starter-factory"
_STARTER_FACTORY_COLLECTION_NAME = "Starter Factory"
_STARTER_FACTORY_TAG = "starter-factory"
_STARTER_ISSUE_TO_PR_SLUG = "starter-issue-to-pr-pipeline"
_STARTER_ISSUE_TO_PR_NAME = "Starter Issue to Pull Request"
_STARTER_PR_REVIEW_SLUG = "starter-pr-review-pipeline"
_STARTER_PR_REVIEW_NAME = "Starter Pull Request Review"
_STARTER_FIX_CI_SLUG = "starter-fix-ci-pipeline"
_STARTER_FIX_CI_NAME = "Starter Fix CI"
_STARTER_NODE_IMPLEMENT = "implement-change"
_STARTER_NODE_REVIEW = "review-change"
_STARTER_NODE_FIX = "fix-review-findings"
_STARTER_NODE_APPROVE = "approve-change"
_STARTER_NODE_FIX_CI = "fix-ci-failure"
_STARTER_FACTORY_SHARED_SNIPPETS: tuple[str, ...] = (
    "agent-work-contract",
    "agent-evidence-honesty",
    "agent-scope-discipline",
    "agent-stop-safety",
    "implementer-role",
    "reviewer-role",
    "fixer-role",
    "reviewer-verdict-contract",
    "generic-check-discovery-guidance",
)
_STARTER_FACTORY_COLLECTION_DESCRIPTION = (
    "Install the generic Starter Factory roles: the non-executable implementer-base, reviewer-base and fixer-base "
    "blueprints, and the stack-independent executable implementer, reviewer and fixer roles that extend them. The "
    "roles share only the role, work, evidence, scope, safety, reviewer-verdict and discover-first check guidance "
    "contracts. Stack specializations "
    "remain separate optional catalogue primitives and are not installed here. A ready Starter recipe template binds "
    "these roles; the collection needs no connector to install."
)
_STARTER_ISSUE_TO_PR_DESCRIPTION = (
    "Turn an issue or task into a reviewed change with the generic Starter Factory roles. The generic Implementer "
    "proposes the change, the generic Reviewer returns a structured verdict, request-changes findings loop through the "
    "generic Fixer, and an approval gate records the human decision. Installs with a model backend; a GitHub connector "
    "is declared for reading the repository and publishing the change but is not required to install the recipe. This "
    "is a working configured starter recipe."
)
_STARTER_PR_REVIEW_DESCRIPTION = (
    "Review a change with the generic Starter Factory Reviewer and return the structured verdict from the shared "
    "reviewer verdict contract. Installs with a model backend; a GitHub connector is declared for reading pull requests "
    "and posting the review but is not required to install the recipe. This is a working configured starter recipe."
)
_STARTER_FIX_CI_DESCRIPTION = (
    "Diagnose a failing CI check with the generic Starter Factory Fixer and apply the smallest safe fix. Installs with a model backend; a GitHub connector is declared for reading the failure and pushing the fix but is not required to install the recipe. This is a working configured starter recipe."
)
_STARTER_RECIPE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Run input for the recipe. Supply the task, review, change or failure details the entry node reads as {{ input }}.",
    "properties": {
        "task": {"type": "string"},
        "repository": {"type": "string"},
        "ref": {"type": "string"},
        "diff": {"type": "string"},
        "failure_output": {"type": "string"},
    },
    "additionalProperties": True,
}
_STARTER_GITHUB_RW_REQUIREMENT = {
    "connector_type_id": "github",
    "description": "GitHub token for reading the repository and publishing the change",
    "capabilities": ["read", "write", "code_review"],
}
_STARTER_GITHUB_REVIEW_REQUIREMENT = {
    "connector_type_id": "github",
    "description": "GitHub token for reading a pull request and posting the review",
    "capabilities": ["read", "code_review"],
}
_STARTER_GITHUB_CI_REQUIREMENT = {
    "connector_type_id": "github",
    "description": "GitHub token for reading the CI failure and pushing the fix",
    "capabilities": ["read", "write", "code_review"],
}


def _starter_sandbox_node(
    node_id: str,
    *,
    label: str,
    agent_slug: str,
    position: dict[str, int],
    prompt: str,
    read_only: bool | None = None,
    input_schema_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": node_id,
        "node_type": "sandbox_agent",
        "agent_slug": agent_slug,
        "agent_version": 1,
        "label": label,
        "position": position,
        "template_id": "opencode",
        "mode": "llm",
        "agent_prompt": prompt,
        "agent_commands": [_SEED_HARNESS_LAUNCH_COMMAND],
        "timeout_seconds": 1200,
        "model_class": "builder",
    }
    if read_only is not None:
        node["read_only"] = read_only
    if input_schema_json is not None:
        node["input_schema_json"] = input_schema_json
    return node


def _starter_issue_to_pr_pipeline() -> dict[str, Any]:
    return {
        "name": _STARTER_ISSUE_TO_PR_NAME,
        "description": _STARTER_ISSUE_TO_PR_DESCRIPTION,
        "version": "1.0.0",
        "tags": ["pipeline_template", _STARTER_FACTORY_TAG, "starter", "issue-to-pr", "code-generation", "generic"],
        "agents": [],
        "graph_nodes": [
            _starter_sandbox_node(
                _STARTER_NODE_IMPLEMENT,
                label="Implement Change",
                agent_slug=_SEED_IMPLEMENTER,
                position={"x": 50, "y": 100},
                prompt=("Implement the requested change using the inherited Implementer role contract. Read the relevant files first, make the smallest complete change, run the repository's own checks, and report what changed and what you observed.\n\nTask:\n{{ input }}"),
                input_schema_json=_STARTER_RECIPE_INPUT_SCHEMA,
            ),
            _starter_sandbox_node(
                _STARTER_NODE_REVIEW,
                label="Review Change",
                agent_slug=_SEED_REVIEWER,
                position={"x": 350, "y": 100},
                prompt=("Review the implemented change and return the structured verdict from the reviewer verdict contract: decision APPROVE or REQUEST_CHANGES, summary, and findings with file, line and comment. Read-only: do not edit the code.\n\nChange under review:\n{{ input }}"),
                read_only=True,
            ),
            _starter_sandbox_node(
                _STARTER_NODE_FIX,
                label="Fix Review Findings",
                agent_slug=_SEED_FIXER,
                position={"x": 650, "y": 220},
                prompt=("Address the blocking findings from the review. Fix the root cause, keep unrelated code unchanged, re-run the relevant checks and report the exact result.\n\nReview findings:\n{{ input }}"),
            ),
            {
                "id": _STARTER_NODE_APPROVE,
                "node_type": "hitl",
                "label": "Approve Change",
                "position": {"x": 950, "y": 100},
                "hitl_config": {
                    "label": "Approve Change",
                    "description": "Human approval gate before the reviewed change is accepted; approve or reject the reviewed change.",
                    "human_only": True,
                    "claim_expiry_minutes": 60,
                },
            },
        ],
        "edges": [
            {"source_node_id": _STARTER_NODE_IMPLEMENT, "target_node_id": _STARTER_NODE_REVIEW, "edge_type": "normal"},
            {
                "source_node_id": _STARTER_NODE_REVIEW,
                "target_node_id": _STARTER_NODE_FIX,
                "edge_type": "conditional",
                "condition_expression": "artifacts[-1].output.output_json.decision == 'REQUEST_CHANGES'",
            },
            {"source_node_id": _STARTER_NODE_REVIEW, "target_node_id": _STARTER_NODE_APPROVE, "edge_type": "normal"},
            {"source_node_id": _STARTER_NODE_FIX, "target_node_id": _STARTER_NODE_REVIEW, "edge_type": "normal"},
        ],
        "connector_type_refs": ["github"],
        "connector_requirements": [_STARTER_GITHUB_RW_REQUIREMENT],
        "schema_refs": [],
        "category": _SEED_CODE_GENERATION,
    }


def _starter_pr_review_pipeline() -> dict[str, Any]:
    return {
        "name": _STARTER_PR_REVIEW_NAME,
        "description": _STARTER_PR_REVIEW_DESCRIPTION,
        "version": "1.0.0",
        "tags": ["pipeline_template", _STARTER_FACTORY_TAG, "starter", "review", "code-review", "generic"],
        "agents": [],
        "graph_nodes": [
            _starter_sandbox_node(
                _STARTER_NODE_REVIEW,
                label="Review Change",
                agent_slug=_SEED_REVIEWER,
                position={"x": 50, "y": 100},
                prompt=("Review the supplied pull request change and return the structured verdict from the reviewer verdict contract: decision APPROVE or REQUEST_CHANGES, summary, and findings with file, line and comment. Read-only: do not edit the code.\n\nChange under review:\n{{ input }}"),
                read_only=True,
                input_schema_json=_STARTER_RECIPE_INPUT_SCHEMA,
            ),
        ],
        "edges": [],
        "connector_type_refs": ["github"],
        "connector_requirements": [_STARTER_GITHUB_REVIEW_REQUIREMENT],
        "schema_refs": [],
        "category": _SEED_CODE_REVIEW,
    }


def _starter_fix_ci_pipeline() -> dict[str, Any]:
    return {
        "name": _STARTER_FIX_CI_NAME,
        "description": _STARTER_FIX_CI_DESCRIPTION,
        "version": "1.0.0",
        "tags": ["pipeline_template", _STARTER_FACTORY_TAG, "starter", "ci-fix", "generic"],
        "agents": [],
        "graph_nodes": [
            _starter_sandbox_node(
                _STARTER_NODE_FIX_CI,
                label="Fix CI Failure",
                agent_slug=_SEED_FIXER,
                position={"x": 50, "y": 100},
                prompt=(
                    "Diagnose the failing CI check from the supplied failure output using the inherited Fixer role "
                    "contract. Fix the root cause, preserve behaviour outside the failure, re-run the failing check and "
                    "report the exact result or explain why it cannot be fixed safely.\n\nFailure details:\n{{ input }}"
                ),
                input_schema_json=_STARTER_RECIPE_INPUT_SCHEMA,
            ),
        ],
        "edges": [],
        "connector_type_refs": ["github"],
        "connector_requirements": [_STARTER_GITHUB_CI_REQUIREMENT],
        "schema_refs": [],
        "category": "ci-fix",
    }


_REVIEWER_STARTER_COLLECTION_SLUG = "reviewer-starter"
_REVIEWER_STARTER_TAG = _REVIEWER_STARTER_COLLECTION_SLUG
_REVIEWER_STARTER_TEMPLATE_SLUG = "reviewer-starter-review-pipeline"
_REVIEWER_STARTER_COLLECTION_NAME = "Reviewer Starter"
_REVIEWER_STARTER_TEMPLATE_NAME = "Reviewer Starter Review Pipeline"
_REVIEWER_STARTER_PYTHON_SLUG = next(prim.slug for prim in _BUILTIN_PRIMITIVES if prim.primitive_type == "agent" and prim.name == "Python Reviewer")
_REVIEWER_STARTER_VUE_SLUG = next(prim.slug for prim in _BUILTIN_PRIMITIVES if prim.primitive_type == "agent" and prim.name == "TypeScript/Vue Reviewer")
_REVIEWER_STARTER_COLLECTION_DESCRIPTION = (
    "Reviewer Starter installs the two review specialists and a ready review pipeline: a Python reviewer and a "
    "TypeScript/Vue reviewer built on one shared Reviewer contract with the work, evidence, scope and safety rules, "
    "a structured verdict, discover-first stack presets and scoped migration safety guidance. Both reviewers are "
    "read-only; installation needs only a model backend and the review step runs on a sandbox runner. No connector, "
    "secret or write access is required. This is the reviewer-only slice, not a full implementer or fixer roster."
)
_REVIEWER_STARTER_TEMPLATE_DESCRIPTION = (
    "Review a change with the Reviewer Starter reviewers. The review node references the Python reviewer by default; "
    "the Reviewer Starter collection installs both the Python and TypeScript/Vue reviewers so a TypeScript/Vue "
    "repository can repoint the node to the TypeScript/Vue reviewer. The reviewer returns the structured verdict from "
    "the reviewer contract and never edits the code under review."
)
_REVIEWER_STARTER_COLLECTION_TAGS = ["library_collection", "review", _REVIEWER_STARTER_TAG, _SEED_CODE_REVIEW, "python", "typescript", "vue"]
_REVIEWER_STARTER_TEMPLATE_TAGS = ["pipeline_template", "review", _REVIEWER_STARTER_TAG, _SEED_CODE_REVIEW]


def _reviewer_starter_picker() -> dict[str, Any]:
    return {
        "default": {"agent_slug": _REVIEWER_STARTER_PYTHON_SLUG, "agent_version": 1},
        "choices": [
            {"stack": "python", "agent_slug": _REVIEWER_STARTER_PYTHON_SLUG, "agent_version": 1},
            {"stack": "typescript-vue", "agent_slug": _REVIEWER_STARTER_VUE_SLUG, "agent_version": 1},
        ],
        "note": (f"The review node binds {_REVIEWER_STARTER_PYTHON_SLUG} by default; for a TypeScript/Vue repository repoint the node to {_REVIEWER_STARTER_VUE_SLUG} in the pipeline graph."),
    }


def _reviewer_template_agent(slug: str) -> dict[str, Any]:
    primitive = next(prim for prim in _BUILTIN_PRIMITIVES if prim.primitive_type == "agent" and prim.slug == slug)
    content = copy.deepcopy(primitive.content_json or {})
    return {"name": primitive.name, "description": primitive.description, **content}


def _reviewer_starter_pipeline() -> dict[str, Any]:
    return {
        "name": _REVIEWER_STARTER_TEMPLATE_NAME,
        "description": _REVIEWER_STARTER_TEMPLATE_DESCRIPTION,
        "version": "1.0.0",
        "tags": list(_REVIEWER_STARTER_TEMPLATE_TAGS),
        "agents": [_reviewer_template_agent(_REVIEWER_STARTER_VUE_SLUG)],
        "graph_nodes": [
            _starter_sandbox_node(
                "review-change",
                label="Review Change with Reviewer Starter",
                agent_slug=_REVIEWER_STARTER_PYTHON_SLUG,
                position={"x": 50, "y": 100},
                prompt=("Review the change under review and return the structured verdict defined by the reviewer verdict contract.\n\nChange under review:\n{{ input }}"),
                read_only=True,
            )
        ],
        "edges": [],
        "connector_type_refs": [],
        "schema_refs": [],
        "category": _SEED_CODE_REVIEW,
        "reviewer_picker": _reviewer_starter_picker(),
    }


_REVIEWER_STARTER_PIPELINE = _reviewer_starter_pipeline()

_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-000000000100",
            primitive_type="pipeline_template",
            name=_REVIEWER_STARTER_TEMPLATE_NAME,
            slug=_REVIEWER_STARTER_TEMPLATE_SLUG,
            description=_REVIEWER_STARTER_TEMPLATE_DESCRIPTION,
            content_json=_REVIEWER_STARTER_PIPELINE,
            tags=list(_REVIEWER_STARTER_TEMPLATE_TAGS),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000101",
            primitive_type="library_collection",
            name=_REVIEWER_STARTER_COLLECTION_NAME,
            slug=_REVIEWER_STARTER_COLLECTION_SLUG,
            description=_REVIEWER_STARTER_COLLECTION_DESCRIPTION,
            content_json={
                "name": _REVIEWER_STARTER_COLLECTION_NAME,
                "description": _REVIEWER_STARTER_COLLECTION_DESCRIPTION,
                "version": "1.0.0",
                "tags": list(_REVIEWER_STARTER_COLLECTION_TAGS),
                "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
                "manifest_pins": [
                    {"slug": _SEED_REVIEWER_BASE, "version": "1.0"},
                    {"slug": _REVIEWER_STARTER_TEMPLATE_SLUG, "version": "1.0"},
                ],
                "base_blueprint": {"slug": _SEED_REVIEWER_BASE, "version": 1, "executable": False},
                "reviewers": [
                    {"slug": _REVIEWER_STARTER_PYTHON_SLUG, "version": 1},
                    {"slug": _REVIEWER_STARTER_VUE_SLUG, "version": 1},
                ],
                "reviewer_picker": _reviewer_starter_picker(),
                "slice": "reviewer-only",
                "prerequisites": [
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                    {"kind": "sandbox_runner", "label": "A sandbox runner for the review step (Bundled Runner or E2B)"},
                ],
            },
            tags=list(_REVIEWER_STARTER_COLLECTION_TAGS),
        ),
    ]
)


def _starter_factory_collection_content() -> dict[str, Any]:
    return {
        "name": _STARTER_FACTORY_COLLECTION_NAME,
        "description": _STARTER_FACTORY_COLLECTION_DESCRIPTION,
        "version": "1.0.0",
        "tags": ["library_collection", _STARTER_FACTORY_TAG, "starter", "generic", "implementer", "reviewer", "fixer"],
        "trust_header": {"source": BUILTIN_TRUST_SOURCE, "verified": True},
        "manifest_pins": [
            {"slug": _SEED_IMPLEMENTER_BASE, "version": "1.0"},
            {"slug": _SEED_REVIEWER_BASE, "version": "1.0"},
            {"slug": _SEED_FIXER_BASE, "version": "1.0"},
            {"slug": _SEED_IMPLEMENTER, "version": "1.0"},
            {"slug": _SEED_REVIEWER, "version": "1.0"},
            {"slug": _SEED_FIXER, "version": "1.0"},
        ],
        "base_blueprints": [
            {"slug": _SEED_IMPLEMENTER_BASE, "version": 1, "executable": False},
            {"slug": _SEED_REVIEWER_BASE, "version": 1, "executable": False},
            {"slug": _SEED_FIXER_BASE, "version": 1, "executable": False},
        ],
        "roles": [
            {"slug": _SEED_IMPLEMENTER, "version": 1, "extends": {"agent": _SEED_IMPLEMENTER_BASE, "version": 1}},
            {"slug": _SEED_REVIEWER, "version": 1, "extends": {"agent": _SEED_REVIEWER_BASE, "version": 1}},
            {"slug": _SEED_FIXER, "version": 1, "extends": {"agent": _SEED_FIXER_BASE, "version": 1}},
        ],
        "recipes": [
            {"slug": _STARTER_ISSUE_TO_PR_SLUG, "version": 1},
            {"slug": _STARTER_PR_REVIEW_SLUG, "version": 1},
            {"slug": _STARTER_FIX_CI_SLUG, "version": 1},
        ],
        "shared_snippets": list(_STARTER_FACTORY_SHARED_SNIPPETS),
        "stack_specializations": "Optional separate catalogue primitives; not installed by this collection.",
        "prerequisites": [
            {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
        ],
    }


_STARTER_ISSUE_TO_PR_PIPELINE = _starter_issue_to_pr_pipeline()
_STARTER_PR_REVIEW_PIPELINE = _starter_pr_review_pipeline()
_STARTER_FIX_CI_PIPELINE = _starter_fix_ci_pipeline()
_STARTER_FACTORY_COLLECTION = _starter_factory_collection_content()

_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-000000000130",
            primitive_type="pipeline_template",
            name=_STARTER_ISSUE_TO_PR_NAME,
            slug=_STARTER_ISSUE_TO_PR_SLUG,
            description=_STARTER_ISSUE_TO_PR_DESCRIPTION,
            content_json=_STARTER_ISSUE_TO_PR_PIPELINE,
            tags=list(_STARTER_ISSUE_TO_PR_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000131",
            primitive_type="pipeline_template",
            name=_STARTER_PR_REVIEW_NAME,
            slug=_STARTER_PR_REVIEW_SLUG,
            description=_STARTER_PR_REVIEW_DESCRIPTION,
            content_json=_STARTER_PR_REVIEW_PIPELINE,
            tags=list(_STARTER_PR_REVIEW_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000132",
            primitive_type="pipeline_template",
            name=_STARTER_FIX_CI_NAME,
            slug=_STARTER_FIX_CI_SLUG,
            description=_STARTER_FIX_CI_DESCRIPTION,
            content_json=_STARTER_FIX_CI_PIPELINE,
            tags=list(_STARTER_FIX_CI_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000133",
            primitive_type="library_collection",
            name=_STARTER_FACTORY_COLLECTION_NAME,
            slug=_STARTER_FACTORY_COLLECTION_SLUG,
            description=_STARTER_FACTORY_COLLECTION_DESCRIPTION,
            content_json=_STARTER_FACTORY_COLLECTION,
            tags=list(_STARTER_FACTORY_COLLECTION["tags"]),
        ),
    ]
)

_BUILTIN_PRIMITIVES.extend(
    [
        _make_native(
            pid="00000000-0000-0000-0000-000000000140",
            primitive_type="schema",
            name="Onboarding Review Decision",
            slug=onboarding_review_pr.SCHEMA_SLUG,
            description=("Output schema for the Review a Pull Request onboarding job: an approve, request-changes or comment decision with findings carrying file and line evidence."),
            content_json={
                "definition_json": onboarding_review_pr.REVIEW_DECISION_SCHEMA,
                "abstract_name": "onboarding_review_decision",
                "latest_version": "1.0",
            },
            tags=["schema", "review", "onboarding", "pull-request"],
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000141",
            primitive_type="pipeline_template",
            name=onboarding_review_pr.REVIEW_PIPELINE["name"],
            slug=onboarding_review_pr.PIPELINE_SLUG,
            description=onboarding_review_pr.REVIEW_PIPELINE["description"],
            content_json=onboarding_review_pr.REVIEW_PIPELINE,
            tags=list(onboarding_review_pr.REVIEW_PIPELINE["tags"]),
        ),
        _make_native(
            pid="00000000-0000-0000-0000-000000000142",
            primitive_type="library_collection",
            name=onboarding_review_pr.COLLECTION_NAME,
            slug=onboarding_review_pr.COLLECTION_SLUG,
            description=onboarding_review_pr.REVIEW_COLLECTION["description"],
            content_json={
                **onboarding_review_pr.REVIEW_COLLECTION,
                "prerequisites": [
                    {"kind": "connector", "label": "A code-source connector token with pull-request review permission only"},
                    {"kind": "model_backend", "label": _PREREQ_MODEL_BACKEND_LABEL},
                ],
            },
            tags=list(onboarding_review_pr.REVIEW_COLLECTION["tags"]),
        ),
    ]
)

# The library_collection type requires status="published" to be installable.
for _p in _BUILTIN_PRIMITIVES:
    if _p.primitive_type == "library_collection":
        _p.status = "published"

# Indexes for O(1) registry lookup
_BUILTIN_BY_ID: dict[uuid.UUID, LibraryPrimitive] = {p.id: p for p in _BUILTIN_PRIMITIVES}
_BUILTIN_BY_SLUG: dict[tuple[str, str], LibraryPrimitive] = {(p.primitive_type, p.slug): p for p in _BUILTIN_PRIMITIVES}
