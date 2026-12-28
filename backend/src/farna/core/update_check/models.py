"""Domain models for the opt-in version-notification update check.

Two ideas live here, both deliberately free of I/O so they are unit-testable in
isolation:

* :class:`UpdateCheckConfig` — the operator-settable knobs (automatic-check
  toggle / feed URL / interval). Automatic checks default OFF; the toggle never
  controls egress permission, which is the environment ceiling alone.
* :class:`UpdateCheckStatus` — the admin-surface payload. It must never imply
  "up to date" when egress is disallowed or no verified manifest exists: in
  those states ``latest_version`` and ``update_available`` are both ``None``
  and the status is ``disabled``/``unknown``.

The advisory "affected" judgement is a pure version comparison
(:func:`is_affected`); an uncomparable version is treated as AFFECTED so a
malformed advisory can never be silently cleared.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

#: The update check egress ceiling is off. Nothing is fetched, nothing is implied.
STATUS_DISABLED: Literal["disabled"] = "disabled"
#: Egress is allowed but no verified result exists (never run, or the last
#: attempt failed). Latest version is unknown.
STATUS_UNKNOWN: Literal["unknown"] = "unknown"
#: The last verified result names a latest version equal to or older than the
#: running version.
STATUS_UP_TO_DATE: Literal["up_to_date"] = "up_to_date"
#: The last verified result names a latest version newer than the running one.
STATUS_UPDATE_AVAILABLE: Literal["update_available"] = "update_available"

UpdateCheckState = Literal["disabled", "unknown", "up_to_date", "update_available"]

MESSAGE_DISABLED = "Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown"
MESSAGE_UNKNOWN = "Update check has no verified latest version yet"

_VERSION_PREFIX = re.compile(r"^(?:bundle-)?v", re.IGNORECASE)
_VERSION_PARTS = re.compile(r"[.+-]")


def parse_version(value: str) -> tuple[int, ...] | None:
    """Parse a dotted numeric release version into a comparable tuple.

    Accepts an optional leading ``v``/``bundle-v``. Returns ``None`` for any
    value that is not purely numeric after the prefix (a release candidate
    suffix or an empty string is not a final release version), so callers can
    decide how to treat an uncomparable value.
    """
    if not isinstance(value, str):
        return None
    stripped = _VERSION_PREFIX.sub("", value.strip())
    if not stripped:
        return None
    parts = _VERSION_PARTS.split(stripped)
    try:
        return tuple(int(part) for part in parts if part != "")
    except ValueError:
        return None


def compare_versions(left: str, right: str) -> int | None:
    """Return -1/0/1 for ``left`` vs ``right``, or ``None`` if uncomparable."""
    lp = parse_version(left)
    rp = parse_version(right)
    if lp is None or rp is None:
        return None
    width = max(len(lp), len(rp))
    a = lp + (0,) * (width - len(lp))
    b = rp + (0,) * (width - len(rp))
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def is_affected(running_version: str, fixed_in: str) -> bool:
    """True when ``running_version`` predates the advisory's ``fixed_in``.

    Uncomparable versions report ``True`` (affected) — over-reporting a security
    advisory is the safe direction; silently clearing one is not.
    """
    result = compare_versions(running_version, fixed_in)
    if result is None:
        return True
    return result < 0


@dataclass(frozen=True)
class UpdateCheckConfig:
    """Operator-settable update-check configuration. Automatic checks default OFF.

    ``auto_check_enabled`` controls AUTOMATIC checks only. Manual runs are
    governed by the environment egress ceiling, which this stored config can
    never override.
    """

    auto_check_enabled: bool = False
    feed_url: str = ""
    interval_seconds: int = 86400

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_check_enabled": self.auto_check_enabled,
            "feed_url": self.feed_url,
            "interval_seconds": self.interval_seconds,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> UpdateCheckConfig:
        if not isinstance(raw, dict):
            return cls()
        interval = raw.get("interval_seconds", 86400)
        if not isinstance(interval, int) or interval < 1:
            interval = 86400
        return cls(
            auto_check_enabled=bool(raw.get("auto_check_enabled", False)),
            feed_url=str(raw.get("feed_url") or ""),
            interval_seconds=interval,
        )


@dataclass(frozen=True)
class AdvisoryView:
    """An advisory as surfaced to the admin, with the running-version verdict."""

    identifier: str
    severity: str
    fixed_in: str
    summary: str
    url: str
    affected: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "identifier": self.identifier,
            "severity": self.severity,
            "fixed_in": self.fixed_in,
            "summary": self.summary,
            "url": self.url,
            "affected": self.affected,
        }


@dataclass(frozen=True)
class UpdateCheckStatus:
    """The admin-surface payload (see docs/version-notification.md)."""

    running_version: str
    egress_allowed: bool
    auto_check_enabled: bool
    feed_url: str
    interval_seconds: int
    last_check_at: str | None
    last_check_result: Literal["ok", "failed", "never"]
    last_check_error: str | None
    latest_version: str | None
    update_available: bool | None
    state: UpdateCheckState
    message: str
    channel: str | None = None
    minimum_upgrade_from: str | None = None
    release_date: str | None = None
    notes_url: str | None = None
    advisories: list[AdvisoryView] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running_version": self.running_version,
            "egress_allowed": self.egress_allowed,
            "auto_check_enabled": self.auto_check_enabled,
            "feed_url": self.feed_url,
            "interval_seconds": self.interval_seconds,
            "last_check_at": self.last_check_at,
            "last_check_result": self.last_check_result,
            "last_check_error": self.last_check_error,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "state": self.state,
            "message": self.message,
            "channel": self.channel,
            "minimum_upgrade_from": self.minimum_upgrade_from,
            "release_date": self.release_date,
            "notes_url": self.notes_url,
            "advisories": [advisory.to_dict() for advisory in self.advisories],
        }


@dataclass(frozen=True)
class PersistedCheckResult:
    """The last verified (or failed) check, as persisted across restarts."""

    fetched_at: str
    ok: bool
    source: Literal["feed", "file"]
    error: str | None = None
    latest_version: str | None = None
    channel: str | None = None
    minimum_upgrade_from: str | None = None
    release_date: str | None = None
    notes_url: str | None = None
    advisories: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fetched_at": self.fetched_at,
            "ok": self.ok,
            "source": self.source,
            "error": self.error,
            "latest_version": self.latest_version,
            "channel": self.channel,
            "minimum_upgrade_from": self.minimum_upgrade_from,
            "release_date": self.release_date,
            "notes_url": self.notes_url,
            "advisories": list(self.advisories),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> PersistedCheckResult | None:
        if not isinstance(raw, dict):
            return None
        fetched_at = raw.get("fetched_at")
        if not isinstance(fetched_at, str):
            return None
        advisories = raw.get("advisories")
        return cls(
            fetched_at=fetched_at,
            ok=bool(raw.get("ok", False)),
            source="file" if raw.get("source") == "file" else "feed",
            error=raw.get("error") if isinstance(raw.get("error"), str) else None,
            latest_version=raw.get("latest_version") if isinstance(raw.get("latest_version"), str) else None,
            channel=raw.get("channel") if isinstance(raw.get("channel"), str) else None,
            minimum_upgrade_from=raw.get("minimum_upgrade_from") if isinstance(raw.get("minimum_upgrade_from"), str) else None,
            release_date=raw.get("release_date") if isinstance(raw.get("release_date"), str) else None,
            notes_url=raw.get("notes_url") if isinstance(raw.get("notes_url"), str) else None,
            advisories=[dict(item) for item in advisories if isinstance(item, dict)] if isinstance(advisories, list) else [],
        )
