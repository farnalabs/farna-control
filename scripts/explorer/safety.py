"""FAR-2707 - read-only safety policy for the nightly explorer.

The explorer runs against a dedicated read-only account on control.farna.dev.
It must never perform a write action and must never spend sandbox or model
budget in the target app. This module is the single source of truth for that
rule.

The policy is **default-deny**:

* Only a plain in-app anchor (role ``a``/``link`` with a safe relative ``href``)
  is navigation-safe. Anything without an href - a button, a tab, a menu item,
  a summary, an ``a`` with no href - is ``unsafe_no_href`` and is never clicked.
  A control with no accessible name is ``unlabelled_control`` and is skipped.
* The accessible name is built from EVERY source concatenated (``aria-label``,
  inner text, ``title``, image ``alt``, SVG ``<title>``, form ``value``), so an
  ``aria-label`` of "Options" cannot shadow visible text that says "Delete".
* A destructive verb or a multi-word write phrase ("sign out", "generate api
  key", "roll back", ...) anywhere in the name denies the control.
* A route whose path mentions billing, integrations or admin is never visited.
* An absolute/external/backslash href is never followed: the crawl stays inside
  the app.

``drive.mjs`` does not re-implement any of this. For every page it sends the
candidate controls to ``python scripts/explorer/safety.py --plan`` and clicks
ONLY the entries the plan returns under ``click``. Everything else comes back
under ``skipped`` with a reason and is recorded as a skip, never clicked. That
makes "a denied control is skipped, never clicked" a structural property of
the seam rather than a convention the crawler has to remember.

The examples below are the contract:

    >>> decide({"action": "click", "label": "Run pipeline", "role": "button"}, "/runs")
    Decision(allowed=False, reason='destructive_verb:run')
    >>> decide({"action": "click", "label": "Open evidence", "role": "a", "href": "/evidence"}, "/runs")
    Decision(allowed=True, reason='navigation_read')
    >>> decide({"action": "click", "label": "Analytics", "role": "a", "href": "/analytics"}, "/runs")
    Decision(allowed=True, reason='navigation_only')
    >>> decide({"action": "click", "label": "Sign out", "role": "a", "href": "/logout"}, "/runs")
    Decision(allowed=False, reason='denied_phrase:sign out')
    >>> decide({"action": "click", "label": "", "role": "a", "href": "/runs"}, "/runs")
    Decision(allowed=False, reason='unlabelled_control')
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

#: The ticket's required deny list, verbatim. Pinned independently by
#: ``test_explorer_safety.py`` so deleting one here fails the suite.
REQUIRED_DENIED_VERBS: tuple[str, ...] = (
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
)

#: Destructive verbs. Matching is on whole words (plus regular inflections), so
#: "Run pipeline" is denied while "Runtime configuration" (one word) is not.
#:
#: The first fourteen are the required deny list. The rest are additional write
#: verbs: "never perform a write action" is the hard limit, so a control that
#: creates, updates, starts, stops, renames, purges or publishes something is
#: skipped even though it is not one of the named fourteen. Over-denying is
#: safe; under-denying is not.
DENIED_VERBS: tuple[str, ...] = (
    *REQUIRED_DENIED_VERBS,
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
    # Destructive verbs named by the safety review.
    "purge",
    "rename",
    "discard",
    "deactivate",
    "terminate",
    "wipe",
    "clear",
    "publish",
    "rollback",
    "promote",
)

#: Multi-word write/destructive phrases. A single verb lookup cannot see these
#: ("sign" and "out" are individually harmless), so they are matched on the
#: normalised name. "Sign out" is the one that matters most: it ends the
#: read-only session mid-crawl.
DENIED_PHRASES: tuple[str, ...] = (
    "sign out",
    "sign off",
    "log out",
    "turn off",
    "generate api key",
    "generate token",
    "reveal secret",
    "show token",
    "roll back",
)

#: Explicit read-only allowlist. This is the ONLY vocabulary that classifies a
#: navigation control as a read; a control whose name carries none of these and
#: is not a plain in-app link is left unclassified and skipped.
READ_ONLY_VERBS: frozenset[str] = frozenset({"open", "view", "details", "next", "back", "filter", "sort", "expand", "collapse"})

#: Route-path fragments that are never visited. Matched against the path only
#: (never the query string) and case-insensitively.
DENIED_ROUTE_MARKERS: tuple[str, ...] = ("billing", "integrations", "admin")

#: Path fragments that denote a session or SSO side effect. A plain GET to one
#: of these is still a state change (it ends the read-only session, or starts an
#: OIDC/SAML flow with side effects), so an href carrying one is never clicked.
#: Matched against the path with every separator removed, so ``/sign-in`` and
#: ``/signin`` both match ``signin``.
DENIED_HREF_MARKERS: tuple[str, ...] = ("logout", "signout", "signin", "oidc", "saml")

#: Path SEGMENTS that name a destructive action. Matched as an exact base-form
#: segment (``/delete``, ``/archive``, ``/logout``), never as an inflection:
#: ``/runs`` is a navigation route, not the ``run`` action. The inflected
#: :func:`denied_verb` check still runs over the accessible NAME.
DENIED_PATH_SEGMENTS: frozenset[str] = frozenset(DENIED_VERBS)

#: API path prefixes a GET must never issue. These reads are mutation-shaped or
#: identity-shaped: the admin API, and the SSO initiation endpoints, which start
#: a provider round-trip. Aborted by the driver's request guard.
DENIED_GET_PREFIXES: tuple[str, ...] = (
    "/api/v1/admin/",
    "/api/v1/auth/oidc/",
    "/api/v1/auth/saml/",
)

#: The only action a crawler control may take. Page visits are not decided
#: here: ``drive.mjs`` visits the configured routes directly, and only a click
#: on a control that passed ``decide`` is ever performed. Allowing any other
#: action would let a control reach the browser without a label check.
ALLOWED_ACTIONS: frozenset[str] = frozenset({"click"})

#: DOM roles a control must have to be clickable at all. ``input[type=submit]``
#: and role-less elements are not eligible.
SAFE_ROLES: frozenset[str] = frozenset({"a", "button", "tab", "menuitem", "summary", "link"})

#: The roles that make an ``href`` a plain in-app link. A non-anchor role that
#: carries an href is not a plain link and is not trusted.
ANCHOR_ROLES: frozenset[str] = frozenset({"a", "link"})

#: Every field consulted to build the accessible name. An aria-label alone is
#: never the whole name: a control whose visible text says "Delete" is denied
#: even when its aria-label says "Options".
NAME_SOURCES: tuple[str, ...] = ("label", "aria_label", "inner_text", "title", "img_alt", "svg_title", "value")

_WORD_RE = re.compile(r"[a-z0-9]+")
_PUNCT_RE = re.compile(r"[^a-z0-9]+")

#: Irregular inflections that a suffix rule cannot derive.
_IRREGULAR_FORMS: dict[str, frozenset[str]] = {
    "run": frozenset({"running", "rerun", "ran"}),
    "send": frozenset({"sent", "sending"}),
    "submit": frozenset({"submitted", "submitting", "submission"}),
    "apply": frozenset({"applied", "applies", "applying"}),
    "retry": frozenset({"retried", "retries", "retrying"}),
    "reset": frozenset({"resetting"}),
    "stop": frozenset({"stopped", "stopping"}),
    "purge": frozenset({"purged", "purging"}),
    "wipe": frozenset({"wiped", "wiping"}),
    "clear": frozenset({"cleared", "clearing"}),
    "promote": frozenset({"promoted", "promoting"}),
    "terminate": frozenset({"terminated", "terminating"}),
    "deactivate": frozenset({"deactivated", "deactivating"}),
    "rollback": frozenset({"rolledback"}),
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


def _normalise_phrase(text: str) -> str:
    """Lower-case and collapse every run of punctuation/space to one space."""

    return _PUNCT_RE.sub(" ", text.lower()).strip()


def accessible_name(control: Mapping[str, Any]) -> str:
    """Build the accessible name from EVERY source, concatenated.

    ``control`` may carry the individual sources (``aria_label``,
    ``inner_text``, ``title``, ``img_alt``, ``svg_title``, ``value``, ``label``)
    and/or a ``sources`` mapping of the same. All non-empty values are joined,
    so no single attribute can shadow the rest.
    """

    parts: list[str] = []
    for field in NAME_SOURCES:
        value = control.get(field)
        if isinstance(value, str) and value.strip():
            parts.append(" ".join(value.split()))
    sources = control.get("sources")
    if isinstance(sources, Mapping):
        for key in sorted(sources):
            value = sources.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(" ".join(value.split()))
    # De-duplicate while keeping a stable order, so "Open" + "Open" is "Open".
    seen: set[str] = set()
    unique: list[str] = []
    for part in parts:
        if part not in seen:
            seen.add(part)
            unique.append(part)
    return " ".join(unique)


def denied_verb(label: str) -> str | None:
    """Return the first destructive verb present in ``label``, else ``None``."""

    words = _label_words(label)
    for verb in DENIED_VERBS:
        if words & _verb_forms(verb):
            return verb
    return None


def denied_phrase(label: str) -> str | None:
    """Return the first denied multi-word phrase present in ``label``, else ``None``."""

    padded = f" {_normalise_phrase(label)} "
    for phrase in DENIED_PHRASES:
        if f" {phrase} " in padded:
            return phrase
    return None


def has_read_only_verb(label: str) -> bool:
    """True when the name carries an explicit read-only navigation word."""

    return bool(_label_words(label) & READ_ONLY_VERBS)


def _fully_unquote(value: str) -> str:
    """Percent-decode ``value`` until it stops changing (bounded).

    The server (uvicorn) decodes the request path once, so ``/%61dmin`` arrives
    as ``/admin``. A policy that inspected the raw path would miss it. Decoding
    here - repeatedly, to survive a double-encoded input - makes the deny list
    look at the path the server will actually resolve.
    """

    decoded = value
    for _ in range(3):
        try:
            next_value = unquote(decoded)
        except (UnicodeDecodeError, ValueError):  # pragma: no cover - defensive
            break
        if next_value == decoded:
            break
        decoded = next_value
    return decoded


def _remove_dot_segments(path: str) -> str:
    """Resolve ``.``/``..`` segments without touching the file system.

    ``/a/../admin`` must not slip past an ``admin`` marker, and ``/./admin``
    must not either. The result is rooted (a relative ``runs`` becomes
    ``/runs``), which is safe for a deny check: it only ever adds a leading
    slash.
    """

    if not path:
        return ""
    output: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if output:
                output.pop()
            continue
        output.append(segment)
    normalised = "/" + "/".join(output)
    if path.endswith("/") and normalised != "/":
        normalised += "/"
    return normalised


def route_path(value: str) -> str:
    """Return the decoded, normalised, lower-cased path of ``value``.

    Only the path is inspected: a query string must never be able to smuggle a
    denied word in, and a path must never be able to hide one in a query.

    Percent-encoding and dot-segments are resolved HERE, before any marker is
    matched, because the server resolves them too: ``/%61dmin`` and
    ``/x/../admin`` both reach the deny list as ``/admin``.
    """

    raw = (value or "").strip()
    if not raw:
        return ""
    if "://" in raw or raw.startswith("//"):
        try:
            path = urlsplit(raw).path or ""
        except ValueError:
            path = raw
    else:
        # A bare path may still carry a query/fragment.
        path = re.split(r"[?#]", raw, maxsplit=1)[0]
    return _remove_dot_segments(_fully_unquote(path)).lower()


def _compact_path(path: str) -> str:
    """Lower-case alphanumerics only, so ``/sign-in`` and ``/signin`` agree."""

    return _PUNCT_RE.sub("", path.lower())


def denied_href_marker(href: str) -> str | None:
    """Return the session/SSO marker present in an href's path, else ``None``."""

    compact = _compact_path(route_path(href))
    for marker in DENIED_HREF_MARKERS:
        if marker in compact:
            return marker
    return None


def denied_path_segment(href: str) -> str | None:
    """Return an exact destructive-action path segment in ``href``, else ``None``.

    Exact base forms only: ``/runs/42/delete`` is denied for ``delete`` while
    ``/runs`` is a navigation route and passes.
    """

    for segment in route_path(href).split("/"):
        compact = _compact_path(segment)
        if compact in DENIED_PATH_SEGMENTS:
            return compact
    return None


def denied_href_reason(href: str) -> str | None:
    """Classify an href's PATH as a write/session/SSO side effect, else ``None``.

    This is the href half of the default-deny policy: an ``a`` whose label looks
    harmless can still have ``href="/logout"`` or ``href="/api/v1/runs/42/delete"``.
    """

    path = route_path(href)
    if not path:
        return None
    marker = denied_href_marker(href)
    if marker is not None:
        return f"denied_href:{marker}"
    phrase = denied_phrase(path)
    if phrase is not None:
        return f"denied_phrase:{phrase}"
    # The API surface is where a GET can carry a side effect, so the full
    # inflected verb check runs over it. A page navigation route such as
    # ``/runs`` is not denied by the ``run`` inflection; an API path
    # ``/api/v1/runs`` is (over-denying the API is safe).
    if path.startswith("/api/"):
        verb = denied_verb(path)
        if verb is not None:
            return f"destructive_verb:{verb}"
    segment = denied_path_segment(href)
    if segment is not None:
        return f"destructive_verb:{segment}"
    return None


def mutation_get_reason(value: str) -> str | None:
    """Return why a GET to ``value`` is mutation-shaped, else ``None``.

    Used by the driver's request guard: even a GET is refused when it targets
    the admin API, the SSO initiation endpoints, or a path segment that names a
    destructive action.
    """

    path = route_path(value)
    if not path:
        return None
    for prefix in DENIED_GET_PREFIXES:
        if path.startswith(prefix):
            return f"denied_get_prefix:{prefix}"
    segment = denied_path_segment(value)
    if segment is not None:
        return f"denied_get_segment:{segment}"
    return None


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


def has_backslash_href(href: str) -> bool:
    """True for a path that uses backslashes (an ambiguous, off-app link).

    A browser may treat ``\\evil.example`` or ``/\\\\evil.example`` as a
    protocol-relative URL, so a backslash href is never navigation-safe.
    """

    return "\\" in (href or "")


def classify(control: Mapping[str, Any], route: str) -> Decision:  # NOSONAR python:S3776 - the default-deny precedence must stay in one auditable function
    """Apply the default-deny policy and return a reason for the outcome.

    The public contract is :func:`decide`; this is the same function with the
    single ``Decision`` return the callers and docs use.
    """

    action = str(control.get("action") or "click").strip().lower()
    name = accessible_name(control)
    href = str(control.get("href") or "")
    role = str(control.get("role") or "").strip().lower()

    if action not in ALLOWED_ACTIONS:
        return _decision(False, f"unsupported_action:{action}")

    marker = denied_route_marker(route)
    if marker is not None:
        return _decision(False, f"denied_route:{marker}")

    phrase = denied_phrase(name)
    if phrase is not None:
        return _decision(False, f"denied_phrase:{phrase}")

    verb = denied_verb(name)
    if verb is not None:
        return _decision(False, f"destructive_verb:{verb}")

    if not name.strip():
        return _decision(False, "unlabelled_control")

    if role not in SAFE_ROLES:
        return _decision(False, f"unsafe_role:{role or 'none'}")

    if href:
        href_marker = denied_route_marker(href)
        if href_marker is not None:
            return _decision(False, f"denied_route:{href_marker}")
        if has_backslash_href(href):
            return _decision(False, "unsafe_href:backslash")
        if is_external_href(href):
            return _decision(False, "external_navigation")
        href_reason = denied_href_reason(href)
        if href_reason is not None:
            return _decision(False, href_reason)

    if not href.strip():
        # A control with no href is not navigation-safe: a click may submit a
        # form, toggle state or fire a request we cannot see from the DOM.
        return _decision(False, "unsafe_no_href")

    if role not in ANCHOR_ROLES:
        # A non-anchor carrying an href is not a plain in-app link.
        return _decision(False, f"unsafe_role:{role}")

    if has_read_only_verb(name):
        return _decision(True, "navigation_read")
    return _decision(True, "navigation_only")


def decide(control: Mapping[str, Any], route: str) -> Decision:
    """Decide whether one candidate control may be activated on ``route``."""

    return classify(control, route)


def plan(route: str, controls: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Split ``controls`` into ``click`` (allowed) and ``skipped`` (denied).

    Each returned entry carries every key the driver's ``controlKey`` reads
    (``tag``, ``role``, ``label``, ``href``) plus the accessible-name sources,
    so the driver can match the vetted node again and re-assert the decision.
    No denied control ever appears in ``click`` - that is the invariant the
    crawler relies on.
    """

    clickable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for position, control in enumerate(controls):
        decision = classify(control, route)
        entry: dict[str, Any] = {
            "index": int(control.get("index", position)),
            "action": str(control.get("action") or "click").strip().lower(),
            "tag": str(control.get("tag") or "").strip().lower(),
            "label": accessible_name(control),
            "href": str(control.get("href") or ""),
            "role": str(control.get("role") or "").strip().lower(),
            "allowed": decision.allowed,
            "reason": decision.reason,
        }
        for field in ("aria_label", "inner_text", "title", "img_alt", "svg_title", "value"):
            entry[field] = str(control.get(field) or "")
        (clickable if decision.allowed else skipped).append(entry)
    return {"route": route, "click": clickable, "skipped": skipped}


def check_routes(routes: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Validate configured routes against the deny list at STARTUP.

    Returns one violation per route whose path carries a denied marker. The
    driver exits non-zero on any violation: a configured admin/billing route
    must fail the run before the browser opens, not be discovered nightly.
    """

    violations: list[dict[str, str]] = []
    for route in routes:
        path = str(route.get("path") or "")
        marker = denied_route_marker(path)
        if marker is not None:
            violations.append({"path": path, "marker": marker})
    return violations


def describe() -> dict[str, Any]:
    """Return the policy as data, for operators and the architecture test."""

    return {
        "denied_verbs": list(DENIED_VERBS),
        "required_denied_verbs": list(REQUIRED_DENIED_VERBS),
        "denied_phrases": list(DENIED_PHRASES),
        "read_only_verbs": sorted(READ_ONLY_VERBS),
        "name_sources": list(NAME_SOURCES),
        "denied_route_markers": list(DENIED_ROUTE_MARKERS),
        "denied_href_markers": list(DENIED_HREF_MARKERS),
        "denied_path_segments": sorted(DENIED_PATH_SEGMENTS),
        "denied_get_prefixes": list(DENIED_GET_PREFIXES),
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
    group.add_argument("--check-routes", action="store_true", help="validate configured routes from stdin")
    group.add_argument("--check-path", action="store_true", help="classify one URL/path from stdin")
    args = parser.parse_args(argv)

    if args.describe:
        json.dump(describe(), sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0

    payload = _read_payload()

    if args.check_path:
        value = str(payload.get("path") or "")
        json.dump(
            {
                "marker": denied_route_marker(value),
                "href_reason": denied_href_reason(value),
                "mutation_get_reason": mutation_get_reason(value),
            },
            sys.stdout,
            sort_keys=True,
        )
        sys.stdout.write("\n")
        return 0

    if args.check_routes:
        routes = payload.get("routes")
        if not isinstance(routes, list):
            raise SystemExit("payload.routes must be a list")
        json.dump({"violations": check_routes(routes)}, sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0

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
