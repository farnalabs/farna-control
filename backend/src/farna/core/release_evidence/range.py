"""The release range a release-evidence manifest covers (FAR-2936).

A release manifest is scoped to an explicit git range (a tag pair, or any two
commits). This module turns that range into the facts the manifest records:
every commit, its author, and the Linear ticket ids named in its subject/body.

Selection is deterministic and auditable: the manifest names the exact commit
ids it covers, so the same range always yields the same ticket set. It does not
infer which tickets "belong" to the release beyond what the commits state.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ReleaseCommit",
    "ReleaseRange",
    "ReleaseRangeError",
    "build_release_range",
    "collect_git_range",
    "parse_co_author_emails",
    "parse_far_ids",
]

#: Linear ticket ids as they appear in commit subjects/bodies (``FAR-123``).
_FAR_ID_RE = re.compile(r"\bFAR-(\d+)\b", re.IGNORECASE)

#: A ``Co-authored-by:`` commit trailer line, and the addresses inside it.
_CO_AUTHOR_LINE_RE = re.compile(r"^[ \t]*co-authored-by:(.*)$", re.IGNORECASE | re.MULTILINE)
_BRACKETED_EMAIL_RE = re.compile(r"<([^<>\s@]+@[^<>\s@]+)>")
_EMAIL_EDGE_PUNCTUATION = ".,;:!?()[]{}'\""

#: Field/record separators for ``git log``. Chosen so a commit subject or body
#: cannot collide with the framing.
_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"


class ReleaseRangeError(ValueError):
    """The git range could not be read or contained no usable commits."""


@dataclass(frozen=True)
class ReleaseCommit:
    """One commit inside the release range."""

    sha: str
    subject: str
    author_email: str
    far_ids: tuple[str, ...]
    committer_email: str = ""
    co_author_emails: tuple[str, ...] = ()

    def contributor_emails(self) -> frozenset[str]:
        """Every lower-cased address that counts as authorship of this commit."""
        addresses = (self.author_email, self.committer_email, *self.co_author_emails)
        return frozenset(address.strip().lower() for address in addresses if address.strip())

    def to_json(self) -> dict[str, Any]:
        return {
            "sha": self.sha,
            "subject": self.subject,
            "author_email": self.author_email,
            "committer_email": self.committer_email,
            "co_author_emails": list(self.co_author_emails),
            "far_ids": list(self.far_ids),
        }


@dataclass(frozen=True)
class ReleaseRange:
    """The explicit git range a release manifest covers."""

    from_ref: str
    to_ref: str
    commits: tuple[ReleaseCommit, ...]

    def tickets(self) -> tuple[str, ...]:
        """Every ticket id named anywhere in the range, de-duplicated and sorted."""
        seen: dict[int, str] = {}
        for commit in self.commits:
            for ticket in commit.far_ids:
                seen.setdefault(int(ticket.split("-")[1]), ticket)
        return tuple(seen[number] for number in sorted(seen))

    def to_json(self) -> dict[str, Any]:
        return {
            "from_ref": self.from_ref,
            "to_ref": self.to_ref,
            "commit_count": len(self.commits),
            "commits": [commit.to_json() for commit in self.commits],
            "tickets": list(self.tickets()),
        }


def parse_far_ids(text: str) -> tuple[str, ...]:
    """Extract canonical ``FAR-<n>`` ids from *text*, de-duplicated and sorted.

    Matching is case-insensitive (a commit may say ``far-123``), but the returned
    spelling is canonical and its order is numeric so the manifest is stable.
    """
    seen: dict[int, str] = {}
    for match in _FAR_ID_RE.finditer(text):
        number = int(match.group(1))
        seen.setdefault(number, f"FAR-{number}")
    return tuple(seen[number] for number in sorted(seen))


def _bare_email_addresses(text: str) -> tuple[str, ...]:
    """Lower-cased ``local@domain`` tokens not wrapped in angle brackets.

    Delimiters are angle brackets, commas, semicolons and whitespace; the first
    ``@`` splits local from domain, matching the old unanchored scan without a
    regex that can backtrack super-linearly on hostile commit messages.
    """
    addresses: list[str] = []
    delimited = text.replace("<", " ").replace(">", " ").replace(",", " ").replace(";", " ")
    for token in delimited.split():
        local, _, rest = token.partition("@")
        domain = rest.split("@", 1)[0]
        if not local or not domain:
            continue
        addresses.append(f"{local}@{domain}".strip(_EMAIL_EDGE_PUNCTUATION).lower())
    return tuple(addresses)


def parse_co_author_emails(message: str) -> tuple[str, ...]:
    """The addresses named by ``Co-authored-by`` trailers, lower-cased and sorted."""
    found: set[str] = set()
    for line in _CO_AUTHOR_LINE_RE.findall(message):
        found.update(address.lower() for address in _BRACKETED_EMAIL_RE.findall(line))
        without_bracketed = _BRACKETED_EMAIL_RE.sub(" ", line)
        found.update(_bare_email_addresses(without_bracketed))
    return tuple(sorted(found))


def _commit_sha(raw: Mapping[str, Any]) -> str:
    sha = raw.get("sha")
    if not isinstance(sha, str) or not sha.strip():
        raise ReleaseRangeError("a commit record is missing its sha")
    return sha.strip()


def build_release_range(from_ref: str, to_ref: str, raw_commits: Sequence[Mapping[str, Any]]) -> ReleaseRange:
    """Build a :class:`ReleaseRange` from raw commit records.

    Each raw commit carries ``sha``, ``subject``, ``author_email`` and (optionally)
    ``committer_email`` and ``message``; ticket ids are extracted from the subject and the full message.
    The parsing is kept separate from ``git`` so it can be unit-tested without a
    repository.
    """
    commits: list[ReleaseCommit] = []
    for raw in raw_commits:
        sha = _commit_sha(raw)
        subject = str(raw.get("subject") or "").strip()
        message = str(raw.get("message") or subject)
        author_email = str(raw.get("author_email") or "").strip()
        commits.append(
            ReleaseCommit(
                sha=sha,
                subject=subject,
                author_email=author_email,
                far_ids=parse_far_ids(f"{subject}\n{message}"),
                committer_email=str(raw.get("committer_email") or "").strip(),
                co_author_emails=parse_co_author_emails(message),
            )
        )
    if not commits:
        raise ReleaseRangeError(f"the range {from_ref}..{to_ref} contains no commits")
    return ReleaseRange(from_ref=from_ref, to_ref=to_ref, commits=tuple(commits))


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def collect_git_range(repo_path: Path | str, from_ref: str, to_ref: str) -> list[dict[str, str]]:
    """Read the commits in ``from_ref..to_ref`` from a real git repository.

    Returns raw records consumable by :func:`build_release_range`. Fails closed:
    a git error or an unparseable record raises :class:`ReleaseRangeError` rather
    than silently producing a short range.
    """
    if from_ref.startswith("-") or to_ref.startswith("-"):
        raise ReleaseRangeError(f"a git ref must not start with '-': {from_ref}..{to_ref}")
    command = [
        "git",
        "-C",
        str(repo_path),
        "log",
        f"--format=%H{_FIELD_SEP}%s{_FIELD_SEP}%ae{_FIELD_SEP}%ce{_FIELD_SEP}%B{_RECORD_SEP}",
        f"{from_ref}..{to_ref}",
    ]
    try:
        completed = subprocess.run(command, check=False, capture_output=True, timeout=120)  # noqa: S603 - fixed argv and no shell
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseRangeError(f"could not read git range {from_ref}..{to_ref}: {exc}") from exc
    if completed.returncode != 0:
        detail = _decode(completed.stderr).strip() or f"exit {completed.returncode}"
        raise ReleaseRangeError(f"git log failed for range {from_ref}..{to_ref}: {detail}")
    records: list[dict[str, str]] = []
    for raw_chunk in _decode(completed.stdout).split(_RECORD_SEP):
        chunk = raw_chunk.strip("\n")
        if not chunk.strip():
            continue
        fields = chunk.split(_FIELD_SEP)
        if len(fields) != 5:
            raise ReleaseRangeError(f"could not parse a git log record for range {from_ref}..{to_ref}")
        sha, subject, author_email, committer_email, message = fields
        records.append(
            {
                "sha": sha.strip(),
                "subject": subject,
                "author_email": author_email.strip(),
                "committer_email": committer_email.strip(),
                "message": message,
            }
        )
    return records
