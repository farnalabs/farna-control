"""The output contract for the continuous-improvement entries.

The two entries deliver different artefacts on purpose:

* **improve codebase** opens at most one small pull request per run; and
* **bug hunter** opens at most one issue per run, carrying a reproduction and a
  candidate fix on a branch. A bug needs triage before it needs code, so the bug
  hunter must never open a pull request.

This module makes that difference structural rather than a prompt instruction:
:func:`build_entry_output` chooses the artefact kind from the entry, refuses a
caller that asks the bug hunter for a pull request, and requires the evidence a
bug issue must carry. The result has no pull-request field at all for the bug
hunter, so a downstream consumer cannot accidentally publish one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from farna.core.continuous_improvement.dedupe import (
    ARTEFACT_KIND_ISSUE,
    ARTEFACT_KIND_PULL_REQUEST,
    CandidateFinding,
)

#: Entry slugs. Shared with the seeded content and the runtime.
ENTRY_IMPROVE_CODEBASE = "improve-codebase"
ENTRY_BUG_HUNTER = "bug-hunter"

#: Short aliases used by the engine roles and tests.
ARTEFACT_ISSUE = ARTEFACT_KIND_ISSUE
ARTEFACT_PULL_REQUEST = ARTEFACT_KIND_PULL_REQUEST


def entry_artefact_kind(entry: str) -> str:
    """Return the artefact an entry is allowed to produce."""
    if entry == ENTRY_BUG_HUNTER:
        return ARTEFACT_ISSUE
    if entry == ENTRY_IMPROVE_CODEBASE:
        return ARTEFACT_PULL_REQUEST
    raise ValueError(f"unknown continuous-improvement entry {entry!r}")


@dataclass(frozen=True)
class EntryOutput:
    """One artefact descriptor a continuous-improvement run produces."""

    entry: str
    artefact_kind: str
    finding: CandidateFinding
    title: str
    body: str
    artefact_ref: str | None = None
    candidate_branch: str | None = None
    reproduction: str | None = None
    failing_test: str | None = None
    candidate_fix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable descriptor.

        Deliberately has no ``pull_request`` key: an issue descriptor is shaped
        the same way as a pull-request descriptor except for ``artefact_kind``,
        so a consumer branches on the field the builder controls, never on a
        field the model could invent.
        """
        return {
            "output_kind": self.artefact_kind,
            "artefact_kind": self.artefact_kind,
            "title": self.title,
            "body": self.body,
            "artefact_ref": self.artefact_ref,
            "candidate_branch": self.candidate_branch,
            "reproduction": self.reproduction,
            "failing_test": self.failing_test,
            "candidate_fix": self.candidate_fix,
            "finding": {
                "path": self.finding.path,
                "title": self.finding.title,
                "signature": self.finding.signature,
                "fingerprint": self.finding.fingerprint(),
            },
        }


#: Backwards-friendly name for the bug-hunter output specifically.
BugHunterOutput = EntryOutput


def _require(value: str | None, *, name: str, entry: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{entry} output requires a non-empty {name}")
    return text


def build_entry_output(
    entry: str,
    *,
    finding: CandidateFinding,
    title: str,
    body: str,
    artefact_ref: str | None = None,
    candidate_branch: str | None = None,
    reproduction: str | None = None,
    failing_test: str | None = None,
    candidate_fix: str | None = None,
    requested_kind: str | None = None,
) -> EntryOutput:
    """Build the entry's artefact descriptor.

    *refuses* a requested kind that disagrees with the entry. The bug hunter
    therefore cannot be asked for a pull request, and the improve entry cannot
    silently produce an issue instead of the pull request it promises.
    """
    allowed = entry_artefact_kind(entry)
    if requested_kind is not None and requested_kind != allowed:
        raise ValueError(f"{entry} may only produce '{allowed}', not '{requested_kind}'")
    if not (title or "").strip():
        raise ValueError(f"{entry} output requires a non-empty title")
    if not (body or "").strip():
        raise ValueError(f"{entry} output requires a non-empty body")
    if entry == ENTRY_BUG_HUNTER:
        _require(reproduction, name="reproduction", entry=entry)
        _require(failing_test, name="failing_test", entry=entry)
        _require(candidate_branch, name="candidate_branch", entry=entry)
        _require(candidate_fix, name="candidate_fix", entry=entry)
    return EntryOutput(
        entry=entry,
        artefact_kind=allowed,
        finding=finding,
        title=title.strip(),
        body=body.strip(),
        artefact_ref=artefact_ref,
        candidate_branch=candidate_branch,
        reproduction=reproduction,
        failing_test=failing_test,
        candidate_fix=candidate_fix,
    )
