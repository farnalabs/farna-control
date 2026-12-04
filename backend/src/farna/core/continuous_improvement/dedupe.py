"""Finding fingerprints and the dedupe rule for the continuous-improvement entries.

A continuous-improvement run must not re-open a finding it (or another recent
run) already produced. Two things make that true without depending on a model's
goodwill:

* every finding is reduced to a **stable fingerprint** over its normalised path,
  title and signature, so the same logical finding fingerprints identically
  across runs and models; and
* :func:`evaluate_dedupe` decides, against the recorded store, whether a
  candidate is already covered by an open artefact (a pull request or issue) or
  by a recent run.

The module is pure: no DB, no clock reads. The caller supplies ``now`` and the
recorded rows, which keeps the rule reproducible and unit-testable.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

#: Machine-stable dedupe reasons (consumed by the runtime and surfaced in the
#: coverage record).
DEDUPE_REASON_OPEN_ARTEFACT = "open_artefact"
DEDUPE_REASON_RECENT_FINDING = "recent_finding"
DEDUPE_REASON_UNIQUE = "unique"

#: Artefact kinds a finding can be attached to.
ARTEFACT_KIND_PULL_REQUEST = "pull_request"
ARTEFACT_KIND_ISSUE = "issue"
ARTEFACT_KINDS: frozenset[str] = frozenset({ARTEFACT_KIND_PULL_REQUEST, ARTEFACT_KIND_ISSUE})

_WHITESPACE = re.compile(r"\s+")
_NON_ALPHANUMERIC = re.compile(r"[^a-z0-9]+")


def _normalise(value: str) -> str:
    """Lower-case, trim, collapse whitespace and strip leading ``./``."""
    text = _WHITESPACE.sub(" ", (value or "").strip()).lower()
    while text.startswith("./"):
        text = text[2:]
    return text


def _normalise_signature(value: str) -> str:
    """Normalise a free-text signature to alphanumeric words.

    Punctuation is dropped so a wording change that does not change the meaning
    (``A && B`` vs ``A and B``) still fingerprints the same way; the raw title
    and path remain part of the fingerprint, so distinct findings stay
    distinct.
    """
    return _NON_ALPHANUMERIC.sub(" ", _normalise(value)).strip()


@dataclass(frozen=True)
class CandidateFinding:
    """A finding a run wants to produce.

    ``path`` and ``title`` are the stable identity. ``signature`` is an optional
    extra discriminator (a rule id, a symbol, a reproduction key) the run can
    supply when two findings share a path and title.
    """

    path: str
    title: str
    signature: str = ""

    def fingerprint(self) -> str:
        """Return the stable SHA-256 fingerprint of this finding."""
        return finding_fingerprint(self.path, self.title, self.signature)


def finding_fingerprint(path: str, title: str, signature: str = "") -> str:
    """Return a stable SHA-256 fingerprint over the normalised finding identity."""
    parts = (_normalise(path), _normalise(title), _normalise_signature(signature))
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class RecordedFinding:
    """A previously recorded finding, as read from the dedupe store."""

    fingerprint: str
    created_at: datetime
    artefact_kind: str | None = None
    artefact_ref: str | None = None
    is_open: bool = False


@dataclass(frozen=True)
class DedupePolicy:
    """How long a recorded finding keeps a new one out.

    ``recent_finding_days`` is the window in which any recorded finding blocks a
    repeat. ``open_artefact_days`` is the (longer) window an OPEN pull request
    or issue blocks a repeat; an artefact attached to a finding older than the
    window no longer blocks, so a stale "open" row cannot suppress work forever.
    """

    recent_finding_days: int = 14
    open_artefact_days: int = 30


DEFAULT_DEDUPE_POLICY = DedupePolicy()


@dataclass(frozen=True)
class DedupeDecision:
    """The outcome of a dedupe check for one candidate."""

    duplicate: bool
    reason: str
    matched_ref: str | None = None


def evaluate_dedupe(
    candidate: CandidateFinding,
    recorded: list[RecordedFinding],
    *,
    now: datetime,
    policy: DedupePolicy = DEFAULT_DEDUPE_POLICY,
) -> DedupeDecision:
    """Decide whether *candidate* is already covered by *recorded*.

    An open artefact wins over a plain recent finding (it is the stronger
    reason and names the artefact the run must not duplicate). The first
    matching open artefact in document order is reported so the decision is
    deterministic.
    """
    fingerprint = candidate.fingerprint()
    recent_cutoff = now - timedelta(days=max(policy.recent_finding_days, 0))
    artefact_cutoff = now - timedelta(days=max(policy.open_artefact_days, 0))

    matches = [row for row in recorded if row.fingerprint == fingerprint]
    for row in matches:
        if row.is_open and row.artefact_kind in ARTEFACT_KINDS and row.created_at >= artefact_cutoff:
            return DedupeDecision(duplicate=True, reason=DEDUPE_REASON_OPEN_ARTEFACT, matched_ref=row.artefact_ref)
    for row in matches:
        if row.created_at >= recent_cutoff:
            return DedupeDecision(duplicate=True, reason=DEDUPE_REASON_RECENT_FINDING, matched_ref=row.artefact_ref)
    return DedupeDecision(duplicate=False, reason=DEDUPE_REASON_UNIQUE)
