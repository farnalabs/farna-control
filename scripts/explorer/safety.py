"""FAR-2707 - read-only safety policy for the nightly explorer.

The explorer runs against a dedicated read-only account on control.farna.dev.
It must never perform a write action and must never spend sandbox or model
budget in the target app. This module is the single source of truth for that
rule.

It is deliberately a *deny* policy with an explicit allow list of
navigation-only actions:

* A control whose accessible label contains a destructive verb (the required
  Run, Delete, Archive, Save, Invite, Connect, Disconnect, Rotate, Disable,
  Enable, Approve, Reject, Submit, Send, plus additional write verbs such as
  Create, Update, Edit, Confirm, Start, Stop, Upload - and their common
  inflections) is never clicked.
* A route whose path mentions billing, integrations or admin is never visited.
* An absolute/external href is never followed: the crawl stays inside the app.
* Only anchors, buttons, tabs and menu items are even candidates.

``drive.mjs`` does not re-implement any of this. For every page it sends the
candidate controls to ``python scripts/explorer/safety.py --plan`` and clicks
ONLY the entries the plan returns under ``click``. Everything else comes back
under ``skipped`` with a reason and is recorded as a skip, never clicked. That
makes "a denied control is skipped, never clicked" a structural property of
the seam rather than a convention the crawler has to remember.

The two examples below are the contract:

    >>> decide({"action": "click", "label": "Run pipeline", "role": "button"}, "/runs")
    Decision(allowed=False, reason='destructive_verb:run')
    >>> decide({"action": "click", "label": "Open evidence", "role": "a", "href": "/evidence"}, "/runs")
    Decision(allowed=True, reason='navigation_only')
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

#: Destructive verbs. Matching is on whole words (plus regular inflections), so
#: "Run pipeline" is denied while "Runtime configuration" (one word) is not.
#:
#: The first fourteen are the required deny list. The rest are additional write
#: verbs: "never perform a write action" is the hard limit, so a control that
#: creates, updates, starts, stops or confirms something is skipped even though
#: it is not one of the named fourteen. Over-denying is safe; under-denying is
#: not.
DENIED_VERBS: tuple[str, ...] = (
    "run",
    "delete",
    "archive",
    "save",
    "invite",
    "connect",
    "disconnect",
    "rotate",
    "disable",
    "enable",
    "approve",
    "reject",
    "submit",
    "send",
    # Additional write actions.
    "create",
    "update",
    "edit",
    "add",
    "remove",
    "confirm",
    "reset",
    "start",
    "stop",
    "pause",
    "resume",
    "retry",
    "requeue",
    "execute",
    "upload",
    "import",
    "sync",
    "merge",
    "deploy",
    "logout",
    "toggle",
    "apply",
    "install",
    "uninstall",
    "revoke",
    "grant",
    "assign",
    "unassign",
)

#: Route-path fragments that are never visited. Matched against the path only
#: (never the query string) and case-insensitively.
DENIED_ROUTE_MARKERS: tuple[str, ...] = ("billing", "integrations", "admin")

#: The only action a crawler control may take. Page visits are not decided
#: here: ``drive.mjs`` visits the configured routes directly, and only a click
#: on a control that passed ``decide`` is ever performed. Allowing any other
#: action would let a control reach the browser without a label check.
ALLOWED_ACTIONS: frozenset[str] = frozenset({"click"})

#: DOM roles a control must have to be clickable at all. ``input[type=submit]``
#: and role-less elements are not eligible.
SAFE_ROLES: frozenset[str] = frozenset({"a", "button", "tab", "menuitem", "summary", "link"})

_WORD_RE = re.compile(r"[a-z0-9]+")

#: Irregular inflections that a suffix rule cannot derive.
_IRREGULAR_FORMS: dict[str, frozenset[str]] = {
    "run": frozenset({"running", "rerun", "ran"}),
    "send": frozenset({"sent", "sending"}),
    "submit": frozenset({"submitted", "submitting", "submission"}),
    "apply": frozenset({"applied", "applies", "applying"}),
    "retry": frozenset({"retried", "retries", "retrying"}),
    "reset": frozenset({"resetting"}),
    "stop": frozenset({"stopped", "stopping"}),
}


@dataclass(frozen=True)
class Decision:
    """The outcome of applying the policy to one candidate control."""

    allowed: bool
    reason: str


def _decision(allowed: bool, reason: str) -> Decision:
    return Decision(allowed=allowed, reason=reason)


def _label_words(label: str) -> set[str]:
    return set(_WORD_RE.findall(label.lower()))


def _verb_forms(verb: str) -> set[str]:
    forms = {verb, f"{verb}s", f"{verb}es", f"{verb}d", f"{verb}ed"}
    stem = verb.removesuffix("e")
    forms.add(f"{stem}ing")
    forms |= set(_IRREGULAR_FORMS.get(verb, frozenset()))
    return forms


def denied_verb(label: str) -> str | None:
    """Return the first destructive verb present in ``label``, else ``None``."""

    words = _label_words(label)
    for verb in DENIED_VERBS:
        if words & _verb_forms(verb):
            return verb
    return None


def route_path(value: str) -> str:
    """Return the lower-cased path of ``value`` (a path or an absolute URL).

    Only the path is inspected: a query string must never be able to smuggle a
    denied word in, and a path must never be able to hide one in a query.
    """

    raw = (value or "").strip()
    if not raw:
        return ""
    if "://" in raw or raw.startswith("//"):
        try:
            return (urlsplit(raw).path or "").lower()
        except ValueError:
            return raw.lower()
    # A bare path may still carry a query/fragment.
    return re.split(r"[?#]", raw, maxsplit=1)[0].lower()


def denied_route_marker(value: str) -> str | None:
    """Return the denied marker present in ``value``'s path, else ``None``."""

    path = route_path(value)
    for marker in DENIED_ROUTE_MARKERS:
        if marker in path:
            return marker
    return None


def is_external_href(href: str) -> bool:
    """True for anything that would leave the app (absolute URL, mailto, ...)."""

    raw = (href or "").strip()
    if not raw:
        return False
    if raw.startswith("#"):
        return False
    if raw.startswith("//"):
        return True
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw))


def decide(control: Mapping[str, Any], route: str) -> Decision:
    """Decide whether one candidate control may be activated on ``route``.

    ``control`` keys (all optional except ``action``/``label`` in practice):
    ``action`` (``click`` or ``navigate``), ``label``, ``href`` and ``role``.
    """

    action = str(control.get("action") or "click").strip().lower()
    label = str(control.get("label") or "")
    href = str(control.get("href") or "")
    role = str(control.get("role") or "").strip().lower()

    if action not in ALLOWED_ACTIONS:
        return _decision(False, f"unsupported_action:{action}")

    marker = denied_route_marker(route)
    if marker is not None:
        return _decision(False, f"denied_route:{marker}")

    if href:
        href_marker = denied_route_marker(href)
        if href_marker is not None:
            return _decision(False, f"denied_route:{href_marker}")
        if is_external_href(href):
            return _decision(False, "external_navigation")

    verb = denied_verb(label)
    if verb is not None:
        return _decision(False, f"destructive_verb:{verb}")

    if role not in SAFE_ROLES:
        return _decision(False, f"unsafe_role:{role or 'none'}")

    return _decision(True, "navigation_only")


def plan(route: str, controls: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Split ``controls`` into ``click`` (allowed) and ``skipped`` (denied).

    Each returned entry keeps the control's ``index`` so the caller can click
    the exact element it discovered. No denied control ever appears in
    ``click`` - that is the invariant the crawler relies on.
    """

    clickable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for position, control in enumerate(controls):
        decision = decide(control, route)
        entry = {
            "index": int(control.get("index", position)),
            "action": str(control.get("action") or "click").strip().lower(),
            "label": str(control.get("label") or ""),
            "href": str(control.get("href") or ""),
            "role": str(control.get("role") or "").strip().lower(),
            "allowed": decision.allowed,
            "reason": decision.reason,
        }
        if decision.allowed:
            clickable.append(entry)
        else:
            skipped.append(entry)
    return {"route": route, "click": clickable, "skipped": skipped}


def describe() -> dict[str, Any]:
    """Return the policy as data, for operators and the architecture test."""

    return {
        "denied_verbs": list(DENIED_VERBS),
        "denied_route_markers": list(DENIED_ROUTE_MARKERS),
        "allowed_actions": sorted(ALLOWED_ACTIONS),
        "safe_roles": sorted(SAFE_ROLES),
    }


def _read_payload() -> dict[str, Any]:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON on stdin: {exc}") from exc
    if not isinstance(payload, dict):
        raise SystemExit("stdin JSON must be an object")
    return payload


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only explorer safety policy (FAR-2707).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--describe", action="store_true", help="print the policy as JSON")
    group.add_argument("--decide", action="store_true", help="decide one control read from stdin")
    group.add_argument("--plan", action="store_true", help="plan all controls read from stdin")
    args = parser.parse_args(argv)

    if args.describe:
        json.dump(describe(), sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0

    payload = _read_payload()
    route = str(payload.get("route") or "/")

    if args.decide:
        control = payload.get("control")
        if not isinstance(control, Mapping):
            raise SystemExit("payload.control must be an object")
        decision = decide(control, route)
        json.dump({"allowed": decision.allowed, "reason": decision.reason}, sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0

    controls = payload.get("controls")
    if not isinstance(controls, list):
        raise SystemExit("payload.controls must be a list")
    if not all(isinstance(control, Mapping) for control in controls):
        raise SystemExit("every entry of payload.controls must be an object")
    json.dump(plan(route, controls), sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by the workflow, not pytest
    raise SystemExit(main())
