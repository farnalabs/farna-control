"""Licence and severity policy for the dependency gate (FAR-2935).

A licence gate is only a gate if the rule it enforces is explicit, versioned and
reproducible. This module is that rule: which SPDX licences are forbidden, which
severity levels block, which findings require a waiver, and how long a captured
baseline stays valid.

Everything here is pure (stdlib only): no DB, no model call, no network. The
policy version is a SHA-256 over the canonical policy content, so the SAME
policy always produces the SAME version and a verdict can be reproduced against
the policy that was in force when it was decided.

Severity vocabulary
-------------------
``critical``
    A forbidden licence (AGPL/SSPL/BUSL/Elastic/CC-BY-NC and friends) or a
    licence the policy names critical.
``high``
    A strong/network copyleft licence the policy names high, or an unknown
    licence (the fail-closed default: an unclassified licence is not assumed
    safe).
``medium``
    A weak copyleft licence: worth surfacing, does not block on its own.
``low``
    A permissive licence: no finding.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Final

SEVERITY_CRITICAL: Final[str] = "critical"
SEVERITY_HIGH: Final[str] = "high"
SEVERITY_MEDIUM: Final[str] = "medium"
SEVERITY_LOW: Final[str] = "low"

#: Ordered from most to least severe. Used for deterministic output ordering and
#: for operator-readable policy summaries.
SEVERITY_ORDER: Final[tuple[str, ...]] = (
    SEVERITY_CRITICAL,
    SEVERITY_HIGH,
    SEVERITY_MEDIUM,
    SEVERITY_LOW,
)

#: Policy label folded into the version hash so a change to the semantics of the
#: policy object (not just its data) can never silently reuse an old version.
POLICY_LABEL: Final[str] = "farna-control-licence-policy/1"

#: Licences that may never be accepted without a waiver, whatever their mapped
#: severity. These are the network/strong copyleft and source-available family
#: that a commercial self-hosted product cannot ship.
DEFAULT_FORBIDDEN_LICENCES: Final[frozenset[str]] = frozenset(
    {
        "AGPL-3.0",
        "AGPL-3.0-ONLY",
        "AGPL-3.0-OR-LATER",
        "SSPL-1.0",
        "BUSL-1.1",
        "BSL-1.1",
        "ELASTIC-2.0",
        "CC-BY-NC-4.0",
        "CC-BY-NC-SA-4.0",
        "CC-BY-NC-ND-4.0",
    }
)

#: Licences mapped to a severity when they are not forbidden outright.
DEFAULT_LICENCE_SEVERITIES: Final[dict[str, str]] = {
    # Strong copyleft: blocks, can be waived with an owner + expiry.
    "GPL-2.0": SEVERITY_HIGH,
    "GPL-2.0-ONLY": SEVERITY_HIGH,
    "GPL-2.0-OR-LATER": SEVERITY_HIGH,
    "GPL-3.0": SEVERITY_HIGH,
    "GPL-3.0-ONLY": SEVERITY_HIGH,
    "GPL-3.0-OR-LATER": SEVERITY_HIGH,
    "CC-BY-SA-4.0": SEVERITY_HIGH,
    # Weak copyleft: surfaces, does not block by default.
    "LGPL-2.1": SEVERITY_MEDIUM,
    "LGPL-2.1-ONLY": SEVERITY_MEDIUM,
    "LGPL-2.1-OR-LATER": SEVERITY_MEDIUM,
    "LGPL-3.0": SEVERITY_MEDIUM,
    "LGPL-3.0-ONLY": SEVERITY_MEDIUM,
    "LGPL-3.0-OR-LATER": SEVERITY_MEDIUM,
    "MPL-2.0": SEVERITY_MEDIUM,
    "EPL-2.0": SEVERITY_MEDIUM,
    "CDDL-1.0": SEVERITY_MEDIUM,
    # Permissive: no finding.
    "0BSD": SEVERITY_LOW,
    "APACHE-2.0": SEVERITY_LOW,
    "BSD-2-CLAUSE": SEVERITY_LOW,
    "BSD-3-CLAUSE": SEVERITY_LOW,
    "BSD-3-CLAUSE-CLEAR": SEVERITY_LOW,
    "ISC": SEVERITY_LOW,
    "MIT": SEVERITY_LOW,
    "MIT-0": SEVERITY_LOW,
    "PSF-2.0": SEVERITY_LOW,
    "PYTHON-2.0": SEVERITY_LOW,
    "UNLICENSE": SEVERITY_LOW,
    "ZLIB": SEVERITY_LOW,
}


def normalise_licence(value: str) -> str:
    """Return a canonical, case-insensitive SPDX key.

    SPDX identifiers are conventionally upper-case; manifests and lockfiles are
    not consistent, so every comparison goes through this one function. A value
    that is an SPDX expression (``MIT OR Apache-2.0``) is reduced to its
    alternatives so each arm is judged on its own; a genuinely combined licence
    is never treated as a permissive single identifier.
    """
    return " ".join(value.replace("(", " ").replace(")", " ").strip().upper().split())


def licence_alternatives(raw: str) -> tuple[str, ...]:
    """Split an SPDX expression into its ``OR`` alternatives.

    ``MIT OR Apache-2.0`` yields two identifiers; a single identifier yields
    itself. ``AND`` expressions are kept whole (a dependency under a combined
    obligation is judged by the combined string, which is safer than picking one
    arm).
    """
    normalised = normalise_licence(raw)
    alternatives: tuple[str, ...] = ()
    if normalised:
        alternatives = tuple(part.strip() for part in normalised.split(" OR ")) if " OR " in f" {normalised} " else (normalised,)
    return alternatives


@dataclass(frozen=True)
class LicencePolicy:
    """The licence/severity policy a verdict is decided against.

    Frozen: a policy is an immutable decision input. Mutating it would make a
    verdict irreproducible, so callers build a new policy instead.
    """

    forbidden_licences: frozenset[str] = DEFAULT_FORBIDDEN_LICENCES
    licence_severities: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LICENCE_SEVERITIES))
    blocking_severities: frozenset[str] = frozenset({SEVERITY_CRITICAL, SEVERITY_HIGH})
    waiver_required_severities: frozenset[str] = frozenset({SEVERITY_CRITICAL, SEVERITY_HIGH})
    unknown_licence_severity: str = SEVERITY_HIGH
    baseline_expiry_days: int = 365

    def __post_init__(self) -> None:
        if not self.unknown_licence_severity:
            raise ValueError("unknown_licence_severity must not be empty")
        if self.unknown_licence_severity not in SEVERITY_ORDER:
            raise ValueError(f"unknown_licence_severity {self.unknown_licence_severity!r} is not a known severity")
        if self.baseline_expiry_days < 0:
            raise ValueError("baseline_expiry_days must be >= 0")

    def canonical_dict(self) -> dict[str, Any]:
        """A stable, JSON-serialisable representation of the policy."""
        return {
            "label": POLICY_LABEL,
            "forbidden_licences": sorted(self.forbidden_licences),
            "licence_severities": {key: self.licence_severities[key] for key in sorted(self.licence_severities)},
            "blocking_severities": sorted(self.blocking_severities),
            "waiver_required_severities": sorted(self.waiver_required_severities),
            "unknown_licence_severity": self.unknown_licence_severity,
            "baseline_expiry_days": self.baseline_expiry_days,
        }

    @property
    def version(self) -> str:
        """SHA-256 of the canonical policy content (the recorded policy version)."""
        payload = json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def is_forbidden(self, licence: str) -> bool:
        return any(alt in self.forbidden_licences for alt in licence_alternatives(licence))

    def severity_for(self, licence: str) -> str:
        """Severity for a licence, fail-closed to the unknown severity.

        An ``OR`` expression takes the WORST severity of its alternatives: a
        dependency offering ``MIT OR GPL-3.0`` may be used under MIT, but the
        gate is deliberately conservative and reports the restricted arm so an
        operator can confirm the choice.
        """
        alternatives = licence_alternatives(licence)
        if not alternatives:
            return self.unknown_licence_severity
        severities = [self.licence_severities.get(alt, self.unknown_licence_severity) for alt in alternatives]
        return min(severities, key=_severity_rank)

    def blocks(self, licence: str, severity: str) -> bool:
        return self.is_forbidden(licence) or severity in self.blocking_severities

    def requires_waiver(self, licence: str, severity: str) -> bool:
        return self.blocks(licence, severity) and severity in self.waiver_required_severities


def _severity_rank(severity: str) -> int:
    try:
        return SEVERITY_ORDER.index(severity)
    except ValueError as exc:  # pragma: no cover - guarded by policy validation
        raise ValueError(f"unknown severity {severity!r}") from exc


def default_policy() -> LicencePolicy:
    """The policy the gate ships with."""
    return LicencePolicy()


def policy_summary(policy: LicencePolicy | None = None) -> dict[str, Any]:
    """Operator-readable policy facts, shipped with the library entry."""
    resolved = policy or default_policy()
    return {
        "policy_version": resolved.version,
        "forbidden_licences": sorted(resolved.forbidden_licences),
        "blocking_severities": sorted(resolved.blocking_severities),
        "waiver_required_severities": sorted(resolved.waiver_required_severities),
        "unknown_licence_severity": resolved.unknown_licence_severity,
        "baseline_expiry_days": resolved.baseline_expiry_days,
        "severity_thresholds": {key: resolved.licence_severities[key] for key in sorted(resolved.licence_severities)},
    }
