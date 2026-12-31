"""Feature flag registry — behaviour flags with no commercial tier (FAR-2665).

A flag here is BEHAVIOUR ONLY: a per-org kill switch and a rollout gate. The
commercial question ("is this capability bought?") belongs to
:mod:`farna.core.entitlements`, and a flag therefore does not declare a tier.
``FeatureFlag.tier`` remains as a read-only PROJECTION of the entitlement
registry, kept because the admin catalogue, the plan payload and the MCP feature
list all render it; it is derived, never declared and never read from the DB.

Tier vocabulary in the DB tier_catalog (rank order):
    community (0) — Free tier, all features active without a license
    team      (1) — The one paid tier
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, ClassVar, Protocol

from farna.core.entitlements import entitlement_for_flag, entitlement_key_for_flag, granted_entitlements
from farna.core.license import LicenseData, is_parked

logger = logging.getLogger(__name__)


@dataclass
class FeatureFlag:
    name: str
    description: str
    currently_active: bool = False
    depends_on: list[str] | None = None
    # FAR-2302: whether an ORGANISATION ADMIN may set this flag for their own
    # org. Fail-closed default: a flag that does not explicitly opt in is
    # system-administrator-only, so a new sensitive flag can never be opened to
    # org admins by omission. Only flags no entitlement covers are eligible; the
    # route (``api/routes/admin_org_feature_flags.py``) refuses a paid-tier flag
    # regardless of this value.
    org_admin_settable: bool = False
    # FAR-3323: whether the INSTANCE layer makes this flag available on this
    # install. Mirrors ``feature_flag_catalog.is_active`` (the per-install
    # operator kill switch read into ``FeatureFlagRegistry._inactive_flags``).
    # ``False`` only for an explicit instance kill; an entitlement miss or a
    # code default-off flag is still available here (that is the DEFAULT layer).
    # Provenance is derived from THIS field, never from ``currently_active``,
    # which also folds entitlement, default-OFF and overrides.
    instance_available: bool = True

    @property
    def tier(self) -> str:
        """The plan tier this flag is presented under — a DERIVED projection.

        FAR-2665: a flag no longer declares a tier. "team" means the flag is
        covered by an entitlement in :mod:`farna.core.entitlements`; every other
        flag is "community" behaviour. Kept as a property so the admin
        catalogue, the ``/api/v1/plan`` payload and the MCP feature list keep
        their existing wire shape without a per-consumer rewrite — and so no
        consumer can read a tier out of the DB and reintroduce the FAR-2604
        divergence.
        """
        return "team" if entitlement_key_for_flag(self.name) is not None else "community"

    @property
    def display_name(self) -> str:
        """Authoritative human-facing name for this flag.

        Code-owned, keyed by the flag name — never derived by title-casing the
        internal identifier in a client, so acronyms (MCP, SSO, SCIM) keep
        their true casing and a DB catalogue row cannot drop or spoof it.
        """
        return feature_display_name(self.name)

    @property
    def category(self) -> str:
        """The flag's Admin Features grouping: optional / core / not_configurable.

        Code-owned and fail-closed: an unclassified or unknown flag resolves to
        ``not_configurable``, never to a safely configurable category.
        """
        return feature_category(self.name)

    @property
    def non_configurable_reason(self) -> str | None:
        """Why the organisation cannot alter this flag here, or ``None`` when it can."""
        return feature_non_configurable_reason(self.name)


# FAR-3311: where an effective flag state came from. Served per-flag on the
# ``GET /api/v1/plan`` payload so a client can tell "disabled on this instance"
# (``instance``) from "disabled for this organisation" (``organisation``) — the
# remedies differ — and "off by default" (``default``).
FLAG_SOURCE_INSTANCE = "instance"
FLAG_SOURCE_ORGANISATION = "organisation"
FLAG_SOURCE_DEFAULT = "default"

# FAR-3345: the organisation enablement position for one flag (ADR / design
# ``docs/design/feature-enablement.md`` §2). "Off" is the only position that
# refuses the server call; "Available" and "On" both set the server flag true
# and differ only in the DEFAULT sidebar membership, which is a client concern.
FLAG_POSITION_OFF = "off"
FLAG_POSITION_AVAILABLE = "available"
FLAG_POSITION_ON = "on"
FLAG_POSITIONS: tuple[str, ...] = (FLAG_POSITION_OFF, FLAG_POSITION_AVAILABLE, FLAG_POSITION_ON)


@dataclass(frozen=True)
class FlagResolution:
    """The single authoritative effective state of one flag, with provenance.

    ``active`` is the effective on/off; ``source`` is one of
    ``FLAG_SOURCE_INSTANCE`` (the instance layer decided it — the per-install
    kill switch ``feature_flag_catalog.is_active`` or a system-level test
    override), ``FLAG_SOURCE_ORGANISATION`` (an organisation
    ``feature_overrides`` entry decided it), or ``FLAG_SOURCE_DEFAULT``
    (neither override applies; the tier/entitlement/default-OFF state stands).
    """

    active: bool
    source: str


_KNOWN_FLAGS: list[FeatureFlag] = [
    # ── Community tier ─────────────────────────────────────────────────
    FeatureFlag(
        # check-rename: this is a PERSISTED feature-flag key stored in org
        # plan/feature overrides. It is deliberately NOT renamed with the
        # Eval->Check entity rename - a stored override must never disappear
        # because of a vocabulary change. Keep the stored key ``eval_system``.
        name="eval_system",
        description="Built-in check runner for LLM output quality gates",
    ),
    FeatureFlag(
        name="webhook_trigger",
        description="Trigger pipelines via incoming webhooks",
    ),
    FeatureFlag(
        name="mcp_server",
        description="Expose pipelines as MCP tools",
    ),
    FeatureFlag(
        name="dashboard_charts",
        description="Dashboard trend charts (run activity sparklines)",
        org_admin_settable=True,
    ),
    FeatureFlag(
        name="web_vitals_analytics",
        description="Web Vitals analytics dashboard for monitoring frontend performance",
    ),
    FeatureFlag(
        name="assistant",
        description="Assistant in-app AI assistant",
    ),
    FeatureFlag(
        name="model_backend_management",
        description="Manage LLM backend connections and credentials",
    ),
    FeatureFlag(
        name="user_management",
        description="Basic user management — create, deactivate, and role-assign organisation users",
    ),
    FeatureFlag(
        name="observability",
        description="OpenTelemetry export and LangSmith integration settings",
    ),
    # FAR-2604: these two are Community, not Team. A self-hosted Community
    # install cannot operate without them — the runners page manages the
    # environment profiles every sandbox_agent dispatch resolves, and the
    # email settings are the organisation SMTP configuration that HITL email
    # alerts and readiness alerts send through. Gating either to Team left a
    # Community operator with a page they could reach but a feature they
    # could not use (a "Team Feature" lock plus 402s on every call).
    FeatureFlag(
        name="email_config",
        description="SMTP email configuration for notifications",
    ),
    FeatureFlag(
        name="environment_profiles",
        description="Sandbox environment profiles for code execution",
    ),
    FeatureFlag(
        name="node_environment_profile_binding",
        description="Per-node environment-profile binding and composite runner scope (rollout flag; default off - turning it off stops new node/composite bindings, but roll back only after draining runs with non-default pinned runners)",
    ),
    FeatureFlag(
        name="farna_agents",
        description="Versioned Agents transition flag (gates version-backed Agent create/update responses; legacy inline agents and inline/sandbox nodes keep working while off)",
        org_admin_settable=True,
    ),
    # ADR 066 D20: typed questions (the typed judge question-set mechanism and
    # its hosted judge backing) ships off per organisation. It is a behaviour
    # and egress rollout flag with no commercial tier; enabling it is the
    # organisation's opt-in to the mechanism.
    FeatureFlag(
        name="typed_judge",
        description="Typed questions judging — typed question sets and hosted judge backends (rollout and hosted-egress flag; off per organisation)",
        org_admin_settable=True,
    ),
    # FAR-2663: schema versioning is provenance, not organisation-scale
    # capability — the audit boundary principle puts it in Community. It was
    # gated on the write path as well as the reads, so a Community author could
    # create a schema shell and could never publish a definition (the editor
    # reported "Schema created but version save failed" with no reason, and the
    # onboarding wizard stopped on a 402).
    FeatureFlag(
        name="schema_version_history",
        description="Version history and diff for schema definitions",
    ),
    # ── Entitled capabilities (Team) ───────────────────────────────────
    # FAR-2665: these flags no longer DECLARE a tier. Each is covered by an
    # entitlement in ``core.entitlements`` (identity / audit_evidence /
    # cost_governance) and is active exactly when the licence grants that
    # entitlement. ``error_tracking`` and ``error_forwarders`` used to live in
    # this block and are now plain Community behaviour flags: they are
    # operational/integration capability, not organisation-scale governance.
    FeatureFlag(
        name="sso",
        description="Single sign-on via OIDC / SAML 2.0 providers",
    ),
    FeatureFlag(
        name="team_rbac",
        description="Team-level role-based access control",
    ),
    FeatureFlag(
        name="audit_viewer",
        description="Tamper-evident audit log viewer",
    ),
    FeatureFlag(
        name="admin_spend_limits",
        description="Per-organisation daily spend limits and budgets",
    ),
    FeatureFlag(
        name="admin_cost_controls",
        description="Budget overview, team budgets, alert thresholds, and billing settings",
    ),
    FeatureFlag(
        name="scim",
        description="SCIM 2.0 user and group provisioning",
    ),
    FeatureFlag(
        name="admin_cost_breakdown",
        description="Monthly cost breakdown and anomaly detection across teams",
    ),
    FeatureFlag(
        name="admin_run_retention",
        description="Configure run retention policies and manual purge",
    ),
    # ── Community tier — operational / integration capability (FAR-2665) ──
    # FAR-2665 lowered these five from Team. Each is how a self-hoster operates
    # and integrates their own install — runtime settings, rate limits, plugin
    # management and error tracking/forwarding — not organisation-scale
    # governance, so withholding them stranded a Community operator on pages
    # they could reach but not use. They are Community by not being named by any
    # entitlement, and stay per-org kill-switchable behaviour flags.
    FeatureFlag(
        name="error_tracking",
        description="External error tracking and alerting integrations",
    ),
    FeatureFlag(
        name="error_forwarders",
        description="Dispatch errors to external services via webhooks",
    ),
    FeatureFlag(
        name="rate_limits",
        description="Configure API rate limits",
    ),
    FeatureFlag(
        name="runtime_config",
        description="Runtime configuration overrides",
    ),
    FeatureFlag(
        name="plugin_management",
        description="Manage plugins, connectors, and node categories",
    ),
    # ── Community tier — analytics page (live; frontend shipped in PR #747) ─
    FeatureFlag(
        name="analytics_page",
        description="Run analytics dashboard (rolling-window run/cost/quality series)",
        org_admin_settable=True,
    ),
    # ── Community tier — user-scoped MCP keys (default ON, FAR-2301) ────────
    # Default ON since FAR-2301: a human-linked user-scoped key is already
    # quota-limited, TTL-capped, live-role clamped and attribution-bearing, so
    # the flag is a per-org kill switch rather than an opt-in gate. An org
    # override of ``false`` still disables it (mint and auth both deny).
    FeatureFlag(
        name="user_scoped_mcp_keys",
        description="Per-user MCP API keys (keys operate as their creator's identity)",
        org_admin_settable=True,
    ),
    # ── Community tier — API-key grant-sets (default OFF, FAR-1477 / ADR 058) ──
    FeatureFlag(
        name="api_key_grants",
        description="Explicit capability grant-sets on API keys (role becomes a bundle over grants)",
        org_admin_settable=True,
    ),
    # ── Community tier - SSO unrestricted JIT provisioning (default OFF, FAR-855) ──
    FeatureFlag(
        name="sso_unrestricted_provisioning",
        description=("Allow SSO providers to auto-provision ANY authenticated identity into the organisation (auto_provision=true with no allowed_domains). DANGEROUS: self-service org join for every IdP account. Intentionally not plan-tier gated."),
    ),
    # Retained in the registry only so persisted/catalogued organisations can
    # upgrade without losing compatibility; retired flags are filtered from all
    # customer-facing catalogue and plan responses below.
    FeatureFlag(
        name="lifecycle_map_journeys",
        description="Retired internal Lifecycle Map journey display",
    ),
    # ── Community tier — System Maps authoring and published read model ────────
    # FAR-2595: authoring is a clearly-labelled Beta-preview surface, not
    # dev-mode-only. It stays default-OFF so each organisation opts in, but it
    # is org-admin settable and visible in the customer-facing plan payload.
    FeatureFlag(
        name="system_maps",
        description="Beta preview: System Maps authoring (discovery and map editing)",
        org_admin_settable=True,
    ),
    FeatureFlag(
        name="system_maps_read",
        description="Published System Maps read model",
    ),
    # ── Community tier — webhook notification delivery log (default ON, FAR-2235) ──
    FeatureFlag(
        name="webhook_notification_log",
        description="Webhook notification delivery log (admin delivery-log UI)",
        org_admin_settable=True,
    ),
    # ── Community tier — library collections (FAR-760, default OFF) ───────
    FeatureFlag(
        name="library_collection",
        description="Library collections — pin multiple primitives into a browsable bundle",
        org_admin_settable=True,
    ),
    # ── Community tier — evidence-driven autonomy gating (FAR-1175, default OFF) ──
    FeatureFlag(
        name="autonomy_gating",
        description=(
            "Evidence-driven autonomy gating — a pipeline's HITL gates resolve against its runtime "
            "earned autonomy level, a tripped evidence rule automatically lowers the earned level one "
            "step (enforced; demotion bites in-flight runs at the next gate), and promotion applies "
            "only to new runs (proposals remain shadow-only until S4)"
        ),
        org_admin_settable=True,
    ),
    # ── Community tier — human-linked MCP authority for human_only HITL gates
    # (ADR 063 step 1, FAR-1957; FAR-2281; default OFF). NOT a plan-tier
    # feature: an admin may enable it per-org. The restrictive state is "OFF",
    # so the resolver fails CLOSED to OFF (deny) on any read error.
    FeatureFlag(
        name="mcp_human_linked_hitl_authority",
        description=(
            "Allow a verified human-linked credential to claim, approve or reject "
            "human_only HITL gates over MCP based on persona (ADR 063 step 1, "
            "FAR-2281). Eligible credentials are consent-derived OAuth tokens "
            "and user-scoped human-linked API keys. When disabled, every MCP "
            "caller is denied on human_only gates. deliver_manual remains "
            "browser-only."
        ),
    ),
]


# community=Free, team=one paid tier
TIER_RANK: dict[str, int] = {"community": 0, "team": 1}


def declared_feature_tier(feature_name: str) -> str | None:
    """The tier PRESENTED for ``feature_name``, or ``None`` if unknown.

    FAR-2665: derived from the entitlement registry, never declared by the flag
    and never read from the DB. A consumer that only has a resolved plan (e.g.
    the 402 detail builder) can still tell a commercial restriction from a
    default-off behaviour flag without a session or a registry instance. An
    unknown name returns ``None`` so callers fail closed instead of inventing an
    entitlement.
    """
    for flag in _KNOWN_FLAGS:
        if flag.name == feature_name:
            return flag.tier
    return None


# Flags shipped default-OFF on every tier regardless of tier rank. Each is
# listed in the catalog for per-org toggling AND hardcoded here so the
# community-tier tier-rank fallback in ``FeatureFlagRegistry._refresh`` can
# never activate it. Orgs enable them per-org via ``feature_overrides``; a
# system-level ``set_override`` also wins.
# Retained only in persisted data for backwards compatibility; it is not a
# customer-configurable flag. Internal Lifecycle Map access is controlled by the
# route's dev-mode visibility gate instead of an org feature override.
#
# FAR-2663 retired ``pipeline_delete`` outright (it is no longer in
# ``_KNOWN_FLAGS``): deleting a pipeline was never backend-gated — ``DELETE
# /api/v1/pipelines/{id}`` is guarded by the Community RBAC permission
# ``pipeline.delete`` and soft-deletes, which is the correct control. The flag
# only hid two buttons in the UI, and migration 0360 deletes the stale catalog
# row so the admin Feature Flags surface cannot advertise a flag that gates
# nothing.
RETIRED_INTERNAL_FLAGS: frozenset[str] = frozenset({"lifecycle_map_journeys"})

# Internal-only flags that are visible/enableable ONLY in dev-mode for
# internal operators (system admin + operator role + in-dev grant). These are
# filtered from customer-facing catalogue and plan responses (see
# effective_feature_flags, get_available_features MCP tool).
#
# FAR-2595: the set is currently empty. ``system_maps`` left it (its authoring
# surface is a Beta-preview feature behind the default-OFF ``system_maps``
# flag, not a dev-mode-only internal surface), and the retained
# ``lifecycle_map_journeys`` lives in ``RETIRED_INTERNAL_FLAGS``. Keeping the
# two sets disjoint avoids every reader having to union/duplicate them; a
# future internal-only flag that is NOT retired belongs here.
INTERNAL_FLAGS: frozenset[str] = frozenset()


DEFAULT_OFF_FLAGS: frozenset[str] = frozenset(
    {
        # FAR-2839: AUTHORING-ONLY. This gates creating / editing / publishing /
        # versioning a bespoke collection. Installing and uninstalling a
        # shipped, already-published collection are deliberately UNGATED, so a
        # fresh org can install the bundled one-click collections. Do not
        # "fix" the default by removing the flag — remove it and authoring
        # loses its opt-in gate.
        "library_collection",
        "node_environment_profile_binding",
        "farna_agents",
        # ADR 066 D20: typed questions ships off per organisation.
        "typed_judge",
        "sso_unrestricted_provisioning",
        "api_key_grants",
        "autonomy_gating",
        "mcp_human_linked_hitl_authority",
        "system_maps",
        # FAR-2993: the Assistant is out of scope for Alpha and must be totally
        # disabled. It is a behaviour flag with no entitlement covering it, so
        # ``_refresh`` would otherwise resolve it ACTIVE by default (a
        # community flag with no entitlement is on unless switched off) and the
        # API would stay reachable even with the routes hidden in the UI.
        # ``HARD_DISABLED_FLAGS`` (below) is the stronger guarantee: no plan,
        # licence, system or org override can turn it back on. A stored org
        # ``feature_overrides`` entry is ignored by both the plan-only
        # ``require_feature`` gate and the ``GET /plan`` payload, so the SPA
        # never sees it active while the API answers 402. Enabling it is a
        # deliberate plan/build decision, never a per-organisation action.
        "assistant",
    }
)


# FAR-2993: flags that are disabled for ALPHA SCOPE, not for commercial
# reasons. No plan, licence feature list or org ``feature_overrides`` entry can
# enable a member of this set — the plan contexts return False, the registry
# forces it off after every override, and the plan payload reports it inactive.
# This is deliberately stronger than ``DEFAULT_OFF_FLAGS`` (which still allows a
# system/org override): the assistant must be unreachable until the feature
# returns, at which point remove the entry and the code reads it normally.
HARD_DISABLED_FLAGS: frozenset[str] = frozenset({"assistant"})


# FAR-2993: default-OFF flags that an organisation-level ``feature_overrides``
# entry must NOT be able to enable. ``DEFAULT_OFF_FLAGS`` flags otherwise stay
# org-toggleable (system_maps, library_collection, ...) and that is why
# ``effective_feature_flags`` overlays ``settings_json.feature_overrides`` on
# the plan payload. The Assistant is the exception: it has NO per-organisation
# enable path at all, so an org override must be ignored here as well as by the
# plan-only ``require_feature("assistant")`` gate — otherwise the payload the
# SPA reads would report the flag active while every API call answers 402.
#
# FAR-3443: DECOUPLED from ``HARD_DISABLED_FLAGS``. Today both sets contain
# ``assistant``, but they are different layers: ``HARD_DISABLED_FLAGS`` is the
# Alpha release gate that is lifted when the assistant returns, while this set
# is the durable "system-wide only, no organisation override" policy that MUST
# keep containing ``assistant`` after the lift. Aliasing the two would silently
# open an org-override path the moment the Alpha hard-disable is removed.
NON_ORG_OVERRIDABLE_FLAGS: frozenset[str] = frozenset({"assistant"})


# FAR-3443: system-wide assistant capability tiers.
#
# The assistant is enabled/disabled and capability-limited SYSTEM-WIDE (per-user
# enablement and per-user model backends are future work). The policy is stored
# in ``system_config`` under ``ASSISTANT_CAPABILITY_POLICY_KEY`` as
# ``{"tier": "<value>"}``. Tiers are ordered, additive capability sets:
#
#   disabled  -> no capabilities (the default switch value)
#   chat_only -> chat only; no UI reading, no edits
#   ui_read   -> chat + read the UI (page context / manifest navigation tools)
#   full      -> chat + UI reading + edits (MCP tools)
#
# ALPHA LIFT PROCEDURE - FAR-3443 - do not skip a step:
#   1. Remove ``"assistant"`` from ``HARD_DISABLED_FLAGS``.
#   2. Remove ``"assistant"`` from ``DEFAULT_OFF_FLAGS``.
#   3. KEEP ``"assistant"`` in ``NON_ORG_OVERRIDABLE_FLAGS`` — the assistant is
#      system-wide only and never organisation-overridable.
#   4. The stored policy tier (default ``disabled``) is the switch: a fresh
#      install has the assistant off until a system admin selects a tier on
#      the Features page (PUT /api/v1/admin/feature-flags/assistant-capability).
# Until step 1 happens the hard-disable wins: effective tier is always
# ``disabled`` and a non-disabled tier write is rejected (409) by the admin API.
ASSISTANT_FLAG_NAME = "assistant"
ASSISTANT_CAPABILITY_CHAT = "chat"
ASSISTANT_CAPABILITY_UI_READ = "ui_read"
ASSISTANT_CAPABILITY_EDIT = "edit"
ASSISTANT_CAPABILITIES: tuple[str, ...] = (
    ASSISTANT_CAPABILITY_CHAT,
    ASSISTANT_CAPABILITY_UI_READ,
    ASSISTANT_CAPABILITY_EDIT,
)

ASSISTANT_CAPABILITY_TIER_DISABLED = "disabled"
ASSISTANT_CAPABILITY_TIER_CHAT_ONLY = "chat_only"
ASSISTANT_CAPABILITY_TIER_UI_READ = "ui_read"
ASSISTANT_CAPABILITY_TIER_FULL = "full"
ASSISTANT_CAPABILITY_TIERS: tuple[str, ...] = (
    ASSISTANT_CAPABILITY_TIER_DISABLED,
    ASSISTANT_CAPABILITY_TIER_CHAT_ONLY,
    ASSISTANT_CAPABILITY_TIER_UI_READ,
    ASSISTANT_CAPABILITY_TIER_FULL,
)
ASSISTANT_CAPABILITY_TIER_CAPABILITIES: dict[str, frozenset[str]] = {
    ASSISTANT_CAPABILITY_TIER_DISABLED: frozenset(),
    ASSISTANT_CAPABILITY_TIER_CHAT_ONLY: frozenset({ASSISTANT_CAPABILITY_CHAT}),
    ASSISTANT_CAPABILITY_TIER_UI_READ: frozenset({ASSISTANT_CAPABILITY_CHAT, ASSISTANT_CAPABILITY_UI_READ}),
    ASSISTANT_CAPABILITY_TIER_FULL: frozenset({ASSISTANT_CAPABILITY_CHAT, ASSISTANT_CAPABILITY_UI_READ, ASSISTANT_CAPABILITY_EDIT}),
}
ASSISTANT_CAPABILITY_POLICY_KEY = "assistant_capability_policy"


def assistant_capability_tier_from_stored(value: Any) -> str:
    """Parse the stored ``assistant_capability_policy`` value into a tier.

    Accepts the durable ``{"tier": "..."}`` mapping (and, defensively, a bare
    tier string). Any missing, malformed or unknown value resolves to
    ``disabled`` so junk in ``system_config`` can never enable the assistant.
    """
    raw: Any = value.get("tier") if isinstance(value, Mapping) else value
    if isinstance(raw, str):
        candidate = raw.strip().lower()
        if candidate in ASSISTANT_CAPABILITY_TIER_CAPABILITIES:
            return candidate
    return ASSISTANT_CAPABILITY_TIER_DISABLED


def effective_assistant_capability_tier(stored_tier: str | None) -> str:
    """The effective assistant tier given the stored tier.

    Returns ``disabled`` while ``assistant`` is in ``HARD_DISABLED_FLAGS``
    (the Alpha gate wins over any stored policy), otherwise the canonical
    stored tier (unknown / ``None`` -> ``disabled``).
    """
    if ASSISTANT_FLAG_NAME in HARD_DISABLED_FLAGS:
        return ASSISTANT_CAPABILITY_TIER_DISABLED
    return assistant_capability_tier_from_stored(stored_tier)


def assistant_capabilities_for_tier(tier: str) -> frozenset[str]:
    """The capability set granted by one tier (unknown tier -> empty)."""
    return ASSISTANT_CAPABILITY_TIER_CAPABILITIES.get(tier, frozenset())


def assistant_capability_list(tier: str) -> list[str]:
    """The capabilities granted by ``tier`` in canonical order (for API payloads)."""
    capabilities = assistant_capabilities_for_tier(tier)
    return [capability for capability in ASSISTANT_CAPABILITIES if capability in capabilities]


def assistant_capability_tier_for_plan(plan_ctx: Any) -> str:
    """Resolve the assistant capability tier reported by a plan context.

    A real plan context reports a validated tier string. Fails closed:
    - a raising tier getter or an unrecognised tier string is ``disabled``;
    - a context without a usable tier getter (including a bare test double
      whose auto-created getter returns a non-string, or ``AllFeaturesPlanContext``)
      may fall back to the legacy ``feature_enabled("assistant")`` check, but
      at most ``chat_only`` — never ``ui_read`` or ``edit``;
    - a missing/false assistant feature or raising feature check is ``disabled``.
    """
    getter = getattr(plan_ctx, "assistant_capability_tier", None)
    if callable(getter):
        try:
            reported = getter()
        except Exception:
            logger.warning("feature_flags.assistant_capability_tier_read_failed", exc_info=True)
            return ASSISTANT_CAPABILITY_TIER_DISABLED
        if isinstance(reported, str):
            candidate = reported.strip().lower()
            if candidate in ASSISTANT_CAPABILITY_TIER_CAPABILITIES:
                return candidate
            return ASSISTANT_CAPABILITY_TIER_DISABLED
    feature_enabled = getattr(plan_ctx, "feature_enabled", None)
    if callable(feature_enabled):
        try:
            if bool(feature_enabled(ASSISTANT_FLAG_NAME)):
                return ASSISTANT_CAPABILITY_TIER_CHAT_ONLY
        except Exception:
            logger.warning("feature_flags.assistant_feature_read_failed", exc_info=True)
            return ASSISTANT_CAPABILITY_TIER_DISABLED
    return ASSISTANT_CAPABILITY_TIER_DISABLED


def assistant_capabilities_for_plan(plan_ctx: Any) -> frozenset[str]:
    """The assistant capabilities a plan context grants."""
    return assistant_capabilities_for_tier(assistant_capability_tier_for_plan(plan_ctx))


def assistant_capability_enabled(plan_ctx: Any, capability: str) -> bool:
    """Whether a plan context grants one assistant capability."""
    return capability in assistant_capabilities_for_plan(plan_ctx)


# FAR-2302: the curated set of flags an ORGANISATION ADMIN may set for their
# own organisation. Derived from ``_KNOWN_FLAGS`` so the classification is
# declared once, on the flag itself, and cannot drift from a second hand-
# maintained list. Every other flag — including every team-tier flag and the
# sensitive community-tier flags (SSO unrestricted provisioning, web vitals,
# observability, SCIM, error forwarders, runtime config, rate limits, assistant
# UI driving) — stays system-administrator-only. A future sensitive org-scoped
# flag (telemetry/metrics export) must be left
# ``org_admin_settable=False`` (the default) until it is deliberately opened.
ORG_ADMIN_SETTABLE_FLAGS: frozenset[str] = frozenset(flag.name for flag in _KNOWN_FLAGS if flag.org_admin_settable)


# ---------------------------------------------------------------------------
# FAR-3488: authoritative display and grouping metadata for the customer-facing
# feature catalogue (the Admin Features page). Code-owned and keyed by flag
# name, never read from the DB catalogue or inferred from the identifier by a
# client — so the display text and grouping are the same on every install and a
# DB row can neither drop nor spoof them.
# ---------------------------------------------------------------------------

#: The three Admin Features groupings. ``optional`` and ``core`` are the flags
#: an organisation administrator may configure here; every other visible flag is
#: ``not_configurable`` with an explicit reason.
FEATURE_CATEGORY_OPTIONAL = "optional"
FEATURE_CATEGORY_CORE = "core"
FEATURE_CATEGORY_NOT_CONFIGURABLE = "not_configurable"
FEATURE_CATEGORIES: tuple[str, ...] = (
    FEATURE_CATEGORY_OPTIONAL,
    FEATURE_CATEGORY_CORE,
    FEATURE_CATEGORY_NOT_CONFIGURABLE,
)

#: Why a flag is not configurable on the Admin Features page. An
#: enum key, not prose, so the UI maps each case to its own explanation.
FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT = "team_entitlement"
FEATURE_NOT_CONFIGURABLE_HARD_DISABLED = "hard_disabled"
FEATURE_NOT_CONFIGURABLE_CONTROLLED_ELSEWHERE = "controlled_elsewhere"
FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY = "system_admin_only"
FEATURE_NOT_CONFIGURABLE_NON_OVERRIDABLE = "non_overridable"
FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED = "unclassified"
FEATURE_NOT_CONFIGURABLE_REASONS: tuple[str, ...] = (
    FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT,
    FEATURE_NOT_CONFIGURABLE_HARD_DISABLED,
    FEATURE_NOT_CONFIGURABLE_CONTROLLED_ELSEWHERE,
    FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY,
    FEATURE_NOT_CONFIGURABLE_NON_OVERRIDABLE,
    FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED,
)

#: Initial grouping of the organisation-configurable flags. The two
#: sets together are exactly the ``org_admin_settable`` flags; any flag not in
#: either is ``not_configurable``, which is what makes an unclassified flag fail
#: closed rather than defaulting to safely configurable.
OPTIONAL_FEATURE_FLAGS: frozenset[str] = frozenset(
    {
        "api_key_grants",
        "autonomy_gating",
        "library_collection",
        "system_maps",
        "typed_judge",
    }
)
CORE_FEATURE_FLAGS: frozenset[str] = frozenset(
    {
        "dashboard_charts",
        "analytics_page",
        "user_scoped_mcp_keys",
        "webhook_notification_log",
        "farna_agents",
    }
)

#: Flags whose organisation control lives on a dedicated, better-labelled
#: surface rather than this page's per-feature org select.
FEATURE_CONTROLLED_ELSEWHERE_FLAGS: frozenset[str] = frozenset({"mcp_human_linked_hitl_authority"})

#: Authoritative human-facing feature names with true acronym casing. Explicit
#: for every known flag so a client never derives the label from the identifier.
FEATURE_DISPLAY_NAMES: dict[str, str] = {
    "eval_system": "Eval system",
    "webhook_trigger": "Webhook trigger",
    "mcp_server": "MCP server",
    "dashboard_charts": "Dashboard charts",
    "web_vitals_analytics": "Web Vitals analytics",
    "assistant": "Assistant",
    "model_backend_management": "Model backend management",
    "user_management": "User management",
    "observability": "Observability",
    "email_config": "Email configuration",
    "environment_profiles": "Environment profiles",
    "node_environment_profile_binding": "Node environment-profile binding",
    "schema_version_history": "Schema version history",
    "sso": "Single sign-on (SSO)",
    "team_rbac": "Team RBAC",
    "audit_viewer": "Audit viewer",
    "admin_spend_limits": "Spend limits",
    "admin_cost_controls": "Cost controls",
    "scim": "SCIM provisioning",
    "admin_cost_breakdown": "Cost breakdown",
    "admin_run_retention": "Run retention",
    "error_tracking": "Error tracking",
    "error_forwarders": "Error forwarders",
    "rate_limits": "Rate limits",
    "runtime_config": "Runtime configuration",
    "plugin_management": "Plugin management",
    "analytics_page": "Analytics page",
    "user_scoped_mcp_keys": "User-scoped MCP keys",
    "api_key_grants": "API key grants",
    "sso_unrestricted_provisioning": "SSO unrestricted provisioning",
    "lifecycle_map_journeys": "Lifecycle Map journeys",
    "system_maps": "System Maps",
    "system_maps_read": "System Maps read model",
    "webhook_notification_log": "Webhook notification log",
    "library_collection": "Library collections",
    "autonomy_gating": "Autonomy gating",
    "mcp_human_linked_hitl_authority": "MCP human-linked HITL authority",
    "farna_agents": "Farna Agents",
    "typed_judge": "Typed questions",
}


def feature_display_name(flag_name: str) -> str:
    """The authoritative display name for ``flag_name``.

    Every known flag has an explicit entry; an unknown (DB-catalogue-only)
    name falls back to the raw identifier rather than an invented title-cased
    label, so no acronym is ever mangled.
    """
    return FEATURE_DISPLAY_NAMES.get(flag_name, flag_name)


def feature_category(flag_name: str) -> str:
    """The Admin Features grouping for ``flag_name`` (fail-closed).

    Only the explicitly classified optional/core sets are configurable
    categories. Any other name — including an unknown or unclassified one —
    returns ``not_configurable`` so a missing classification is never exposed
    as safely configurable.
    """
    if flag_name in OPTIONAL_FEATURE_FLAGS:
        return FEATURE_CATEGORY_OPTIONAL
    if flag_name in CORE_FEATURE_FLAGS:
        return FEATURE_CATEGORY_CORE
    return FEATURE_CATEGORY_NOT_CONFIGURABLE


def feature_non_configurable_reason(flag_name: str) -> str | None:
    """Why ``flag_name`` is not configurable here, or ``None`` when it is.

    ``None`` for the optional/core categories. For a ``not_configurable`` flag
    the reason is derived from the established controls, in priority order:
    hard-disabled, non-overridable, a dedicated control elsewhere, a Team
    entitlement, otherwise system-administrator-only. An unknown name resolves
    to ``unclassified`` (fail closed) — never to a configurable event.
    """
    if feature_category(flag_name) != FEATURE_CATEGORY_NOT_CONFIGURABLE:
        return None
    if flag_name in HARD_DISABLED_FLAGS:
        return FEATURE_NOT_CONFIGURABLE_HARD_DISABLED
    if flag_name in NON_ORG_OVERRIDABLE_FLAGS:
        return FEATURE_NOT_CONFIGURABLE_NON_OVERRIDABLE
    if flag_name in FEATURE_CONTROLLED_ELSEWHERE_FLAGS:
        return FEATURE_NOT_CONFIGURABLE_CONTROLLED_ELSEWHERE
    if entitlement_for_flag(flag_name) is not None:
        return FEATURE_NOT_CONFIGURABLE_TEAM_ENTITLEMENT
    if any(flag.name == flag_name for flag in _KNOWN_FLAGS):
        return FEATURE_NOT_CONFIGURABLE_SYSTEM_ADMIN_ONLY
    return FEATURE_NOT_CONFIGURABLE_UNCLASSIFIED


class CommunityTier:
    """Default plan — community-tier features active without a license key.
    Backward-compatible class satisfying the PlanContext protocol.
    """

    def __init__(self) -> None:
        self._registry = FeatureFlagRegistry(current_tier="community", has_license_key=False)

    def feature_enabled(self, name: str) -> bool:
        # FAR-2993: Alpha scope, not commerce — hard-disabled before any other
        # check so no override or licence list can report it enabled.
        if name in HARD_DISABLED_FLAGS:
            return False
        flag = self._registry.get_flag(name)
        if flag is None:
            return False
        return flag.currently_active

    def instance_available(self, name: str) -> bool:
        """Whether the INSTANCE layer leaves ``name`` available on this install."""
        return self._registry.is_instance_available(name)

    def list_enabled_features(self) -> list[FeatureFlag]:
        return [f for f in self._registry.list_flags() if f.currently_active and f.name not in HARD_DISABLED_FLAGS]

    def list_all_features(self) -> list[FeatureFlag]:
        """Every known flag (active and inactive) for this context's tier state."""
        return self._registry.list_flags()

    def tier(self) -> str:
        return self._registry.current_tier

    def has_license_key(self) -> bool:
        return self._registry.has_license_key

    def entitlements(self) -> frozenset[str]:
        """The commercial capabilities this plan grants (FAR-2665)."""
        return self._registry.entitlements

    def assistant_capability_tier(self) -> str:
        """The effective system-wide assistant capability tier.

        A synchronous registry is not loaded from the DB, so it defaults to
        ``disabled`` (the stored-policy default).
        """
        return self._registry.assistant_capability_tier()


class LicenseKeyTier:
    """Licensed plan — activates features based on license tier and explicit feature list.
    Backward-compatible class satisfying the PlanContext protocol.
    """

    def __init__(self, license_data: LicenseData) -> None:
        self._tier = license_data.tier
        self._features = set(license_data.features)
        self._registry = FeatureFlagRegistry(
            current_tier=license_data.tier,
            has_license_key=True,
            entitlements=granted_entitlements(license_data.tier, license_data.features),
        )

    def _assistant_policy_grants_chat(self) -> bool:
        """Whether the system-wide assistant policy grants the chat capability.

        FAR-3443: the stored policy tier (default disabled) is the assistant's
        system-wide switch once the Alpha hard-disable is lifted. A licence
        naming ``assistant`` must not override a policy that disables it.
        """
        return self._registry.assistant_capability_enabled(ASSISTANT_CAPABILITY_CHAT)

    def feature_enabled(self, name: str) -> bool:
        # FAR-2993: a licence naming a hard-disabled flag must never enable it.
        if name in HARD_DISABLED_FLAGS:
            return False
        if name == ASSISTANT_FLAG_NAME and not self._assistant_policy_grants_chat():
            return False
        flag = self._registry.get_flag(name)
        if flag is None:
            return False
        return flag.currently_active or name in self._features

    def instance_available(self, name: str) -> bool:
        """Whether the INSTANCE layer leaves ``name`` available on this install."""
        return self._registry.is_instance_available(name)

    def list_enabled_features(self) -> list[FeatureFlag]:
        policy_blocked = not self._assistant_policy_grants_chat()
        return [f for f in self._registry.list_flags() if (f.currently_active or f.name in self._features) and f.name not in HARD_DISABLED_FLAGS and not (policy_blocked and f.name == ASSISTANT_FLAG_NAME)]

    def list_all_features(self) -> list[FeatureFlag]:
        """Every known flag; licence-named features read active regardless of tier state.

        A hard-disabled flag stays inactive even when the licence names it.
        """
        policy_blocked = not self._assistant_policy_grants_chat()
        return [replace(flag, currently_active=True) if flag.name in self._features and flag.name not in HARD_DISABLED_FLAGS and not (policy_blocked and flag.name == ASSISTANT_FLAG_NAME) else flag for flag in self._registry.list_flags()]

    def tier(self) -> str:
        return self._registry.current_tier

    def has_license_key(self) -> bool:
        return self._registry.has_license_key

    def entitlements(self) -> frozenset[str]:
        """The commercial capabilities this plan grants (FAR-2665)."""
        return self._registry.entitlements

    def assistant_capability_tier(self) -> str:
        """The effective system-wide assistant capability tier."""
        return self._registry.assistant_capability_tier()


class PlanContext(Protocol):
    """Interface for plan-based feature gating."""

    def feature_enabled(self, name: str) -> bool: ...

    def list_enabled_features(self) -> list[FeatureFlag]: ...

    def list_all_features(self) -> list[FeatureFlag]: ...

    def instance_available(self, name: str) -> bool: ...

    def tier(self) -> str: ...

    def has_license_key(self) -> bool: ...

    def entitlements(self) -> frozenset[str]: ...  # pragma: no cover - Protocol stub body, never executed

    def assistant_capability_tier(self) -> str: ...  # pragma: no cover - Protocol stub body, never executed


class DbPlanContext:
    """Plan context resolved from the DB-backed tier catalog."""

    def __init__(self, registry: FeatureFlagRegistry) -> None:
        self._registry = registry

    @classmethod
    async def from_db(
        cls,
        session: Any,
        plan_id: str,
        has_license_key: bool = False,
        license_features: set[str] | None = None,
    ) -> DbPlanContext:
        """Resolve a plan context from the DB feature catalog.

        FAR-2665: the licence's named capabilities are folded in as ENTITLEMENT
        grants (``license_features`` accepts the new group keys, the covered
        flag names and the legacy licence names), so a per-capability licence
        unlocks exactly its group rather than a tier.
        """
        registry = await FeatureFlagRegistry.from_db(
            session,
            plan_id,
            has_license_key,
            license_features=license_features,
        )
        return cls(registry)

    def tier(self) -> str:
        return self._registry.current_tier

    def has_license_key(self) -> bool:
        return self._registry.has_license_key

    def entitlements(self) -> frozenset[str]:
        """The commercial capabilities this plan grants (FAR-2665)."""
        return self._registry.entitlements

    def feature_enabled(self, name: str) -> bool:
        # FAR-2993: hard-disabled flags are Alpha scope, not commerce.
        if name in HARD_DISABLED_FLAGS:
            return False
        flag = self._registry.get_flag(name)
        if flag is None:
            return False
        return flag.currently_active

    def list_enabled_features(self) -> list[FeatureFlag]:
        return [f for f in self._registry.list_flags() if f.currently_active and f.name not in HARD_DISABLED_FLAGS]

    def list_all_features(self) -> list[FeatureFlag]:
        """Every known flag (active and inactive); licence features are folded in by ``from_db``."""
        return self._registry.list_flags()

    def instance_available(self, name: str) -> bool:
        """Whether the INSTANCE layer leaves ``name`` available on this install."""
        return self._registry.is_instance_available(name)

    def assistant_capability_tier(self) -> str:
        """The effective system-wide assistant capability tier."""
        return self._registry.assistant_capability_tier()


def _verified_license_key(raw_key: str, error_log: str) -> LicenseData | None:
    """Verify one key rung of the licence ladder; ``None`` when absent or invalid.

    Session-free. An absent key resolves to ``None`` without touching the
    verifier; an unexpected parse failure is logged under ``error_log`` and
    treated as absent — the exact fall-through behaviour (and per-rung
    observability: each rung passes its own ``error_log``) of the key rungs of
    ``resolve_effective_license``, the shared ladder helper, which resolves
    both key rungs through ``_verified_license_key`` (this per-key verifier).
    Cancellation propagates (``CancelledError`` is a ``BaseException``, never
    swallowed by the ``except Exception``).

    A key carrying a FUTURE ``starts_at`` (FAR-2146) verifies but is not yet
    active: it resolves to ``None`` here, so the rung falls through and the
    instance keeps running on whatever licence is in force today. Without this gate a
    configured env-var or org-level successor would grant Team capability the
    day it was written into configuration, before the window the customer
    bought — the free-time defect the future-only rule exists to prevent. It
    becomes effective automatically once ``starts_at`` arrives, because the
    gate is evaluated on every resolution.
    """
    from farna.core.license import parse_and_verify

    if not raw_key:
        return None
    try:
        validation = parse_and_verify(raw_key)
    except Exception:
        logger.warning(error_log, exc_info=True)
        return None
    if validation.valid and validation.license_data is not None:
        if is_parked(validation.license_data):
            logger.info(
                "license.key_parked_until_start org_id=%s starts_at=%s",
                validation.license_data.org_id,
                validation.license_data.starts_at,
            )
            return None
        return validation.license_data
    return None


def license_claims_org(data: LicenseData, org: Any) -> bool:
    """Whether an org-scoped licence may license ``org`` (FAR-2060).

    An empty ``org_id`` claim is instance-wide and applies anywhere. A non-empty
    claim names ONE organisation, and applying it to any other tenant would let
    org B's key license org A — so the claim is enforced here, at the point the
    key is APPLIED, not only at install time (a stored key can predate this
    check, and ``parse_and_verify`` never inspects the claim).
    """
    claimed = getattr(data, "org_id", "") or ""
    if not claimed:
        return True
    return claimed == str(getattr(org, "id", ""))


def has_valid_configured_license_key(settings: Any, org: Any | None) -> bool:
    """Whether any CONFIGURED licence source holds a valid, applicable, active key.

    The readout aggregate behind ``has_license_key``: it answers "is a valid
    key configured" rather than "did the effective ladder resolve a licence"
    (the ``is_valid`` field, which is ``resolve_effective_license(...) is not
    None``). Each configured source is checked with the SAME guards the ladder
    applies — a key is verified (never trusted on presence), a parked key whose
    signed ``starts_at`` is still in the future does not count, and an
    org-level key must claim this org (``license_claims_org``, FAR-2060) — so a
    foreign-org or not-yet-active key cannot appear valid in one readout while
    the plan gate rejects it.

    The in-memory licence (``get_license()``) is the active slot only: a parked
    successor is not returned by ``get_license`` until its start arrives, so it
    is never counted early.
    """
    from farna.core.license import get_license

    if get_license() is not None:
        return True
    if (
        _verified_license_key(
            getattr(settings, "license_key", "") or "",
            "Failed to parse env-var license key",
        )
        is not None
    ):
        return True
    if org is None:
        return False
    org_settings = getattr(org, "settings_json", None)
    org_key = org_settings.get("license_key") if isinstance(org_settings, dict) else None
    if not org_key:
        return False
    data = _verified_license_key(str(org_key), "Failed to parse org-level license key")
    return data is not None and license_claims_org(data, org)


def resolve_effective_license(settings: Any, org: Any | None) -> LicenseData | None:
    """The canonical licence ladder, session-free — first valid rung wins.

    Rungs (absent/invalid falls through; a key is verified via
    ``parse_and_verify``, never trusted on mere presence — FAR-1733):

    1. Org-level key (``org.settings_json["license_key"]``) — applied ONLY when
       its ``org_id`` claim is empty or names this org (FAR-2060). A mismatch is
       treated as absent at this rung: the key is real, but it licenses a
       different tenant.
    2. System-level in-memory licence (``store_license()``) — the runtime install
       persisted in ``system_config`` (FAR-2153) and restored at startup. This
       rung OVERRIDES rung 3: an explicit operator install beats the deployment
       env key, and removing it falls back to the env key.
    3. System-level env-var key (``settings.license_key``) — the
       deployment FLOOR.

    ONE walk, shared by ``_resolve_paid_plan`` (the plan context built here),
    ``admin_license._resolve_effective_license`` (the admin licence view) and
    ``viewmodel._resolve_license_expiry`` / ``_resolve_tier`` /
    ``_resolve_license_info`` (the member-facing plan bootstrap), so a future
    rung change cannot silently drift between the copies. Returns ``None`` when
    no valid licence resolves.

    Grace: capability expiry is ``expires_at + LICENCE_GRACE_DAYS`` (a fixed,
    non-configurable delivery window in ``farna.core.license``), so a key that
    expired fewer than ``LICENCE_GRACE_DAYS`` ago still resolves here and keeps
    granting its tier. Past the grace every rung falls through to the
    unlicensed (Community) default — the lapse is never a lockout, because
    authentication does not depend on this ladder.

    A key whose signed ``starts_at`` is still in the future (FAR-2146) also
    falls through: it is valid but not yet active, so it must not grant
    capability early. It starts resolving here automatically once its start
    arrives — no operator action, because the gate is evaluated per call.

    Local imports keep ``farna.core.license.{get_license,parse_and_verify}``
    patchable at call time (tests patch the source module, not this one).
    """
    from farna.core.license import get_license

    # 1. Org-level license key
    if org is not None:
        org_settings = getattr(org, "settings_json", None)
        org_key = org_settings.get("license_key") if isinstance(org_settings, dict) else None
        if org_key:
            data = _verified_license_key(str(org_key), "Failed to parse org-level license key")
            if data is not None and license_claims_org(data, org):
                return data
            if data is not None:
                logger.warning(
                    "license.org_id_mismatch",
                    extra={
                        "org_id": str(getattr(org, "id", "")),
                        "claimed_org_id": data.org_id,
                    },
                )

    # 2. System-level in-memory license (stored pre-verified; expiry re-checked by get_license)
    lic = get_license()
    if lic is not None:
        return lic

    # 3. System-level env-var license
    return _verified_license_key(
        getattr(settings, "license_key", "") or "",
        "Failed to parse env-var license key",
    )


async def _resolve_paid_plan(settings: Any, session: Any, org: Any | None) -> PlanContext | None:
    """Resolve a licensed (paid) plan context, or ``None`` when no valid license exists.

    License ladder (first valid source wins, absent/invalid falls through):
    1. Org-level license key (from ``org.settings_json["license_key"]``)
    2. System-level in-memory license (``store_license()``; the
       ``system_config`` install restored/refreshed from persistence)
    3. System-level env-var license (``settings.license_key``)

    Rung 2 OVERRIDES rung 3: the deployment's env key is the FLOOR and an
    explicit operator install is the override, so removing an install falls back
    to the env key (FAR-2153). The persisted system licence is re-read here (TTL
    throttled) before the walk, so a licence installed by another process
    becomes visible in this one without a restart.

    The rung WALK is the shared session-free ``resolve_effective_license`` —
    only the session-backed context build is local to this function — so this
    ladder cannot drift from the admin licence view or ``GET /api/v1/plan``.
    """
    if session is not None:
        # FAR-2153: cross-process visibility. TTL-throttled and fail-open, so
        # this is at most one indexed read per window and a DB blip cannot turn
        # a plan resolution into an error.
        from farna.core.license import refresh_persisted_system_license

        await refresh_persisted_system_license(session)
    data = resolve_effective_license(settings, org)
    if data is None:
        return None
    return await DbPlanContext.from_db(
        session,
        data.tier,
        has_license_key=True,
        license_features=set(data.features),
    )


async def _resolve_trial_state(session: Any, org: Any | None) -> PlanContext:
    """Resolve the unlicensed fallback state once no valid license matched.

    4. Org-level ``plan_id`` — used ONLY for the free "community" tier. Any
       higher tier (e.g. "team") requires a VALID SIGNED LICENSE; the license
       ladder in ``_resolve_paid_plan`` already returned when one exists, so
       reaching here with a paid plan_id means NO license is present. Downgrade
       to community instead of silently granting the paid tier from a bare
       plan_id.
    5. Community tier (default fallback)
    """
    if org is not None:
        org_plan_id: str | None = getattr(org, "plan_id", None)
        if org_plan_id:
            if org_plan_id == "community":
                return await DbPlanContext.from_db(session, "community")
            logger.info(
                "plan.team_without_license_falling_back_to_community",
                extra={"org_plan_id": org_plan_id},
            )

    # 5. Community fallback
    return await DbPlanContext.from_db(session, "community")


async def resolve_plan_context(settings: Any, session: Any, org: Any | None = None) -> PlanContext:
    """Resolve a PlanContext from an org-level license, system-level license, or CommunityTier.

    Resolution order:
    1. Org-level license key (from ``org.settings_json["license_key"]``)
    2. System-level in-memory license (``store_license()``)
    3. System-level env-var license (``settings.license_key``)
    4. Org-level ``plan_id`` — used ONLY for the free "community" tier. Any
       higher tier (e.g. "team") requires a VALID SIGNED LICENSE; a bare
       ``plan_id`` with no license (steps 1-3 all empty) resolves to community.
    5. Community tier (default fallback)

    Steps 1-3 delegate to ``_resolve_paid_plan`` (license ladder); steps 4-5
    delegate to ``_resolve_trial_state`` (unlicensed fallback).
    """
    licensed = await _resolve_paid_plan(settings, session, org)
    if licensed is not None:
        return licensed
    return await _resolve_trial_state(session, org)


def position_from_stored(value: Any) -> str | None:
    """The canonical position for one stored ``feature_overrides`` entry, or ``None``.

    FAR-3345: the durable shape is the three-value position enum
    (``off`` / ``available`` / ``on``). During the changeover a legacy boolean
    entry is accepted on read: ``True`` maps to ``on`` and ``False`` maps to
    ``off`` — total and lossless. Anything else (ints, arbitrary text, ``None``)
    is junk and ignored, matching the previous bool-only rule.
    """
    if isinstance(value, bool):
        return FLAG_POSITION_ON if value else FLAG_POSITION_OFF
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in FLAG_POSITIONS:
            return candidate
    return None


def stored_position_for_bool(enabled: bool) -> str:
    """The legacy boolean -> position mapping used when a caller writes by bool.

    ``True`` maps to ``on``, ``False`` maps to ``off`` — the same total mapping
    legacy stored values use on read.
    """
    return FLAG_POSITION_ON if enabled else FLAG_POSITION_OFF


def flag_value_for_position(position: str | None) -> bool | None:
    """The server flag boolean for an organisation position.

    ``Off`` is the only position that refuses the server call (``False``);
    ``Available`` and ``On`` both set the server flag true and differ only in
    the default sidebar. ``None`` (no organisation position — inherit the
    registry default) stays ``None``.
    """
    if position is None:
        return None
    return position != FLAG_POSITION_OFF


def org_flag_positions_from_settings(settings_json: Any) -> dict[str, str]:
    """The org ``feature_overrides`` map as canonical positions, one per stored key.

    Accepts BOTH shapes on read (legacy boolean and the canonical enum) via
    :func:`position_from_stored`; a missing or malformed settings /
    ``feature_overrides`` value resolves to ``{}`` and junk entries are dropped,
    so malformed settings can never flip a flag's reported state.
    """
    if not isinstance(settings_json, dict):
        return {}
    overrides = settings_json.get("feature_overrides")
    if not isinstance(overrides, dict):
        return {}
    positions: dict[str, str] = {}
    for key, value in overrides.items():
        position = position_from_stored(value)
        if position is not None:
            positions[key] = position
    return positions


def feature_overrides_from_settings(settings_json: Any) -> dict[str, bool]:
    """The org ``feature_overrides`` map as server-flag booleans.

    Shared by the admin feature-flag list (``admin_feature_flags._read_org_overrides``),
    the org gate (``dependencies._org_feature_resolution``), the MCP gate and
    the member-facing plan bootstrap (``viewmodel._org_feature_overrides``) so
    the read rule cannot drift between them. FAR-3345: reads accept both the
    legacy boolean and the canonical position enum (``position_from_stored``);
    ``Off`` maps to ``False`` and ``Available``/``On`` to ``True``. Only valid
    entries count (``1``/``0`` and other truthy junk are ignored), and a
    missing or malformed settings / ``feature_overrides`` value resolves to
    ``{}`` — junk settings can never flip a flag's reported state.
    """
    return {key: position != FLAG_POSITION_OFF for key, position in org_flag_positions_from_settings(settings_json).items()}


def coerce_org_override(org_override: bool | str | None) -> bool | None:
    """Normalise an org override (legacy bool or position string) to bool/``None``.

    The resolver helpers accept either shape so a reader may pass the stored
    position directly; an unknown string is treated as absent (``None``).
    """
    if org_override is None or isinstance(org_override, bool):
        return org_override
    position = position_from_stored(org_override)
    if position is None:
        return None
    return position != FLAG_POSITION_OFF


def resolve_flag_layers(
    *,
    instance_active: bool,
    system_override: bool | None,
    org_override: bool | str | None,
    hard_disabled: bool = False,
    org_overridable: bool = True,
    instance_killed: bool = False,
) -> FlagResolution:
    """The ONE flag resolver: compose the two layers rather than chain them.

    FAR-3312. Before this, three readers answered the same question differently:
    ``resolve_flag`` short-circuited on ANY system override (ignoring the org
    override), while the org-admin list and the plan payload let the org
    override win. With a system override and an org override both set, the
    admin page and the navigation reported the organisation's value while the
    engine enforced the system's value — a silent disagreement.

    FAR-3323: the instance layer has two durable/override forms — the
    per-install kill switch (``feature_flag_catalog.is_active = false``,
    passed as ``instance_killed``) and the test-only system override
    (``system_override``). Both are the instance GATE and report source
    ``instance``; an entitlement miss or code default-OFF (``instance_active``
    false with neither kill) stays source ``default``.

    The two layers COMPOSE:

    * The **instance** layer is a gate (``instance_killed`` / ``system_override``
      — is the flag available on this instance at all). An instance kill
      (``instance_killed`` or ``system_override is False``) turns the flag off
      for EVERYONE, whatever the organisation has chosen.
    * The **organisation** layer is a position (Off / Available / On). Within an
      available instance an explicit org override decides the outcome, so an
      org can still turn a feature off (and can still opt a default-OFF flag on).
    * With no org position (``org_override is None``, "Available") the instance
      value stands.

    ``hard_disabled`` (Alpha-scope flags such as ``assistant``) wins over every
    layer, and ``org_overridable is False`` (``NON_ORG_OVERRIDABLE_FLAGS``)
    ignores the org position so the payload keeps the flag's default state.

    One sentence: an instance kill disables the flag for everyone, otherwise an
    organisation position decides Off or On within the instance, and with no
    organisation position the instance value stands.
    """
    org_bool = coerce_org_override(org_override)
    if hard_disabled:
        return FlagResolution(active=False, source=FLAG_SOURCE_DEFAULT)
    if system_override is False:
        return FlagResolution(active=False, source=FLAG_SOURCE_INSTANCE)
    if system_override is True:
        # The test-only force-on opens the instance gate; the org position still
        # decides inside it (a force-on never erases an org OFF).
        if org_overridable and org_bool is not None:
            return FlagResolution(active=org_bool, source=FLAG_SOURCE_ORGANISATION)
        return FlagResolution(active=True, source=FLAG_SOURCE_INSTANCE)
    if instance_killed:
        # The durable per-install kill switch closes the gate for every org.
        return FlagResolution(active=False, source=FLAG_SOURCE_INSTANCE)
    if org_overridable and org_bool is not None:
        return FlagResolution(active=org_bool, source=FLAG_SOURCE_ORGANISATION)
    return FlagResolution(active=instance_active, source=FLAG_SOURCE_DEFAULT)


def system_override_for(flag_name: str) -> bool | None:
    """The current TEST-ONLY system override for a flag, or ``None``.

    FAR-3323: the production instance layer is the durable per-install kill
    switch in ``feature_flag_catalog.is_active`` (read into
    ``FeatureFlagRegistry._inactive_flags`` / ``FeatureFlag.instance_available``
    and written by ``PUT /api/v1/admin/feature-flags/{flag_name}/instance-availability``).
    This helper reads the in-memory, process-global ``_overrides`` map — a
    test-only seam with no production writer — so a context-only reader that
    holds a ``PlanContext`` can still compose the test override the same way the
    resolver does. In production it always resolves to ``None``.
    """
    return FeatureFlagRegistry._overrides.get(flag_name)


def resolve_flag_state(
    flag_name: str,
    instance_active: bool,
    org_override: bool | str | None,
    *,
    instance_killed: bool = False,
) -> FlagResolution:
    """Compose ONE named flag's instance state with an org position.

    The shared entry point for every reader that holds a flag name plus an
    already-resolved instance value — the system-admin list, the MCP gate, the
    MCP list and the plan payload — so they compose the two layers EXACTLY as
    ``resolve_flag`` does, per FAR-3312, so every reader composes the layers the
    same way. ``instance_active`` is the registry's folded value (a system
    override already applied); ``instance_killed`` is the instance layer's
    catalog kill switch (``not flag.instance_available``), which is a gate and
    therefore beats an organisation enable. Both close the gate and
    report source ``instance``; an entitlement miss stays source ``default``.

    Prefer :func:`resolve_flag_for_flag` or :func:`resolve_flag_for_plan` in
    production readers: they derive ``instance_killed`` from the flag/context
    itself so the instance layer cannot be forgotten and bypassed.
    """
    return resolve_flag_layers(
        instance_active=instance_active,
        system_override=system_override_for(flag_name),
        org_override=org_override,
        hard_disabled=flag_name in HARD_DISABLED_FLAGS,
        org_overridable=flag_name not in NON_ORG_OVERRIDABLE_FLAGS,
        instance_killed=instance_killed,
    )


def _plan_context_instance_available(plan_ctx: PlanContext, flag_name: str) -> bool:
    """The instance-layer availability for ``flag_name`` from a plan context.

    Real contexts implement :meth:`PlanContext.instance_available`; a bare
    MagicMock test double auto-answers every attribute with a Mock, so only a
    real bool is accepted as an instance-layer answer and anything else falls
    back to "available" (the pre-instance-layer behaviour for legacy doubles).
    """
    getter = getattr(plan_ctx, "instance_available", None)
    if not callable(getter):
        return True
    answer = getter(flag_name)
    if isinstance(answer, bool):
        return answer
    return True


def resolve_flag_for_flag(flag: FeatureFlag, org_override: bool | str | None = None) -> FlagResolution:
    """Compose the two flag layers for an already-resolved ``FeatureFlag``.

    Reads the instance layer from ``flag.instance_available`` (never from
    ``flag.currently_active``), so an instance kill beats an org enable. Use
    this instead of calling ``resolve_flag_state`` with a separate parameter:
    the instance layer cannot be omitted and silently bypassed.
    """
    return resolve_flag_state(
        flag.name,
        flag.currently_active,
        org_override,
        instance_killed=flag.instance_available is False,
    )


def resolve_flag_for_plan(
    plan_ctx: PlanContext,
    flag_name: str,
    org_override: bool | str | None = None,
    *,
    instance_active: bool | None = None,
) -> FlagResolution:
    """Compose the two flag layers for a plan context, ALWAYS reading the
    instance layer from the context itself.

    The shared instance-aware reader for callers that hold a ``PlanContext``
    rather than a ``FeatureFlag`` (the REST org gate, the MCP gate and the MCP
    list). The catalog kill switch is derived from
    ``plan_ctx.instance_available`` so no caller can forget it and let an
    organisation override bypass an instance kill.
    """
    active = plan_ctx.feature_enabled(flag_name) if instance_active is None else instance_active
    return resolve_flag_state(
        flag_name,
        active,
        org_override,
        instance_killed=not _plan_context_instance_available(plan_ctx, flag_name),
    )


async def _catalog_rows(session: Any) -> list[dict[str, Any]]:
    """Read the feature-flag catalog rows, honouring an active transaction.

    Callers using ``autobegin=False`` sessions (the DI default) must not issue
    a bare ``session.execute``; wrap the read in an explicit transaction unless
    the caller already opened one.
    """
    from farna.db.crud.tier_catalog import list_feature_flags

    in_transaction = session.in_transaction()
    if asyncio.iscoroutine(in_transaction):
        in_transaction = await in_transaction
    if in_transaction:
        return await list_feature_flags(session)
    async with session.begin():
        return await list_feature_flags(session)


async def catalog_instance_availability(session: Any, flag_name: str) -> bool:
    """Whether the durable catalog leaves ``flag_name`` available on this install.

    Reads ``feature_flag_catalog.is_active`` (the instance kill switch). A
    missing catalog row is treated as available, matching the hardcoded-catalog
    fallback in ``FeatureFlagRegistry.load_from_db``; only an explicit
    ``is_active=false`` row kills the flag.
    """
    for row in await _catalog_rows(session):
        if row["name"] == flag_name:
            return bool(row["is_active"])
    return True


def effective_flag_resolutions(
    plan_ctx: PlanContext,
    org_overrides: Mapping[str, bool | str] | None = None,
) -> list[tuple[FeatureFlag, FlagResolution]]:
    """The full known flag set, each with its effective state AND provenance.

    Same filtered set and org-overlay semantics as :func:`effective_feature_flags`
    (which is derived from this), but each element also carries the
    :class:`FlagResolution` so the ``GET /api/v1/plan`` payload can expose a
    per-flag ``source``. Every flag goes through the single resolver
    :func:`resolve_flag_layers`, so this payload, the org-admin list and
    ``resolve_flag`` can never disagree.
    """
    internal_and_retired = RETIRED_INTERNAL_FLAGS | INTERNAL_FLAGS
    out: list[tuple[FeatureFlag, FlagResolution]] = []
    for flag in plan_ctx.list_all_features():
        if flag.name in internal_and_retired:
            continue
        org_override = org_overrides.get(flag.name) if org_overrides and flag.name in org_overrides else None
        # FAR-3323: provenance comes from the instance layer's own availability
        # (catalog ``is_active``), never from ``currently_active``, which also
        # folds entitlement and default-OFF.
        resolution = resolve_flag_for_flag(flag, org_override)
        # FAR-3443: the system-wide assistant capability policy must agree with
        # the API gates. When the plan grants no assistant chat capability the
        # plan payload reports the assistant inactive even if some entitlement
        # or test double would otherwise resolve it on.
        if flag.name == ASSISTANT_FLAG_NAME and not assistant_capability_enabled(plan_ctx, ASSISTANT_CAPABILITY_CHAT):
            resolution = FlagResolution(active=False, source=FLAG_SOURCE_DEFAULT)
        # Keep the original flag object when the resolver leaves its state
        # unchanged (the pre-FAR-3312 no-override path did), and copy only when
        # the effective value differs so the plan context's registry state is
        # never mutated.
        resolved_flag = flag if resolution.active == flag.currently_active else replace(flag, currently_active=resolution.active)
        out.append((resolved_flag, resolution))
    return out


def effective_feature_flags(
    plan_ctx: PlanContext,
    org_overrides: Mapping[str, bool | str] | None = None,
) -> list[FeatureFlag]:
    """The full known flag set with the org ``feature_overrides`` overlay applied.

    FAR-1806: the caller-scoped effective flag payload served to any
    authenticated org member (``GET /api/v1/plan`` and, there,
    ``/viewmodel/current``'s ``feature_flags``). Two gaps make
    ``PlanContext.list_enabled_features()`` unusable as a bootstrap payload:

    1. It is active-only — inactive flags are dropped entirely, so the client
       cannot tell "off" from "unknown" and default-OFF chrome never resolves.
    2. No resolution step overlays the org's ``feature_overrides``; only the
       admin feature-flag list applied that overlay (manually), which is why
       the admin endpoint and ``viewmodel/current`` disagreed on the same org.

    This helper closes both: it starts from ``list_all_features()`` (the full
    known set with tier state computed by the plan context) and overlays
    ``org_overrides`` exactly as the admin list endpoint does, so this payload
    and the admin endpoint report the same effective state for an org.
    Overlay entries naming unknown flags are ignored (matching the admin
    list); inactive flags stay present with ``currently_active=False``.

    FAR-3312: the two layers COMPOSE via :func:`resolve_flag_layers` — the
    instance value is a gate and the org override is a position within it — so
    a system override no longer silently erases an organisation's own override,
    and every reader agrees. Derived from :func:`effective_flag_resolutions`,
    which also carries the per-flag provenance the plan payload serves.

    ``NON_ORG_OVERRIDABLE_FLAGS`` are the exception: an org override naming one
    of them is ignored, so the payload keeps the flag's default-OFF state. This
    is what makes the ``GET /plan`` payload agree with a plan-only gate for a
    flag that has no per-organisation enable path (the Assistant, FAR-2993).

    Internal-only flags (``INTERNAL_FLAGS``) are filtered from customer-facing
    catalogue and plan responses — they are visible only in dev-mode to internal
    operators via the admin feature-flag endpoints and the MCP ``get_available_features``
    tool.

    FAR-2993: a ``HARD_DISABLED_FLAGS`` member is always reported inactive. That
    guarantees no plan, licence feature list or org override can make the plan
    payload disagree with the plan-only gate (which would otherwise show the
    assistant in the UI while the API answers 402).

    Returns copies (``dataclasses.replace``) so the plan context's own registry
    state is never mutated.
    """
    return [flag for flag, _resolution in effective_flag_resolutions(plan_ctx, org_overrides)]


async def _read_entity_settings(
    session: Any,
    load_row: Callable[[Any], Awaitable[Any]],
    settings_attr: str,
) -> tuple[Any, Any]:
    """Load the entity row and its settings mapping inside one open transaction."""
    entity = await load_row(session)
    settings = getattr(entity, settings_attr, None) if entity is not None else None
    return entity, settings


def _override_value_from_settings(settings: Any, flag_name: str) -> bool | None:
    """Read one flag's stored override as a server-flag boolean, or ``None``."""
    if not settings:
        return None
    overrides = settings.get("feature_overrides", {})
    if flag_name not in overrides:
        return None
    position = position_from_stored(overrides[flag_name])
    if position is None:
        return None
    return position != FLAG_POSITION_OFF


class FeatureFlagRegistry:
    """Knows all feature flags and derives active status from granted ENTITLEMENTS.

    FAR-2665: the registry no longer ranks flags by a declared tier. A flag
    covered by an entitlement is active only when the plan grants that
    entitlement; a flag no entitlement covers is Community behaviour and is
    active unless it is default-OFF or explicitly overridden. The DB catalogue
    supplies ``is_active`` (the operator kill switch) — never a tier: tier is a
    projection of :mod:`farna.core.entitlements`, so a code tier change can no
    longer fail to reach an existing install (FAR-2604).
    """

    # TEST-ONLY instance override seam. The PRODUCTION instance layer
    # is the durable per-install kill switch in ``feature_flag_catalog.is_active``
    # (read into ``_inactive_flags`` / ``FeatureFlag.instance_available``, written
    # by ``PUT /api/v1/admin/feature-flags/{flag_name}/instance-availability``).
    # This process-global in-memory map has no production caller; it stays
    # because the test suite drives instance-layer precedence through
    # ``set_override`` / ``clear_override`` / ``get_override``.
    _overrides: ClassVar[dict[str, bool]] = {}

    def __init__(
        self,
        current_tier: str = "community",
        has_license_key: bool = False,
        entitlements: Iterable[str] | None = None,
    ) -> None:
        self._current_tier = current_tier
        self._has_license_key = has_license_key
        # ``None`` means "derive from the tier" (a paid tier grants every
        # entitlement). A caller that resolved a licence passes the explicit set
        # so a per-capability key keeps granting only what it names.
        self._entitlements = frozenset(entitlements) if entitlements is not None else granted_entitlements(current_tier)
        self._flags = [FeatureFlag(**asdict(f)) for f in _KNOWN_FLAGS]
        self._inactive_flags: set[str] = set()
        # FAR-3443: effective system-wide assistant capability tier. Synchronous
        # registries (and an unloaded registry) default to ``disabled``; only
        # ``_load_catalog`` -> ``_load_assistant_capability_tier`` reads the
        # stored policy from ``system_config``.
        self._assistant_capability_tier: str = effective_assistant_capability_tier(ASSISTANT_CAPABILITY_TIER_DISABLED)
        # The process-global registry is used by readers that hold only a flag
        # name (no request-scoped PlanContext). Those readers must still see
        # the durable catalog instance kill switch, so resolve_flag_resolution
        # refreshes the catalog availability from the DB before composing.
        self._catalog_backed = False
        self._refresh()

    def assistant_capability_tier(self) -> str:
        """The effective system-wide assistant capability tier.

        Re-applies the Alpha hard-disable rule so the effective tier is always
        ``disabled`` while ``assistant`` is in ``HARD_DISABLED_FLAGS``.
        """
        return effective_assistant_capability_tier(self._assistant_capability_tier)

    def assistant_capability_enabled(self, capability: str) -> bool:
        """Whether the effective assistant tier grants one capability."""
        return capability in assistant_capabilities_for_tier(self.assistant_capability_tier())

    async def _load_assistant_capability_tier(self, session: Any) -> None:
        """Load the stored assistant capability policy from ``system_config``.

        FAR-3443: the policy tier defaults to ``disabled`` and fails closed on
        any read/parse failure — a DB blip must never enable the assistant.
        Runs inside the caller's active transaction (``_load_catalog``).
        """
        from sqlalchemy import select

        from farna.db.models.system_config import SystemConfig

        try:
            result = await session.execute(select(SystemConfig).where(SystemConfig.key == ASSISTANT_CAPABILITY_POLICY_KEY))
            reader = getattr(result, "scalar_one_or_none", None)
            # Defensive: a test double whose result reader is async cannot be
            # awaited here; treat it as no stored policy (fail closed).
            row = reader() if callable(reader) and not asyncio.iscoroutinefunction(reader) else None
            stored = assistant_capability_tier_from_stored(getattr(row, "value", None) if row is not None else None)
        except Exception:
            logger.warning("feature_flags.assistant_capability_policy_read_failed", exc_info=True)
            stored = ASSISTANT_CAPABILITY_TIER_DISABLED
        self._assistant_capability_tier = effective_assistant_capability_tier(stored)

    @property
    def entitlements(self) -> frozenset[str]:
        """The entitlement keys this registry grants (FAR-2665)."""
        return self._entitlements

    async def _load_catalog(self, session: Any) -> None:
        """Read the tier/feature-flag catalog rows into this registry.

        Callers must guarantee an active transaction (``load_from_db`` wraps
        this in ``session.begin()`` unless one is already active).
        """
        from farna.db.crud.tier_catalog import list_feature_flags, list_tiers

        db_tiers = await list_tiers(session)
        if db_tiers:
            self._tier_rank = {t["tier_id"]: t["rank"] for t in db_tiers}

        db_flags = await list_feature_flags(session)
        self._inactive_flags = set()
        if db_flags:
            # Keep ALL catalog rows, including ``is_active=false`` ones, so the
            # admin UI can list and toggle them. Rows marked inactive in the
            # catalog (``is_active=false`` — the per-install operator kill
            # switch, written by the instance-availability route) are tracked in
            # ``_inactive_flags`` and stay ``currently_active=False`` in
            # ``_refresh`` unless a test override exists.
            self._flags = [
                FeatureFlag(
                    name=f["name"],
                    description=f["description"],
                    # FAR-2665: the catalog's ``tier_id`` is deliberately NOT
                    # read. Tier is a projection of the entitlement registry,
                    # so a stale DB row cannot hold a capability back (the
                    # FAR-2604 defect). ``is_active`` is still the catalog's
                    # job — it is the per-install kill switch.
                    depends_on=f["depends_on"],
                    # FAR-2302: settability is a CODE-level classification (it
                    # is not a DB catalog column), so carry it from
                    # ``_KNOWN_FLAGS`` when the catalog row replaces the
                    # hardcoded entry. A catalog-only flag is not in
                    # ``ORG_ADMIN_SETTABLE_FLAGS`` and therefore defaults to
                    # system-admin-only (fail closed).
                    org_admin_settable=f["name"] in ORG_ADMIN_SETTABLE_FLAGS,
                    # FAR-3323: carry the catalog kill switch so readers can
                    # derive instance provenance WITHOUT mistaking an
                    # entitlement miss for an instance kill.
                    instance_available=bool(f["is_active"]),
                )
                for f in db_flags
            ]
            self._inactive_flags = {f["name"] for f in db_flags if not f["is_active"]}
        await self._load_assistant_capability_tier(session)

    async def load_from_db(self, session: Any) -> None:
        """Replace hardcoded flag data with DB-backed data from tier_catalog / feature_flag_catalog.

        The catalog reads are wrapped in an explicit transaction so callers
        using ``autobegin=False`` sessions (the DI default) never hit
        ``InvalidRequestError`` from a bare ``session.execute``. When the
        caller already manages an active transaction the reads run inside it
        (a nested ``session.begin()`` would raise).
        """
        in_transaction = session.in_transaction()
        if asyncio.iscoroutine(in_transaction):
            # Test doubles may expose an async ``in_transaction``; await it.
            in_transaction = await in_transaction
        if in_transaction:
            await self._load_catalog(session)
        else:
            async with session.begin():
                await self._load_catalog(session)
        self._refresh()

    def _apply_catalog_availability(self, catalog_rows: list[dict[str, Any]]) -> None:
        """Apply the catalog kill switch to this registry's instance layer."""
        killed = {row["name"] for row in catalog_rows if not row["is_active"]}
        self._inactive_flags = killed
        for flag in self._flags:
            flag.instance_available = flag.name not in killed
        self._refresh()

    async def refresh_catalog_availability(self, *, raise_on_error: bool = False) -> None:
        """Re-read the catalog kill switch from the DB for a global registry.

        The global registry has no request-scoped session and must not serve a
        stale instance layer: a kill written by another worker takes effect on
        the next resolution. Returns after updating ``_inactive_flags`` and each
        flag's ``instance_available`` / ``currently_active``.

        An unreadable catalog is a best-effort fallback to the code registry
        with a warning, EXCEPT on strict enforcement paths (``raise_on_error``)
        where the error propagates so the caller can fail closed.
        """
        from sqlalchemy.ext.asyncio import AsyncSession

        from farna.api.dependencies import get_or_create_engine
        from farna.settings import get_settings

        try:
            engine = get_or_create_engine(get_settings())
            async with AsyncSession(engine, autobegin=False) as session:
                rows = await _catalog_rows(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("feature_flags.catalog_availability_refresh_failed", exc_info=True)
            if raise_on_error:
                raise
            return
        self._apply_catalog_availability(rows)

    @classmethod
    async def from_db(
        cls,
        session: Any,
        current_tier: str,
        has_license_key: bool = False,
        license_features: Iterable[str] | None = None,
    ) -> FeatureFlagRegistry:
        """Create a registry pre-loaded from the DB feature catalog.

        The DB supplies the operator kill switch (``is_active``) and row set;
        the tier/entitlement projection comes from code plus the licence's
        named capabilities (``license_features``), so no DB tier is consulted.
        """
        instance = cls(
            current_tier=current_tier,
            has_license_key=has_license_key,
            entitlements=granted_entitlements(current_tier, license_features),
        )
        await instance.load_from_db(session)
        return instance

    @property
    def current_tier(self) -> str:
        return self._current_tier

    @property
    def has_license_key(self) -> bool:
        return self._has_license_key

    def _effective_tier_ranks(self) -> dict[str, int]:
        """The tier -> rank map this registry ranks flags against.

        Prefers the DB-backed catalog ranks loaded by ``_load_catalog`` and
        falls back to the hardcoded ``TIER_RANK`` before/without a DB load, so
        every rank comparison uses the same map that produced
        ``currently_active``.
        """
        return getattr(self, "_tier_rank", TIER_RANK)

    def tier_rank(self, tier: str) -> int:
        """Rank of ``tier`` using this registry's effective rank map.

        Unknown tiers rank 0 (community-equivalent), matching ``_refresh``.
        """
        return self._effective_tier_ranks().get(tier, 0)

    def _refresh(self) -> None:
        # Flags seeded ``is_active=false`` in the DB catalog (experiments that
        # must ship default-OFF everywhere). ``__init__`` runs ``_refresh()``
        # before ``_load_catalog``, so guard with getattr. The hardcoded
        # ``DEFAULT_OFF_FLAGS`` set wins over the entitlement grant AND over a
        # DB catalog row marked active — only an explicit override (org
        # ``feature_overrides`` / system ``set_override``) can turn them on, and
        # never for a ``HARD_DISABLED_FLAGS`` member (FAR-2993).
        inactive: set[str] = getattr(self, "_inactive_flags", set()) | DEFAULT_OFF_FLAGS | HARD_DISABLED_FLAGS
        assistant_tier = effective_assistant_capability_tier(getattr(self, "_assistant_capability_tier", ASSISTANT_CAPABILITY_TIER_DISABLED))
        assistant_chat_enabled = ASSISTANT_CAPABILITY_CHAT in assistant_capabilities_for_tier(assistant_tier)

        for flag in self._flags:
            # FAR-2993: hard-disabled means no override (org OR system) can turn
            # it on — checked first and never reachable by the override below.
            if flag.name in HARD_DISABLED_FLAGS:
                flag.currently_active = False
                continue
            # FAR-3443: once the Alpha hard-disable is lifted the system-wide
            # capability tier (default disabled) is the assistant's switch. A
            # tier without chat capability keeps the flag off for every layer.
            if flag.name == ASSISTANT_FLAG_NAME and not assistant_chat_enabled:
                flag.currently_active = False
                continue
            if flag.name in inactive:
                flag.currently_active = False
            else:
                covering = entitlement_for_flag(flag.name)
                # A flag no entitlement covers is Community behaviour: available
                # unless switched off. A covered flag follows its entitlement.
                flag.currently_active = covering is None or covering.key in self._entitlements

            override = self._overrides.get(flag.name)
            if override is not None:
                flag.currently_active = override

    def refresh(
        self,
        current_tier: str,
        has_license_key: bool,
        entitlements: Iterable[str] | None = None,
    ) -> None:
        """Re-resolve the plan and recompute active state.

        ``entitlements=None`` re-derives the grant from the tier (a paid tier
        grants everything), preserving the pre-FAR-2665 ``refresh(tier, ...)``
        call shape for callers that never had a licence feature list.
        """
        self._current_tier = current_tier
        self._has_license_key = has_license_key
        self._entitlements = frozenset(entitlements) if entitlements is not None else granted_entitlements(current_tier)
        self._refresh()

    def list_flags(self) -> list[FeatureFlag]:
        return list(self._flags)

    def get_flag(self, name: str) -> FeatureFlag | None:
        for flag in self._flags:
            if flag.name == name:
                return flag
        return None

    def is_instance_available(self, name: str) -> bool:
        """Whether the INSTANCE layer leaves ``name`` available on this install.

        ``False`` only when the durable per-install kill switch
        (``feature_flag_catalog.is_active = false``, loaded into
        ``_inactive_flags``) killed the flag. An entitlement miss or a code
        default-OFF flag is not an instance kill. Provenance is derived from
        this layer, never from ``currently_active``.
        """
        return name not in self._inactive_flags

    def set_override(self, name: str, enabled: bool) -> None:
        """TEST-ONLY in-memory override; no production caller writes it.

        The production instance layer is the durable catalog kill switch
        (``feature_flag_catalog.is_active``), not this process-global map.
        """
        self._overrides[name] = enabled
        self._refresh()

    def clear_override(self, name: str) -> None:
        """TEST-ONLY: clear an in-memory override written by ``set_override``."""
        self._overrides.pop(name, None)
        self._refresh()

    def get_override(self, name: str) -> bool | None:
        """TEST-ONLY: read the in-memory override map (``None`` in production)."""
        return self._overrides.get(name)

    def tier_gap_flags(self) -> list[FeatureFlag]:
        """Entitled flags this plan does NOT grant — what a licence would unlock.

        Replaces the tier-rank gap report (FAR-2665): a flag is a gap when an
        entitlement covers it and that entitlement is not granted. Community
        behaviour flags can never be a gap (no purchase unlocks them).
        """
        return [flag for flag in self._flags if (covering := entitlement_for_flag(flag.name)) is not None and covering.key not in self._entitlements and not flag.currently_active]

    async def resolve_flag(
        self,
        flag_name: str,
        org_id: uuid.UUID | None = None,
        *,
        raise_on_error: bool = False,
    ) -> bool:
        """Resolve a flag by COMPOSING the instance layer with the org layer.

        FAR-3312: one resolver for every reader. The instance value is a gate
        (a system override or the tier/entitlement/default state) and the org
        override is a position within it (Off / Available / On), composed by
        :func:`resolve_flag_layers` — not chained as ``system > org > default``
        the old way, which silently erased an organisation's own override when a
        system override was set.

        A system kill switch (``set_override(name, False)``) still turns the flag
        off for everyone; within an available instance an explicit org override
        decides; with no org override the instance value stands.

        ``raise_on_error=True`` (strict, for enforcement callers that must not
        mistake a transient DB failure for "flag OFF") propagates the org
        override read error instead of falling through to the instance value.

        Team-level and user-level overrides were removed (FAR-927).

        FAR-2993: a ``HARD_DISABLED_FLAGS`` member resolves False before any
        override layer, so no system or org override can enable it.

        Provenance (WHY the flag is on or off) is available from
        :meth:`resolve_flag_resolution`, which this method is a thin view over.
        """
        resolution = await self.resolve_flag_resolution(flag_name, org_id=org_id, raise_on_error=raise_on_error)
        return resolution.active

    def _compose_flag_resolution(self, flag_name: str, org_override: bool | None) -> FlagResolution:
        """Compose the canonical instance/system/org layers for one flag.

        Assumes the durable catalog availability has already been refreshed so
        every caller shares one layering rule (:func:`resolve_flag_layers`).
        """
        system_override = self._overrides.get(flag_name)
        hard_disabled = flag_name in HARD_DISABLED_FLAGS
        org_overridable = flag_name not in NON_ORG_OVERRIDABLE_FLAGS
        instance_killed = not self.is_instance_available(flag_name)
        flag = next((f for f in self._flags if f.name == flag_name), None)
        instance_active = flag.currently_active if flag is not None else False
        return resolve_flag_layers(
            instance_active=instance_active,
            system_override=system_override,
            org_override=org_override,
            hard_disabled=hard_disabled,
            org_overridable=org_overridable,
            instance_killed=instance_killed,
        )

    async def resolve_flag_resolution_with_org_override(
        self,
        flag_name: str,
        org_override: bool | None,
        *,
        raise_on_error: bool = False,
    ) -> FlagResolution:
        """Resolve a flag with an ORG OVERRIDE already read by the caller.

        FAR-3512: callers that hold their own request session (and must not
        open a second DB connection for the org layer) still get the canonical
        resolver — durable catalog kill switch, system test override, hard
        disable and org-overridable gating all compose through the same
        :meth:`_compose_flag_resolution`. No layer short-circuits another.
        """
        if self._catalog_backed:
            await self.refresh_catalog_availability(raise_on_error=raise_on_error)
        return self._compose_flag_resolution(flag_name, org_override)

    async def resolve_flag_resolution(
        self,
        flag_name: str,
        org_id: uuid.UUID | None = None,
        *,
        raise_on_error: bool = False,
    ) -> FlagResolution:
        """The engine's authoritative decision for one flag, WITH provenance.

        The one composition :meth:`resolve_flag` is a view over, split out so a
        reader that must report WHY a flag is off — and a test proving every
        reader agrees on the reason as well as the state — can read ``source``
        instead of re-deriving the layers. ``source`` is one of
        ``FLAG_SOURCE_INSTANCE`` / ``FLAG_SOURCE_ORGANISATION`` /
        ``FLAG_SOURCE_DEFAULT`` (:func:`resolve_flag_layers`).

        Argument and error semantics are identical to :meth:`resolve_flag`:
        ``raise_on_error=True`` propagates a failed org-override read instead of
        falling through to the instance value, and the org layer is read only
        when it can still change the outcome (not hard-disabled, and no system
        kill switch) so the strict path never raises for a flag the instance has
        definitively resolved.
        """
        system_override = self._overrides.get(flag_name)
        hard_disabled = flag_name in HARD_DISABLED_FLAGS
        org_overridable = flag_name not in NON_ORG_OVERRIDABLE_FLAGS
        if self._catalog_backed:
            await self.refresh_catalog_availability(raise_on_error=raise_on_error)
        instance_killed = not self.is_instance_available(flag_name)

        # The org layer can only change the outcome when the instance has not
        # already decided it (hard-disabled, a system kill switch, or the
        # catalog instance kill with no test force-on). Reading it only then
        # keeps the strict ``raise_on_error`` path from raising for a flag the
        # instance has definitively resolved.
        org_override: bool | None = None
        instance_gate_closed = system_override is False or (instance_killed and system_override is not True)
        if org_id is not None and org_overridable and not hard_disabled and not instance_gate_closed:
            org_override = await self._get_org_override(flag_name, org_id, raise_on_error=raise_on_error)
        return self._compose_flag_resolution(flag_name, org_override)

    async def _override_from_entity(
        self,
        flag_name: str,
        load_row_factory: Callable[[], Callable[[Any], Awaitable[Any]]],
        settings_attr: str,
        error_log: str,
        *,
        raise_on_error: bool = False,
    ) -> bool | None:
        """Resolve a ``feature_overrides`` entry from a single org/team/account row.

        Shared session/transaction/error boilerplate for the three entity-scoped
        flag overrides. ``load_row_factory`` returns a session-bound loader for
        the entity (so its lazy crud import happens inside this method's try
        block); ``settings_attr`` names the JSON column that carries
        ``feature_overrides`` (``settings_json`` / ``settings`` / ``preferences``)
        and ``error_log`` is logged when the lookup fails. Returns the override
        value when the entity defines one, else ``None``.
        """
        try:
            from sqlalchemy.ext.asyncio import AsyncSession

            from farna.api.dependencies import get_or_create_engine
            from farna.settings import get_settings

            load_row = load_row_factory()
            engine = get_or_create_engine(get_settings())
            async with AsyncSession(engine, autobegin=False) as session:
                # When the caller already owns an active transaction (the common
                # request path where DI provides the session), run the read inside
                # it — a nested ``session.begin()`` would raise. Otherwise open an
                # explicit transaction: the settings column MUST be read inside the
                # open transaction, because after ``begin()`` commits ORM attributes
                # are expired and reading them triggers a refresh requiring a new
                # transaction, which raises ``InvalidRequestError`` on an
                # ``autobegin=False`` session (FAR-820) — silently nullifying every
                # org/team/user override.
                in_transaction = session.in_transaction()
                if asyncio.iscoroutine(in_transaction):
                    # Test doubles may expose an async ``in_transaction``; await it.
                    in_transaction = await in_transaction
                if in_transaction:
                    entity, settings = await _read_entity_settings(session, load_row, settings_attr)
                else:
                    async with session.begin():
                        entity, settings = await _read_entity_settings(session, load_row, settings_attr)
                if entity:
                    return _override_value_from_settings(settings, flag_name)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(error_log)
            if raise_on_error:
                raise
        return None

    async def _get_org_override(self, flag_name: str, org_id: uuid.UUID, *, raise_on_error: bool = False) -> bool | None:
        """Check org.settings_json.feature_overrides for this flag."""

        def _load_factory() -> Callable[[Any], Awaitable[Any]]:
            from farna.db.crud.organisation import get_organisation

            async def _load(session: Any) -> Any:
                return await get_organisation(session, org_id)

            return _load

        return await self._override_from_entity(
            flag_name,
            _load_factory,
            "settings_json",
            "Failed to check org flag override",
            raise_on_error=raise_on_error,
        )


_registry: FeatureFlagRegistry | None = None


def get_registry() -> FeatureFlagRegistry:
    """Return a process-global default FeatureFlagRegistry.

    The registry uses the hardcoded ``_KNOWN_FLAGS`` list with a ``"community"``
    tier.  Granular overrides (org) are resolved from the DB at query
    time via ``resolve_flag()``.
    """
    global _registry
    if _registry is None:
        _registry = FeatureFlagRegistry(current_tier="community")
        _registry._catalog_backed = True
    return _registry


NODE_ENVIRONMENT_PROFILE_BINDING_FLAG = "node_environment_profile_binding"


async def resolve_node_environment_profile_binding(*, org_id: uuid.UUID | None, session: Any | None = None) -> bool:
    """Resolve the per-node environment-profile binding rollout flag for an organisation.

    FAR-3512 review MAJOR 8: always go through the canonical registry resolver
    (durable catalog kill switch + system/org/hard-disable layering). When the
    caller already holds a request session, read the org override from THAT
    session and pass it to the registry's layering helper so no second DB
    connection is opened — but never short-circuit the catalog kill switch or
    the other layers on a test ``_overrides`` entry.
    """
    try:
        registry = get_registry()
        flag_name = NODE_ENVIRONMENT_PROFILE_BINDING_FLAG
        if session is not None and org_id is not None:
            from sqlalchemy import select

            from farna.db.models.organisation import Organisation

            row = await session.execute(select(Organisation.settings_json).where(Organisation.id == org_id))
            settings_json = row.scalar_one_or_none()
            org_override = feature_overrides_from_settings(settings_json).get(flag_name)
            resolution = await registry.resolve_flag_resolution_with_org_override(flag_name, org_override)
            return bool(resolution.active)
        return bool(await registry.resolve_flag(flag_name, org_id=org_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("node_environment_profile_binding flag read failed; failing closed")
        return False


FARNA_AGENTS_FLAG = "farna_agents"


async def resolve_farna_agents(*, org_id: uuid.UUID | None, session: Any | None = None) -> bool:
    """Resolve the Farna Agents versioned read/write rollout flag for an organisation."""
    try:
        registry = get_registry()
        flag_name = FARNA_AGENTS_FLAG
        if session is not None and org_id is not None:
            from sqlalchemy import select

            from farna.db.models.organisation import Organisation

            row = await session.execute(select(Organisation.settings_json).where(Organisation.id == org_id))
            settings_json = row.scalar_one_or_none()
            org_override = feature_overrides_from_settings(settings_json).get(flag_name)
            resolution = await registry.resolve_flag_resolution_with_org_override(flag_name, org_override)
            return bool(resolution.active)
        return bool(await registry.resolve_flag(flag_name, org_id=org_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("farna_agents flag read failed; failing closed")
        return False


TYPED_JUDGE_FLAG = "typed_judge"


async def resolve_typed_judge(*, org_id: uuid.UUID | None, session: Any | None = None) -> bool:
    """Resolve the typed questions rollout/hosted-egress flag for an organisation.

    ADR 066 D20: the typed-judge mechanism ships off per organisation. The
    hosted judge backing additionally requires the optional extra, a registry
    row and a passing probe; legacy definitions are unaffected by this flag.
    Fails closed to OFF on any read error.
    """
    try:
        registry = get_registry()
        flag_name = TYPED_JUDGE_FLAG
        if session is not None and org_id is not None:
            from sqlalchemy import select

            from farna.db.models.organisation import Organisation

            row = await session.execute(select(Organisation.settings_json).where(Organisation.id == org_id))
            settings_json = row.scalar_one_or_none()
            org_override = feature_overrides_from_settings(settings_json).get(flag_name)
            resolution = await registry.resolve_flag_resolution_with_org_override(flag_name, org_override)
            return bool(resolution.active)
        return bool(await registry.resolve_flag(flag_name, org_id=org_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("typed_judge flag read failed; failing closed")
        return False


SSO_UNRESTRICTED_PROVISIONING_FLAG = "sso_unrestricted_provisioning"


async def resolve_sso_unrestricted_provisioning(*, org_id: uuid.UUID | None) -> bool:
    """FAR-855: resolve the operator-level SSO unrestricted-provisioning flag.

    This flag is NOT a plan-tier feature: it is default-OFF on every tier
    (``DEFAULT_OFF_FLAGS``) and only an explicit operator-level override —
    system ``FeatureFlagRegistry.set_override`` or an org
    ``feature_overrides`` entry — can enable it. It gates the DANGEROUS
    "anyone who authenticates" SSO join mode (``auto_provision=true`` with an
    empty ``allowed_domains``).

    SECURITY: fails CLOSED. Any error resolving the flag denies the
    permissive mode, because flag resolution failing must never be the
    thing that widens an auth boundary.
    """
    try:
        registry = get_registry()
        return bool(await registry.resolve_flag(SSO_UNRESTRICTED_PROVISIONING_FLAG, org_id=org_id))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("sso_unrestricted_provisioning flag read failed; failing closed")
        return False


async def resolve_mcp_human_linked_hitl_authority(*, org_id: uuid.UUID | None, flag_name: str) -> bool:
    """Resolve the org-wide human-linked MCP authority flag (ADR 063 step 1).

    ``flag_name`` is supplied by the gate site (``api/mcp_server.py``), so the
    gate names the flag it enforces rather than the resolver hiding the name
    inside this registry module — the architecture reference-integrity guard
    treats a reference in a registry file as no reference at all (FAR-1957).

    This flag is NOT a plan-tier feature: it is **default OFF** on every tier
    (``DEFAULT_OFF_FLAGS``). An org admin may explicitly enable it through
    ``org.settings_json.feature_overrides[flag_name]``. When enabled, a verified
    human-linked credential may decide ``human_only`` HITL gates over MCP based
    on persona; possession remains out of scope.

    SECURITY: fails CLOSED to OFF (deny). The permissive state is ON, so a
    failed org-override read must NOT fall through to the permissive tier
    default — hence ``raise_on_error=True`` (which surfaces the read error
    instead of silently returning ``currently_active``) and the ``except``
    returning False. A flag-resolution failure can never widen the auth
    boundary.
    """
    try:
        registry = get_registry()
        return bool(
            await registry.resolve_flag(
                flag_name,
                org_id=org_id,
                raise_on_error=True,
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("mcp_human_linked_hitl_authority flag read failed; failing closed")
        return False
