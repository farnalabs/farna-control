"""Deferred topology register and high-availability claim check (PKG-10).

Higher-availability and multi-host topologies are deferred design work in the
Beta reference stack: the Beta proven support shape is one host and one runner
(Linux amd64, Docker Engine, Compose v2, one host, one runner). A Beta or v1
surface or claim must not state high availability, and a deferred topology is
not implied by that single-host shape.

This module is the single source of truth for:

* the deferred topology register: why each topology is deferred, the named
  requirements that must be specified before support can be claimed, the
  trigger to specify it, and the support-entry and proof requirement a later
  topology ships with;
* the claim detector behind the copy and claim check, which fails a surface
  that states high availability unless the wording is explicitly a deferral or
  a negation;
* the gate over a declared packaging shape and a supported topology entry.

No topology is in :data:`SUPPORTED_TOPOLOGIES` today. Adding one is the change
that specifies the topology, and it must record its own support entry and its
own proof.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

#: The milestone every deferred topology is parked in.
DEFERRED_MILESTONE: Final[str] = "Later"


@dataclass(frozen=True, slots=True)
class TopologyRequirement:
    """One named requirement a deferred topology must specify before it ships."""

    id: str
    description: str


@dataclass(frozen=True, slots=True)
class DeferredTopology:
    """A topology recorded as deferred design work with named requirements."""

    id: str
    name: str
    milestone: str
    why_deferred: str
    named_requirements: tuple[TopologyRequirement, ...]
    trigger_to_specify: str
    support_entry_requirement: str
    proof_requirement: str


@dataclass(frozen=True, slots=True)
class SupportedTopologyEntry:
    """A specified topology's own support entry and its own recorded proof."""

    topology_id: str
    support_entry: str
    proof: str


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


#: The trigger to revisit both deferred topologies (PRD section 11).
_TRIGGER_TO_SPECIFY: Final[str] = "Named topology requirements, failure model and support proof exist."

_SUPPORT_ENTRY_REQUIREMENT: Final[str] = "When specified, the topology ships with its own support entry in the support contract and its own recorded proof; it is never implied by the single-host Beta shape."
_PROOF_REQUIREMENT: Final[str] = "A passing proof cell recorded for the named topology."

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
        trigger_to_specify=_TRIGGER_TO_SPECIFY,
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
        trigger_to_specify=_TRIGGER_TO_SPECIFY,
        support_entry_requirement=_SUPPORT_ENTRY_REQUIREMENT,
        proof_requirement=_PROOF_REQUIREMENT,
    ),
)

DEFERRED_TOPOLOGY_IDS: Final[frozenset[str]] = frozenset(entry.id for entry in DEFERRED_TOPOLOGIES)

#: No topology is supported today; a later specification adds an entry with its
#: own support entry and its own proof.
SUPPORTED_TOPOLOGIES: Final[tuple[SupportedTopologyEntry, ...]] = ()

#: Phrases that state high availability. ``failover`` alone is excluded because
#: model-backend failover is an unrelated feature; only its availability forms
#: are claims.
_CLAIM_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("high availability", re.compile(r"\bhigh(?:er)?[- ]availability\b", re.IGNORECASE)),
    ("highly available", re.compile(r"\bhighly[- ]available\b", re.IGNORECASE)),
    ("HA", re.compile(r"\bHA\b")),
    ("multi-host", re.compile(r"\bmulti[- ]host(?:s|ed)?\b", re.IGNORECASE)),
    ("multi-node", re.compile(r"\bmulti[- ]node(?:s)?\b", re.IGNORECASE)),
    ("multi-availability-zone", re.compile(r"\bmulti[- ]az\b", re.IGNORECASE)),
    ("across hosts", re.compile(r"\b(?:across|on|between|to)\s+(?:multiple|several|separate|two\s+or\s+more)\s+(?:hosts?|nodes?|machines?)\b", re.IGNORECASE)),
    ("deploy across hosts", re.compile(r"\b(?:supports?|runs?|deploys?|deploy|installs?|scales?)\b[^.;:\n]{0,40}\b(?:multiple|several|two|three|separate)\s+(?:hosts?|nodes?|machines?)\b", re.IGNORECASE)),
    ("multiple hosts supported", re.compile(r"\b(?:multiple|several|two|three|separate)\s+(?:hosts?|nodes?|machines?)\b[^.;:\n]{0,30}\b(?:(?:are|is)\s+)?(?:supported|available|recommended)\b", re.IGNORECASE)),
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
)

#: A negation governing the claim phrase from directly before it makes it a
#: disclaimer; the window cannot cross a conjunction, comma or sentence edge.
_PREFIX_NEGATION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:no|not|never|without|neither|nor|none|cannot|can't|doesn't|don't|isn't|aren't|won't|rejects?|refuses?|forbids?|prohibits?)\b(?:(?!\b(?:and|but)\b)[^.;:,\n]){0,80}$",
    re.IGNORECASE,
)

#: A deferral label immediately before the claim phrase (a heading or label).
_PREFIX_DEFERRAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:deferred(?:\s+design\s+work)?|parked|deferral(?:\s+of)?)\s*[:(]?\s*$",
    re.IGNORECASE,
)

#: A disclaimer attached to the claim phrase's own predicate; a trailing
#: unrelated clause ("..., and the upgrade is deferred") does not qualify.
_TOPOLOGY_ADJECTIVE = r"(?:multi[- ]?host|high(?:er)?[- ]availability|multi[- ]node|zero[- ]downtime)"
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

#: A nearby "not proven" label disclaims a claim in a limits table or note.
_SUFFIX_NOT_PROVEN_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(?:(?!\band\b)[^.;:,()\n]){0,40}\bnot\s+proven\b", re.IGNORECASE)

#: A failover owned by the model-routing feature is unrelated to topology availability.
_MODEL_FAILOVER_PREFIX: Final[re.Pattern[str]] = re.compile(r"(?:model(?:[- ]backend)?|hub)\s+$", re.IGNORECASE)

#: The Beta proven packaging shape is one host and one runner.
BETA_PACKAGING_SHAPE: Final[str] = "Linux amd64, Docker Engine, Compose v2, one host, one runner"

#: A line beginning one of these starts a new text block; continuation lines join it.
_BLOCK_START_PATTERN: Final[re.Pattern[str]] = re.compile(r"^(?:#|\||[-*]\s|\d+\.\s)")
_CLAUSE_BREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"[.!?;]+\s*|\s+(?:but|however|whereas)\s+", re.IGNORECASE)


def _require_text(value: str, message: str) -> None:
    if not value.strip():
        raise InvalidDeferredTopologyError(message)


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
    _require_text(entry.trigger_to_specify, f"deferred topology {entry.id!r} must record a trigger to specify it")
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


def validate_supported_topology_entry(entry: SupportedTopologyEntry) -> SupportedTopologyEntry:
    """A specified topology must carry its own support entry and its own proof."""
    _require_text(entry.topology_id, "supported topology entry must record a topology id")
    _require_text(entry.support_entry, f"supported topology {entry.topology_id!r} must record its own support entry")
    _require_text(entry.proof, f"supported topology {entry.topology_id!r} must record its own proof")
    return entry


def validate_supported_topologies(entries: tuple[SupportedTopologyEntry, ...] = SUPPORTED_TOPOLOGIES) -> tuple[SupportedTopologyEntry, ...]:
    """Validate every supported topology entry and reject duplicate topology ids."""
    seen_ids: set[str] = set()
    for entry in entries:
        validate_supported_topology_entry(entry)
        if entry.topology_id in seen_ids:
            raise InvalidDeferredTopologyError(f"supported topology id {entry.topology_id!r} is repeated")
        seen_ids.add(entry.topology_id)
    return entries


_MARKUP_NOISE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[*`]")
_SPACE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+")


def _plain_part(text: str) -> str:
    """Strip markdown emphasis and backticks for disclaimer matching."""
    return _SPACE_PATTERN.sub(" ", _MARKUP_NOISE_PATTERN.sub(" ", text)).strip()


def _logical_blocks(text: str) -> list[str]:
    """Join continuation lines into logical blocks; list, table and heading lines start new blocks."""
    blocks: list[str] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.lstrip()
        while stripped.startswith(">"):
            stripped = stripped[1:].lstrip()
        line = stripped.strip()
        if not line:
            if current:
                blocks.append(" ".join(current))
                current = []
            continue
        if _BLOCK_START_PATTERN.match(line):
            if current:
                blocks.append(" ".join(current))
            current = [line]
            continue
        current.append(line)
    if current:
        blocks.append(" ".join(current))
    return blocks


def _clauses(text: str) -> list[str]:
    clauses: list[str] = []
    for block in _logical_blocks(text):
        clauses.extend(part.strip() for part in _CLAUSE_BREAK_PATTERN.split(block) if part.strip())
    return clauses


def _claim_is_disclaimed(clause: str, match: re.Match[str]) -> bool:
    before = _plain_part(clause[: match.start()])
    after = _plain_part(clause[match.end() :])
    if _PREFIX_NEGATION_PATTERN.search(before) or _PREFIX_DEFERRAL_PATTERN.search(before):
        return True
    return _SUFFIX_DISCLAIMER_PATTERN.search(after) is not None or _SUFFIX_NOT_PROVEN_PATTERN.search(after) is not None


def find_high_availability_claims(text: str) -> tuple[str, ...]:
    """Return every high-availability claim phrase in *text*.

    A phrase disclaimed by a negation governing it, a deferral label, or a
    deferral/negation on its own predicate is not a claim.
    """
    claims: list[str] = []
    for clause in _clauses(text):
        for _name, pattern in _CLAIM_PATTERNS:
            for match in pattern.finditer(clause):
                if _claim_is_disclaimed(clause, match):
                    continue
                phrase = match.group(0).strip()
                if phrase.lower().startswith("failover") and _MODEL_FAILOVER_PREFIX.search(clause[: match.start()]):
                    continue
                if phrase not in claims:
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


# Validate the packaged register at import so an incomplete entry fails closed.
validate_deferred_topology_register()
validate_supported_topologies()

__all__ = [
    "DEFERRED_MILESTONE",
    "DEFERRED_TOPOLOGIES",
    "DEFERRED_TOPOLOGY_IDS",
    "SUPPORTED_TOPOLOGIES",
    "DeferredTopology",
    "DeferredTopologyClaimError",
    "DeferredTopologyError",
    "InvalidDeferredTopologyError",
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
