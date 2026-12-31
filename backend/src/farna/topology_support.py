"""Deferred topology register and high-availability claim check (PKG-10).

Higher-availability and multi-host topologies are deferred design work in the
Beta reference stack: the Beta proven support shape is one host and one runner
(Linux amd64, Docker Engine, Compose v2, one host, one runner). A Beta or v1
surface or claim must not state high availability, and a deferred topology is
not implied by that single-host shape.

This module is the single source of truth for:

* the deferred topology register: why each topology is deferred, the named
  requirements that must be specified before support can be claimed, the
  independent observable trigger to specify it, and the support-entry and proof
  requirement a later topology ships with;
* the claim detector behind the copy and claim check, which fails a surface
  that states high availability unless the wording is explicitly a deferral or
  a negation;
* the gate over a declared packaging shape and a supported topology entry.

No topology is in :data:`SUPPORTED_TOPOLOGIES` today. Adding one is the change
that specifies the topology, and it must record its own support entry and its
own proof cell reference that resolves to a passing proof cell declared in the
version manifest.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from farna.version_manifest import ProofCell

#: The milestone every deferred topology is parked in.
DEFERRED_MILESTONE: Final[str] = "Later"


@dataclass(frozen=True, slots=True)
class TopologyRequirement:
    """One named requirement a deferred topology must specify before it ships."""

    id: str
    description: str


@dataclass(frozen=True, slots=True)
class DeferredTopologyTrigger:
    """An independent, observable trigger that reopens a deferred topology.

    The trigger must be observable from outside this module: a named customer
    or operator requirement recorded as a tracker ticket, the concrete inputs
    that requirement must record, and an assigned owner. It never depends on
    the proof it gates ("support proof exists" is circular).
    """

    observable_condition: str
    required_inputs: tuple[str, ...]
    owner_condition: str

    def render(self) -> str:
        inputs = "; ".join(self.required_inputs)
        return f"{self.observable_condition} The requirement records {inputs}; {self.owner_condition}."


@dataclass(frozen=True, slots=True)
class DeferredTopology:
    """A topology recorded as deferred design work with named requirements."""

    id: str
    name: str
    milestone: str
    why_deferred: str
    named_requirements: tuple[TopologyRequirement, ...]
    trigger_to_specify: DeferredTopologyTrigger
    support_entry_requirement: str
    proof_requirement: str


@dataclass(frozen=True, slots=True)
class ProofCellReference:
    """A typed reference to a proof cell declared in the version manifest."""

    proof_cell_id: str


@dataclass(frozen=True, slots=True)
class SupportedTopologyEntry:
    """A specified topology's own support entry and its own recorded proof."""

    topology_id: str
    support_entry: str
    proof: ProofCellReference


class DeferredTopologyError(ValueError):
    """Base error for the deferred topology register and its claim gate."""


class InvalidDeferredTopologyError(DeferredTopologyError):
    """The deferred topology register or a support entry is incomplete."""


class UnknownDeferredTopologyError(DeferredTopologyError):
    """A topology id is not recorded in the deferred topology register."""


class DeferredTopologyClaimError(DeferredTopologyError):
    """A Beta or v1 surface or claim states high availability."""

    def __init__(self, *, claims: tuple[str, ...], context: str) -> None:
        self.claims = claims
        self.context = context
        rendered = ", ".join(repr(claim) for claim in claims)
        super().__init__(f"{context}: a Beta or v1 surface or claim cannot state high availability; found {rendered}.")


#: Independent observable trigger for the higher-availability topology.
_HIGHER_AVAILABILITY_TRIGGER: Final[DeferredTopologyTrigger] = DeferredTopologyTrigger(
    observable_condition="A named customer or operator records a deferred higher-availability requirement as a tracker ticket.",
    required_inputs=(
        "the failure model naming which component and node failures the topology must cover",
        "a failover test matrix that exercises each covered failure",
        "the capacity and SLO targets the topology must meet",
    ),
    owner_condition="a named owner is assigned before the topology is specified",
)

#: Independent observable trigger for the multi-host topology.
_MULTI_HOST_TRIGGER: Final[DeferredTopologyTrigger] = DeferredTopologyTrigger(
    observable_condition="A named customer or operator records a deferred multi-host requirement as a tracker ticket.",
    required_inputs=(
        "the host and runner placement model",
        "how shared services are reached across host boundaries",
        "a host-loss test matrix that exercises each covered host failure",
        "the capacity and SLO targets the topology must meet",
    ),
    owner_condition="a named owner is assigned before the topology is specified",
)

_SUPPORT_ENTRY_REQUIREMENT: Final[str] = "When specified, the topology ships with its own support entry in the support contract and its own recorded proof; it is never implied by the single-host Beta shape."
_PROOF_REQUIREMENT: Final[str] = "A ProofCellReference naming a proof cell declared in the version manifest with status passed and recorded evidence; a failed, not_run, placeholder or undeclared proof cell is rejected."

#: The two topologies the Beta reference stack records as deferred design work.
DEFERRED_TOPOLOGIES: Final[tuple[DeferredTopology, ...]] = (
    DeferredTopology(
        id="higher_availability",
        name="Higher-availability topology",
        milestone=DEFERRED_MILESTONE,
        why_deferred=("The Beta support contract is the single-host shape: Linux amd64, Docker Engine, Compose v2, one host, one runner. This topology changes the failure model and is not implied by that shape."),
        named_requirements=(
            TopologyRequirement(
                id="ha-failure-model",
                description="A named failure model stating which component and node failures the topology covers and its recovery targets.",
            ),
            TopologyRequirement(
                id="ha-topology-shape",
                description="A named topology shape stating replica counts, node placement and which dependencies the customer operates.",
            ),
            TopologyRequirement(
                id="ha-data-store-ownership",
                description="How PostgreSQL and Redis stay durable and consistent, including standby promotion and split-brain prevention.",
            ),
            TopologyRequirement(
                id="ha-traffic-and-readiness",
                description="How traffic leaves an unhealthy node and how readiness gates a replacement node.",
            ),
            TopologyRequirement(
                id="ha-upgrade-coexistence",
                description="How an old and a new release coexist and roll back while a replacement runs.",
            ),
            TopologyRequirement(
                id="ha-support-entry-and-proof",
                description="Its own support entry and a passing proof cell for the named topology.",
            ),
        ),
        trigger_to_specify=_HIGHER_AVAILABILITY_TRIGGER,
        support_entry_requirement=_SUPPORT_ENTRY_REQUIREMENT,
        proof_requirement=_PROOF_REQUIREMENT,
    ),
    DeferredTopology(
        id="multi_host",
        name="Multi-host topology",
        milestone=DEFERRED_MILESTONE,
        why_deferred=("The Beta support contract is the single-host shape: Linux amd64, Docker Engine, Compose v2, one host, one runner. This topology adds host boundaries and is not implied by that shape."),
        named_requirements=(
            TopologyRequirement(
                id="mh-host-placement",
                description="A named host and runner placement model for where runs execute.",
            ),
            TopologyRequirement(
                id="mh-shared-services",
                description="How the database, queue and artifact services are reached and trusted across hosts.",
            ),
            TopologyRequirement(
                id="mh-identity-and-egress",
                description="Per-host runner identity, credential scoping and mediated egress.",
            ),
            TopologyRequirement(
                id="mh-workspace-ownership",
                description="Workspace ownership and orphan reclamation when a workspace lives on another host.",
            ),
            TopologyRequirement(
                id="mh-host-failure",
                description="Failure handling and recovery when a host is lost.",
            ),
            TopologyRequirement(
                id="mh-support-entry-and-proof",
                description="Its own support entry and a passing proof cell for the named topology.",
            ),
        ),
        trigger_to_specify=_MULTI_HOST_TRIGGER,
        support_entry_requirement=_SUPPORT_ENTRY_REQUIREMENT,
        proof_requirement=_PROOF_REQUIREMENT,
    ),
)

DEFERRED_TOPOLOGY_IDS: Final[frozenset[str]] = frozenset(entry.id for entry in DEFERRED_TOPOLOGIES)

#: No topology is supported today; a later specification adds an entry with its
#: own support entry and its own proof.
SUPPORTED_TOPOLOGIES: Final[tuple[SupportedTopologyEntry, ...]] = ()

#: Adverbs that can sit between the copula and a positive availability predicate.
_POSITIVE_ADVERB_PATTERN: Final[str] = r"(?:(?!\b(?:not|no|never|neither|nor|none|hardly)\b)[A-Za-z][\w-]*\s+){0,2}"

#: Phrases that state high availability. ``failover`` alone is excluded because
#: model-backend failover is an unrelated feature; only its availability forms
#: are claims.
_CLAIM_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("high availability", re.compile(r"\bhigh(?:er)?[- ]availability\b", re.IGNORECASE)),
    ("highly available", re.compile(r"\bhighly[- ]available\b", re.IGNORECASE)),
    ("HA", re.compile(r"\bHA\b")),
    ("multi-host", re.compile(r"\bmulti[- ]host(?:s|ed)?\b", re.IGNORECASE)),
    ("multi-node", re.compile(r"\bmulti[- ]node(?:s)?\b", re.IGNORECASE)),
    ("multi-replica", re.compile(r"\bmulti[- ]replicas?\b", re.IGNORECASE)),
    ("multi-availability-zone", re.compile(r"\bmulti[- ]az\b", re.IGNORECASE)),
    (
        "across hosts",
        re.compile(
            r"\b(?:across|between|to)\s+(?:multiple|several|separate|two\s+or\s+more)\s+(?:hosts?|nodes?|machines?)\b"
            r"|\bon\s+(?:multiple|several|two\s+or\s+more)\s+(?:hosts?|nodes?|machines?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "deploy across hosts",
        re.compile(
            r"\b(?:supports?|runs?|deploys?|deploy|installs?|scales?)\b[^.;:\n]{0,40}\b(?:multiple|several|two|three)\s+(?:hosts?|nodes?|machines?)\b"
            r"|\b(?:supports?|deploys?|deploy|installs?|scales?)\b[^.;:\n]{0,40}\bseparate\s+(?:hosts?|nodes?|machines?)\b",
            re.IGNORECASE,
        ),
    ),
    ("scale to replicas", re.compile(r"\b(?:scale|scales|scaling)\b[^.;:\n]{0,50}\bto\s+(?:two|three|four|multiple|several|\d+)[- ]replicas?\b", re.IGNORECASE)),
    (
        "horizontal scaling",
        re.compile(
            r"\bhorizontal(?:ly)?\s+scal(?:e|es|ing|ed)\b[^.;:\n]{0,60}\b(?:is|are|was|were|remains?|stays?)\s+" + _POSITIVE_ADVERB_PATTERN + r"(?:supported|available|offered|provided|recommended|included|guaranteed)\b",
            re.IGNORECASE,
        ),
    ),
    ("multiple hosts supported", re.compile(r"\b(?:multiple|several|two|three|separate)\s+(?:host|node|machine)s?\b[^.;:\n]{0,30}\b(?:(?:are|is)\s+)?(?:supported|available|recommended)\b", re.IGNORECASE)),
    ("load balancer", re.compile(r"\b(?:behind|with)\s+(?:a\s+|an\s+)?(?:reverse\s+proxy\s*/\s*)?load\s+balancer\b", re.IGNORECASE)),
    ("replica loss", re.compile(r"\bsurviv(?:e|es|ing)\b[^.;:\n]{0,40}\b(?:replica|node|host|machine)\s+(?:loss|failure)\b", re.IGNORECASE)),
    ("zero-downtime", re.compile(r"\bzero[- ]downtime\b", re.IGNORECASE)),
    ("active-active", re.compile(r"\bactive[- ](?:active|passive)\b", re.IGNORECASE)),
    ("hot standby", re.compile(r"\bhot[- ]standby\b", re.IGNORECASE)),
    (
        "availability failover",
        re.compile(
            r"\b(?:automatic|automated|database|node|cluster|replica|server|host|postgres(?:ql)?|redis|service)\s+failover\b"
            r"|\bfailover\s+(?:is|are)\s+(?:automatic(?:ally)?|supported|available|configured|enabled|instant|seamless|transparent|built[- ]in|handled)\b"
            r"|\bfailover\s+(?:takes|happens|occurs|readiness|deployment|topology|targets?|RTO|RPO)\b"
            r"|\bfailover\s+(?:to|between)\s+(?:(?:a|an|the)\s+)?(?:standby|nodes?|hosts?|replicas?|secondary)\b",
            re.IGNORECASE,
        ),
    ),
    ("uptime SLA", re.compile(r"\b(?:uptime|availability)\s+SLA\b|\bfive\s+nines\b", re.IGNORECASE)),
    (
        "replica topology",
        re.compile(
            r"\b(?:two|three|multiple|several)[- ]replicas?\b[^.;:\n]{0,80}\b(?:shape|topology|proof|proven|proved|safe|serving|survives?|rollout|crash|available|supported|defaults?|redundan\w*|capacity)\b"
            r"|\b(?:shape|topology|proof|proven|proved|safe|serving|survives?|rollout|crash|supported|defaults?)\b[^.;:\n]{0,80}\b(?:two|three|multiple|several)[- ]replicas?\b"
            r"|\b(?:two|three|multiple|several)\b(?:\s+[A-Za-z][\w-]*){0,3}\s+replicas?\b[^.;:|\n]{0,60}\b(?:nodes?|hosts?|machines?|across|against|distinct|docker|engine|tls|kind|safe|serving|survive|rollout|crash|defaults?|proven|proved|proof)\b"
            r"|\b(?:two|three|multiple|several)[- ]replicas?\s+(?:shape|topology|proof|default|deployment|configuration)\b"
            r"|\bconcurrent\s+replicas\b"
            r"|\b(?:proof|proves?|proved|proven|proving)\b[^.;\n]{0,60}\b(?:two|three|multiple|several)\b(?:\s+[A-Za-z][\w-]*){0,3}\s+replicas?\b"
            r"|\b(?:proven|proved|proves?|proving)\b[^.;:|\n]{0,60}\b(?:topology|replicas?|multi[- ]node|kind|two releases|queues?)\b"
            r"|\b(?:topology|replicas?|multi[- ]node|two releases)\b[^.;:|\n]{0,60}\b(?:proved|proven|proves?)\b"
            r"|\breplica\s+proof\b"
            r"|\bproof\s*(?:\(\s*kind\s*\)|in\s+kind)\b"
            r"|\blive\s+(?:kind\s+)?proofs?\b"
            r"|\bobserved\s+live\s+proofs?\b"
            r"|\bproof's\b"
            r"|\bproof\s+asserts\b"
            r"|\b(?:proven|proved)\s+(?:end[- ]to[- ]end\s+)?in\s+kind\b"
            r"|\blive[- ]proven\b"
            r"|\blive\s+multi[- ]node\b"
            r"|\b(?:two|three|multiple|several)\s+(?:is|are)\s+(?:now\s+|mechanically\s+)?safe\b"
            r"|\b(?:rollout|rolling update|crash|replica loss|node drain)\b[^.;:\n]{0,80}\b(?:leaves?|keeps?|keep|still)\b[^.;:\n]{0,50}\b(?:serving|running|available)\b"
            r"|\b(?:leaves?|keeps?|keep|keeping)\b(?:(?!\b(?:nothing|none|no)\b)[^.;:|\n]){0,40}\b(?:replicas?|pods?|workers?|backends?|frontends?|service|services|nodes?|machines?|releases?|charts?)\b[^.;:|\n]{0,30}\b(?:serving|available|up)\b"
            r"|\b(?:replicas?|pods?|workers?|backends?|frontends?|services?|nodes?|machines?|releases?|charts?)\b\s+(?:(?:normally|still|always|now|may|can)\s+){0,2}(?:leaves?|keeps?|keep)\b[^.;:|\n]{0,20}\b(?:serving|available|up)\b"
            r"|\b(?:leaves?|keeps?|keep)\s+(?:a|an|the)?\s*(?:system worker|worker|backend|replica)\s+(?:serving|running|available)\b",
            re.IGNORECASE,
        ),
    ),
)

#: A negation governing the claim phrase from directly before it makes it a
#: disclaimer; the window cannot cross a conjunction, comma or sentence edge.
_PREFIX_NEGATION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"\b(?:no|not|never|without|neither|nor|none|cannot)\b(?:(?!\b(?:and|but)\b)[^.;:,\n]){0,80}$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:doesn|don|isn|aren|won|can)'t\b(?:(?!\b(?:and|but)\b)[^.;:,\n]){0,80}$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reject|refuse|forbid|prohibit)s?\b(?:(?!\b(?:and|but)\b)[^.;:,\n]){0,80}$",
        re.IGNORECASE,
    ),
)

#: A deferral label immediately before the claim phrase (a heading or label).
_PREFIX_DEFERRAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:deferred(?:\s+design\s+work)?|parked|deferral(?:\s+of)?)\s*(?:[:(]\s*)?$",
    re.IGNORECASE,
)

#: A disclaimer attached to the claim phrase's own predicate; a trailing
#: unrelated clause ("..., and the upgrade is deferred") does not qualify.
_TOPOLOGY_ADJECTIVE = r"(?:multi[- ]?host|high(?:er)?[- ]availability|multi[- ]node|multi[- ]replica|zero[- ]downtime)"
_SUFFIX_DISCLAIMER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"\s*(?:"
    r"(?:(?!\b(?:and|but|or)\b)[A-Za-z][\w-]*)(?:,\s*which\s+(?:is|are|was|were|remains?)\s+(?:deferred|parked|not\s+yet\s+supported|not\s+supported|unsupported)[^,]*,\s*|\s+)"
    r"|\([^)]*\)\s*"
    r"|\b(?:and|or)\s+" + _TOPOLOGY_ADJECTIVE + r"[\w-]*\s+[A-Za-z][\w-]*\s+"
    r"){0,4}"
    r"(?:"
    r"\(\s*(?:deferred|parked|out\s+of\s+scope|excluded|unsupported|not\s+(?:yet\s+|currently\s+)?supported)(?:\s+[^)]*)?\)"
    r"|(?:and\s+)?(?:is|are|was|were|remains?|stays?|stay)\s+"
    r"(?:(?:explicitly|currently|still|formally|deliberately)\s+)?"
    r"(?:(?:recorded|tracked|listed|kept|classed|categorised|treated)\s+as\s+)?"
    r"(?:not\s+(?:yet\s+|currently\s+|now\s+)?(?:supported|claimed|available|implied|offered|provided|in\s+scope|part\s+of|a\s+(?:supported|claim|feature|topology|shape|requirement|surface|recommendation|option))"
    r"|deferred|parked|out\s+of\s+scope|excluded|unsupported)"
    r")"
    r"|\s*(?:cannot|can't)\s+be\s+(?:supported|claimed|assumed|guaranteed)\b"
    r")",
    re.IGNORECASE,
)

#: A positive availability predicate is a claim even if a deferral marker follows.
_POSITIVE_AVAILABILITY_PREDICATE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:is|are|was|were|remains?|stays?)\s+" + _POSITIVE_ADVERB_PATTERN + r"(?:supported|available|offered|provided|recommended|included|guaranteed)\b",
    re.IGNORECASE,
)

#: A coordinator that starts an unrelated predicate in the same clause.
_PREDICATE_COORDINATOR_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+(?:and|but|while|whereas|though|although|yet)\s+", re.IGNORECASE)

#: A nearby "not proven" label disclaims a claim in a limits table or note.
_SUFFIX_NOT_PROVEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(?:(?!\band\b)[^.;:,()\n]){0,40}\bnot\s+proven\b", re.IGNORECASE)

#: An explicit deferral marker later in the same clause disclaims the phrase
#: (for example "— deferred design work (PKG-10), not a Beta or v1 supported
#: topology"). It never crosses a sentence edge.
_SUFFIX_EXPLICIT_DEFERRAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?!\b(?:but|however|whereas)\b)[^.;\n]){0,160}"
    r"\b(?:not\s+a\s+Beta\s+or\s+v1\s+(?:supported\s+)?(?:topology|shape|claim|surface)|not\s+a\s+support\s+claim)\b",
    re.IGNORECASE,
)

#: A failover owned by the model-routing feature is unrelated to topology availability.
_MODEL_FAILOVER_PREFIX: Final[re.Pattern[str]] = re.compile(r"(?:model(?:[- ]backends?)?|llm(?:[- ]backends?)?|providers?|hub)\s+$", re.IGNORECASE)
_MODEL_BACKEND_CONTEXT_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:model|llm|provider)s?\b|\bmodel[- ]backends?\b", re.IGNORECASE)
_TOPOLOGY_NOUN_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:(?:node|host|machine|replica|database|cluster)s?|postgres(?:ql)?|redis)\b", re.IGNORECASE)

#: The Beta proven packaging shape is one host and one runner.
BETA_PACKAGING_SHAPE: Final[str] = "Linux amd64, Docker Engine, Compose v2, one host, one runner"

#: A line beginning one of these starts a new text block; continuation lines join it.
_BLOCK_START_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(?:#|\||[-*]\s|\d+\.\s)")
_CLAUSE_BREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"[.!?;]+\s*|\s+(?:but|however|whereas)\s+", re.IGNORECASE)
_CLAUSE_SPLIT_WITH_SEPARATORS: Final[re.Pattern[str]] = re.compile(r"([.!?;]+\s*|\s+(?:but|however|whereas)\s+)", re.IGNORECASE)

#: A support-contract entry id for a specified topology.
_SUPPORT_ENTRY_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^support-entry:[a-z0-9]+(?:-[a-z0-9]+)*$")
_PROOF_CELL_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PLACEHOLDER_VALUES: Final[frozenset[str]] = frozenset({"", "tbd", "todo", "failed", "pending", "none", "n/a", "na", "proof", "pass", "passed", "placeholder"})
_CIRCULAR_TRIGGER_PHRASES: Final[tuple[str, ...]] = ("support proof", "requirements exist", "proof exist")
_CIRCULAR_TRIGGER_PATTERN: Final[re.Pattern[str]] = re.compile(r"\b(?:support|supports|supported|supporting|proof|proofs|proved|proven|passing|passed|passes|evidence)\b", re.IGNORECASE)


def _require_text(value: str, message: str) -> None:
    if not value.strip():
        raise InvalidDeferredTopologyError(message)


def _validate_trigger(entry: DeferredTopology) -> None:
    trigger = entry.trigger_to_specify
    prefix = f"deferred topology {entry.id!r} trigger"
    _require_text(trigger.observable_condition, f"{prefix} must record an observable condition")
    lowered_condition = trigger.observable_condition.lower()
    if "named" not in lowered_condition or not any(actor in lowered_condition for actor in ("customer", "operator", "prospect")):
        raise InvalidDeferredTopologyError(f"{prefix} must name a customer or operator requirement")
    if "tracker" not in lowered_condition and "ticket" not in lowered_condition:
        raise InvalidDeferredTopologyError(f"{prefix} must name a tracker ticket")
    if not trigger.required_inputs:
        raise InvalidDeferredTopologyError(f"{prefix} must record the inputs that requirement must contain")
    for required_input in trigger.required_inputs:
        _require_text(required_input, f"{prefix} input must not be blank")
    joined_inputs = " ".join(trigger.required_inputs).lower()
    if "failover test matrix" not in joined_inputs and "host-loss test matrix" not in joined_inputs:
        raise InvalidDeferredTopologyError(f"{prefix} must require a failover or host-loss test matrix")
    if "capacity" not in joined_inputs or "slo" not in joined_inputs:
        raise InvalidDeferredTopologyError(f"{prefix} must require capacity and SLO targets")
    _require_text(trigger.owner_condition, f"{prefix} must record who assigns the trigger")
    if "owner" not in trigger.owner_condition.lower():
        raise InvalidDeferredTopologyError(f"{prefix} must name an assigned owner")
    rendered = trigger.render().lower()
    for circular in _CIRCULAR_TRIGGER_PHRASES:
        if circular in rendered:
            raise InvalidDeferredTopologyError(f"{prefix} is circular: it cannot depend on {circular!r}")
    circular_match = _CIRCULAR_TRIGGER_PATTERN.search(rendered)
    if circular_match is not None:
        raise InvalidDeferredTopologyError(f"{prefix} is circular: it cannot depend on {circular_match.group(0)!r}")


def validate_deferred_topology(entry: DeferredTopology) -> DeferredTopology:
    """Validate one deferred topology entry; return it unchanged."""
    _require_text(entry.id, "deferred topology must record an id")
    _require_text(entry.name, f"deferred topology {entry.id!r} must record a name")
    if entry.milestone != DEFERRED_MILESTONE:
        raise InvalidDeferredTopologyError(f"deferred topology {entry.id!r} must be parked at milestone {DEFERRED_MILESTONE!r}")
    _require_text(entry.why_deferred, f"deferred topology {entry.id!r} must state why it is deferred")
    if not entry.named_requirements:
        raise InvalidDeferredTopologyError(f"deferred topology {entry.id!r} must name the requirements to specify it")
    requirement_ids: set[str] = set()
    for requirement in entry.named_requirements:
        _require_text(requirement.id, f"deferred topology {entry.id!r} requirement must record an id")
        _require_text(requirement.description, f"deferred topology {entry.id!r} requirement {requirement.id!r} must describe the requirement")
        if requirement.id in requirement_ids:
            raise InvalidDeferredTopologyError(f"deferred topology {entry.id!r} repeats requirement id {requirement.id!r}")
        requirement_ids.add(requirement.id)
    _validate_trigger(entry)
    _require_text(entry.support_entry_requirement, f"deferred topology {entry.id!r} must record its support-entry requirement")
    _require_text(entry.proof_requirement, f"deferred topology {entry.id!r} must record its proof requirement")
    return entry


def validate_deferred_topology_register(entries: tuple[DeferredTopology, ...] = DEFERRED_TOPOLOGIES) -> tuple[DeferredTopology, ...]:
    """Validate the whole deferred register; return it unchanged."""
    if not entries:
        raise InvalidDeferredTopologyError("the deferred topology register must not be empty")
    seen_ids: set[str] = set()
    for entry in entries:
        validate_deferred_topology(entry)
        if entry.id in seen_ids:
            raise InvalidDeferredTopologyError(f"deferred topology id {entry.id!r} is repeated")
        seen_ids.add(entry.id)
    return entries


def deferred_topology(topology_id: str) -> DeferredTopology:
    """Return the deferred topology recorded for *topology_id*."""
    for entry in DEFERRED_TOPOLOGIES:
        if entry.id == topology_id:
            return entry
    raise UnknownDeferredTopologyError(f"unknown deferred topology {topology_id!r}")


def _declared_proof_cells() -> Mapping[str, ProofCell]:
    """Load the proof cells declared in the packaged version manifest."""
    from farna.version_manifest import load_manifest

    return {cell.id: cell for cell in load_manifest().proof_cells}


def validate_supported_topology_entry(
    entry: SupportedTopologyEntry,
    proof_cells: Mapping[str, ProofCell] | None = None,
) -> SupportedTopologyEntry:
    """A specified topology must carry its own support entry and a passing declared proof cell."""
    _require_text(entry.topology_id, "supported topology entry must record a topology id")
    _require_text(entry.support_entry, f"supported topology {entry.topology_id!r} must record its own support entry")
    if not _SUPPORT_ENTRY_ID_PATTERN.fullmatch(entry.support_entry):
        raise InvalidDeferredTopologyError(f"supported topology {entry.topology_id!r} support entry must be a support-contract entry id (support-entry:<slug>); got {entry.support_entry!r}")
    support_slug = entry.support_entry.split(":", 1)[1]
    if support_slug.lower() in _PLACEHOLDER_VALUES:
        raise InvalidDeferredTopologyError(f"supported topology {entry.topology_id!r} support entry must be a non-placeholder support-contract entry id (support-entry:<slug>); got {entry.support_entry!r}")
    proof_cell_id = entry.proof.proof_cell_id.strip()
    if not proof_cell_id or proof_cell_id.lower() in _PLACEHOLDER_VALUES or not _PROOF_CELL_ID_PATTERN.fullmatch(proof_cell_id):
        raise InvalidDeferredTopologyError(f"supported topology {entry.topology_id!r} must record its own proof as a declared proof cell id; got {proof_cell_id!r}")
    from farna.version_manifest import VersionManifestError, validate_passing_proof_cell

    declared = proof_cells if proof_cells is not None else _declared_proof_cells()
    try:
        validate_passing_proof_cell(declared, proof_cell_id, label=f"supported topology {entry.topology_id!r}")
    except VersionManifestError as exc:
        raise InvalidDeferredTopologyError(str(exc)) from exc
    return entry


def validate_supported_topologies(
    entries: tuple[SupportedTopologyEntry, ...] | None = None,
    proof_cells: Mapping[str, ProofCell] | None = None,
) -> tuple[SupportedTopologyEntry, ...]:
    """Validate every supported topology entry and reject duplicate topology ids.

    ``entries`` defaults to the current module-level ``SUPPORTED_TOPOLOGIES`` so an
    entry added later is validated when the manifest loads.
    """
    resolved = SUPPORTED_TOPOLOGIES if entries is None else entries
    seen_ids: set[str] = set()
    for entry in resolved:
        validate_supported_topology_entry(entry, proof_cells)
        if entry.topology_id in seen_ids:
            raise InvalidDeferredTopologyError(f"supported topology id {entry.topology_id!r} is repeated")
        seen_ids.add(entry.topology_id)
    return resolved


_MARKUP_NOISE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[*`]")
_SPACE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+")


def _plain_part(text: str) -> str:
    """Strip markdown emphasis and backticks for disclaimer matching."""
    return _SPACE_PATTERN.sub(" ", _MARKUP_NOISE_PATTERN.sub(" ", text)).strip()


def _unquote_line(raw_line: str) -> tuple[str, bool]:
    """Return the stripped line content and whether it was a blockquote line."""
    stripped = raw_line.lstrip()
    is_quote = stripped.startswith(">")
    while stripped.startswith(">"):
        stripped = stripped[1:].lstrip()
    return stripped.strip(), is_quote


def _block_start_kind(line: str, is_quote: bool) -> str | None:
    """Return the block kind a line starts, or None when it continues the current block."""
    if is_quote:
        return "quote"
    if _BLOCK_START_PATTERN.match(line):
        return "hard" if line.startswith(("#", "|")) else "soft"
    return None


class _BlockAccumulator:
    """Accumulate lines into logical blocks, flushing at block boundaries."""

    def __init__(self) -> None:
        self.blocks: list[str] = []
        self._current: list[str] = []
        self._kind = ""

    def flush(self) -> None:
        if self._current:
            self.blocks.append(" ".join(self._current))
        self._current = []
        self._kind = ""

    def add_block(self, line: str, kind: str) -> None:
        self.flush()
        self._current = [line]
        self._kind = kind

    def append(self, line: str) -> None:
        self._current.append(line)

    def continue_line(self, line: str) -> None:
        if self._kind in ("hard", "quote"):
            self.flush()
        self._current.append(line)
        if not self._kind:
            self._kind = "soft"

    def consume(self, raw_line: str) -> None:
        line, is_quote = _unquote_line(raw_line)
        if not line:
            self.flush()
            return
        kind = _block_start_kind(line, is_quote)
        if kind is None:
            self.continue_line(line)
            return
        if kind == "quote" and self._kind == "quote":
            self.append(line)
            return
        self.add_block(line, kind)


def _logical_blocks(text: str) -> list[str]:
    """Join continuation lines into logical blocks.

    List items and plain lines join their continuation lines; heading and table
    lines are hard blocks that never absorb a following plain line; consecutive
    blockquote lines join, and a plain line after a blockquote starts a new block.
    """
    accumulator = _BlockAccumulator()
    for raw_line in text.splitlines():
        accumulator.consume(raw_line)
    accumulator.flush()
    return accumulator.blocks


def _clause_entries(text: str) -> list[tuple[str, str]]:
    """Return each clause with the same-sentence context that precedes it.

    The context is reset at a sentence terminator and never crosses a block
    boundary (blank line, heading, list item or table row).
    """
    entries: list[tuple[str, str]] = []
    for block in _logical_blocks(text):
        entries.extend(_block_clause_entries(block))
    return entries


def _block_clause_entries(block: str) -> list[tuple[str, str]]:
    """Split one logical block into clause entries with their running context."""
    parts = _CLAUSE_SPLIT_WITH_SEPARATORS.split(block)
    entries: list[tuple[str, str]] = []
    prefix = ""
    for index in range(0, len(parts), 2):
        prefix = _reset_prefix_at_sentence(parts, index, prefix)
        clause = parts[index].strip()
        if not clause:
            continue
        entries.append((clause, prefix))
        prefix = _prepend_clause(prefix, clause)
    return entries


def _reset_prefix_at_sentence(parts: list[str], index: int, prefix: str) -> str:
    """Drop the running context when the previous separator ends a sentence."""
    before = parts[index - 1] if index else ""
    if index and before[:1] in {".", "!", "?"}:
        return ""
    return prefix


def _prepend_clause(prefix: str, clause: str) -> str:
    """Append the current clause to the same-sentence context."""
    return f"{prefix} {clause}" if prefix else clause


def _is_model_backend_failover(clause: str, match: re.Match[str], context: str, context_offset: int) -> bool:
    """True when the failover phrase is the unrelated model-backend failover."""
    phrase = match.group(0).lower()
    if "failover" not in phrase and "failover" not in clause[match.start() : match.end()].lower():
        return False
    if _MODEL_FAILOVER_PREFIX.search(clause[: match.start()]):
        return True
    position = context_offset + match.start()
    window = context[max(0, position - 100) : position + len(match.group(0)) + 100]
    return bool(_MODEL_BACKEND_CONTEXT_PATTERN.search(window)) and not _TOPOLOGY_NOUN_PATTERN.search(window)


def _positive_availability_predicate_governs(clause: str, match: re.Match[str]) -> bool:
    """True when the matched claim's own predicate states availability positively.

    A positive predicate attached to the claim phrase is a claim even when a
    deferral marker follows it. The search is bounded to the matched phrase and
    its immediately following predicate, stopping at a coordinator that starts
    an unrelated clause, so a later positive predicate in the same clause does
    not override a negation or deferral on this phrase.
    """
    tail = _plain_part(clause[match.start() :])
    predicate_region = _PREDICATE_COORDINATOR_PATTERN.split(tail, maxsplit=1)[0]
    return _POSITIVE_AVAILABILITY_PREDICATE.search(predicate_region) is not None


def _claim_is_disclaimed(clause: str, match: re.Match[str]) -> bool:
    before = _plain_part(clause[: match.start()])
    after = _plain_part(clause[match.end() :])
    tail = _plain_part(clause[match.start() :])
    if any(pattern.search(before) for pattern in _PREFIX_NEGATION_PATTERNS) or _PREFIX_DEFERRAL_PATTERN.search(before):
        return True
    if _positive_availability_predicate_governs(clause, match):
        return False
    if _SUFFIX_EXPLICIT_DEFERRAL_PATTERN.search(tail) is not None:
        return True
    return _SUFFIX_DISCLAIMER_PATTERN.search(after) is not None or _SUFFIX_NOT_PROVEN_PATTERN.search(after) is not None


def _clause_context(prefix: str, clause: str) -> tuple[str, int]:
    """Return the same-sentence context and the clause's offset within it."""
    context = f"{prefix} {clause}" if prefix else clause
    context_offset = len(prefix) + 1 if prefix else 0
    return context, context_offset


def _claim_phrase(
    clause: str,
    match: re.Match[str],
    context: str,
    context_offset: int,
) -> str | None:
    """Return the matched claim phrase, or None when the match is disclaimed or unrelated."""
    if _claim_is_disclaimed(clause, match):
        return None
    if _is_model_backend_failover(clause, match, context, context_offset):
        return None
    return match.group(0).strip()


def find_high_availability_claims(text: str) -> tuple[str, ...]:
    """Return every high-availability claim phrase in *text*.

    A phrase disclaimed by a negation governing it, a deferral label, or a
    deferral/negation on its own predicate is not a claim.
    """
    claims: list[str] = []
    for clause, prefix in _clause_entries(text):
        context, context_offset = _clause_context(prefix, clause)
        for _name, pattern in _CLAIM_PATTERNS:
            for match in pattern.finditer(clause):
                phrase = _claim_phrase(clause, match, context, context_offset)
                if phrase is not None and phrase not in claims:
                    claims.append(phrase)
    return tuple(claims)


def validate_declared_packaging_shape(packaging_shape: str) -> str:
    """Reject a declared packaging shape that states a deferred topology."""
    _require_text(packaging_shape, "a declared packaging shape must not be blank")
    claims = find_high_availability_claims(packaging_shape)
    if claims:
        raise DeferredTopologyClaimError(claims=claims, context="declared packaging shape")
    if _SPACE_PATTERN.sub(" ", packaging_shape).strip() != BETA_PACKAGING_SHAPE:
        raise InvalidDeferredTopologyError(f"a declared packaging shape must be the single-host Beta shape: one host and one runner; got {packaging_shape!r}")
    return packaging_shape


def _validate_deferred_topology_register_at_import() -> None:
    """Validate the packaged register at import so an incomplete entry fails closed."""
    validate_deferred_topology_register()


# Validate the packaged register at import so an incomplete entry fails closed.
# SUPPORTED_TOPOLOGIES is validated once the version manifest module loads (it
# owns the ProofCell passing-status contract and calls validate_supported_topologies).
_validate_deferred_topology_register_at_import()

__all__ = [
    "DEFERRED_MILESTONE",
    "DEFERRED_TOPOLOGIES",
    "DEFERRED_TOPOLOGY_IDS",
    "SUPPORTED_TOPOLOGIES",
    "DeferredTopology",
    "DeferredTopologyClaimError",
    "DeferredTopologyError",
    "DeferredTopologyTrigger",
    "InvalidDeferredTopologyError",
    "ProofCellReference",
    "SupportedTopologyEntry",
    "TopologyRequirement",
    "UnknownDeferredTopologyError",
    "deferred_topology",
    "find_high_availability_claims",
    "validate_declared_packaging_shape",
    "validate_deferred_topology",
    "validate_deferred_topology_register",
    "validate_supported_topologies",
    "validate_supported_topology_entry",
]
