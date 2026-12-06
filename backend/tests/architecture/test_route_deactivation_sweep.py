"""Architecture guard: gated manifest routes and the mobile-layout sweep cannot drift.

FAR-3023. The mobile-layout Playwright sweep
(``frontend/tests/e2e/mobile-layout.spec.ts``) walks every manifest route and
fails on a route that redirects instead of rendering — a silent skip is forbidden
(FAR-1850). A route that is *gated off* by the app router may only be skipped
when it appears in that file's ``DEACTIVATED_ROUTES`` map with a per-route gate
reason.

That map lives in an E2E spec, so a mismatch detonated at DEPLOY time, not PR
time: PR #4005 (FAR-2993) hard-disabled the assistant routes
(``feature_flag: assistant``) and the staging mobile-layout sweep then failed
all three because they were missing from ``DEACTIVATED_ROUTES``; deploys were
broken for ~13h until #4008 added them. This suite moves that detection to PR
time by statically reading the two artefacts and asserting they agree.

Deterministic deactivation
--------------------------
A route is *deterministically* gated off — for every sweep identity, regardless
of plan / dev-mode / permission state — when it declares one of:

* ``system_admin_only: true`` (on the route entry, or via a
  ``sidebar_group`` whose group is ``system_admin_only``) — neither the staging
  org-admin nor the local mock identity carries an ``is_system_admin`` claim; or
* a ``feature_flag`` whose name is in the backend's ``HARD_DISABLED_FLAGS`` — no
  plan, licence or org override can enable it (``farna.core.feature_flags``).

Those are the exact classes that redirect in BOTH sweep environments and so MUST
be in ``DEACTIVATED_ROUTES``. This is the FAR-2993 shape.

Out of scope (runtime-dependent, not structurally knowable at PR time):
``required_roles`` / ``required_entitlement`` / ``required_permissions`` /
``private_preview`` / ``in_dev``. A route carrying those still *renders* for the
sweep identities while the role/permission/plan/dev-mode facts allow it, and the
sweep itself (FAR-1850) fails any route that redirects without a map entry.
They are therefore a "proven-renderable sweep path": if one genuinely starts
deactivating, the sweep catches it — but that is env-state, not a code-declared
deterministic gate, so this suite deliberately does not force them into the map
(doing so would wrongly skip routes that render today).

The reverse direction is also enforced: every ``DEACTIVATED_ROUTES`` entry must
be a swept manifest route that declares at least one gate. An entry for a route
with no gate at all is an arbitrary "skip it" (exactly what FAR-1850 bans), and
an entry naming a route the sweep no longer visits is stale.

All parsing is anti-vacuity: the guard asserts it actually extracted the map, so
an extractor that silently matched nothing fails rather than passing green.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from farna.core.feature_flags import HARD_DISABLED_FLAGS

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MANIFEST_PATH = _REPO_ROOT / "frontend" / "src" / "manifest.yaml"
_SPEC_PATH = _REPO_ROOT / "frontend" / "tests" / "e2e" / "mobile-layout.spec.ts"

# A DEACTIVATED_ROUTES line:  '  /route': 'reason text',  (single-quoted key + value).
# Values never contain a single quote (double quotes inside are fine), so the
# value group runs to the last quote on the line.
_DEACTIVATED_LINE = re.compile(r"^\s*'(?P<key>[^']+)':\s*'(?P<reason>.*)',?\s*$")


def _parse_deactivated_routes(spec_text: str) -> dict[str, str]:
    """Extract the ``DEACTIVATED_ROUTES`` map from the mobile-layout spec.

    Raises ``AssertionError`` if a key-shaped line cannot be parsed, so a
    malformed entry fails loudly instead of being silently dropped (a parser
    that finds nothing must never be read as "the map is empty / harmless").
    """
    start = spec_text.index("const DEACTIVATED_ROUTES")
    end = spec_text.index("const DEACTIVATED_ROUTES_SET")
    block = spec_text[start:end]
    parsed: dict[str, str] = {}
    for raw in block.splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        # The opening declaration line and the closing brace are not entries.
        if line.startswith("const "):
            continue
        if line in {"}", "};"}:
            continue
        match = _DEACTIVATED_LINE.match(line)
        assert match is not None, f"Unparseable DEACTIVATED_ROUTES line (would be silently dropped): {line!r}"
        parsed[match.group("key")] = match.group("reason")
    return parsed


def _load_manifest() -> tuple[dict, dict]:
    data = yaml.safe_load(_MANIFEST_PATH.read_text(encoding="utf-8")) or {}
    routes = data.get("routes") or {}
    groups = data.get("sidebar_groups") or {}
    return routes, groups


def _is_swept(route: str) -> bool:
    """Mirror ``enumerateRoutes()`` in mobile-layout.spec.ts exactly."""
    if not route.startswith("/"):
        return False
    if route == "/login":
        return False
    if "oauth" in route:
        return False
    if "/auth/" in route:
        return False
    return "://" not in route


def _sidebar_system_admin(entry: dict, groups: dict) -> bool:
    group = entry.get("sidebar_group")
    if not group:
        return False
    return bool((groups.get(group) or {}).get("system_admin_only"))


def _declared_gate_signals(entry: dict, groups: dict) -> set[str]:
    """Every gate the manifest entry declares (mirrors ``entryCarriesGate`` + feature_flag)."""
    signals: set[str] = set()
    if entry.get("required_entitlement"):
        signals.add("required_entitlement")
    if entry.get("required_roles"):
        signals.add("required_roles")
    if entry.get("required_permissions"):
        signals.add("required_permissions")
    if entry.get("visibility") == "private_preview":
        signals.add("private_preview")
    if entry.get("visibility") == "in_dev":
        signals.add("in_dev")
    if entry.get("system_admin_only"):
        signals.add("system_admin_only")
    if _sidebar_system_admin(entry, groups):
        signals.add("sidebar_system_admin")
    flag = entry.get("feature_flag")
    if flag:
        signals.add(f"feature_flag:{flag}")
    return signals


def _deterministic_off_reasons(entry: dict, groups: dict, hard_disabled_flags: frozenset[str]) -> list[str]:
    """Gate reasons that deactivate the route for EVERY sweep identity."""
    reasons: list[str] = []
    if entry.get("system_admin_only") or _sidebar_system_admin(entry, groups):
        reasons.append("system_admin_only")
    flag = entry.get("feature_flag")
    if flag and flag in hard_disabled_flags:
        reasons.append(f"feature_flag:{flag} (HARD_DISABLED)")
    return reasons


def _missing_deactivations(
    routes: dict,
    groups: dict,
    deactivated: dict[str, str],
    hard_disabled_flags: frozenset[str],
) -> list[str]:
    """Swept routes that are deterministically gated off but absent from the map."""
    missing: list[str] = []
    for path, entry in routes.items():
        if not _is_swept(path):
            continue
        if path in deactivated:
            continue
        if _deterministic_off_reasons(entry or {}, groups, hard_disabled_flags):
            missing.append(path)
    return sorted(missing)


def _arbitrary_deactivations(routes: dict, groups: dict, deactivated: dict[str, str]) -> list[str]:
    """Map entries that are not a swept route, or whose route declares no gate at all."""
    problems: list[str] = []
    for path in sorted(deactivated):
        if not _is_swept(path):
            problems.append(f"{path} (not a swept manifest route)")
            continue
        entry = routes.get(path)
        if entry is None:
            problems.append(f"{path} (not in manifest)")
            continue
        if not _declared_gate_signals(entry, groups):
            problems.append(f"{path} (declares no gate — arbitrary skip)")
    return problems


# ── Reality checks: the shipped manifest + spec agree today ──────────────────


def test_parser_extracts_the_real_map_and_drops_nothing() -> None:
    """Anti-vacuity: the map must parse to a non-empty set of route keys."""
    parsed = _parse_deactivated_routes(_SPEC_PATH.read_text(encoding="utf-8"))
    assert parsed, "DEACTIVATED_ROUTES parsed to zero entries — the extractor is broken, so every other assertion here would be vacuous."
    for key in parsed:
        assert key.startswith("/"), f"DEACTIVATED_ROUTES key is not a route path: {key!r}"


def test_no_deterministically_gated_route_is_missing_from_deactivated_routes() -> None:
    """The FAR-2993 guard: every system-admin / hard-disabled-flag route must be listed.

    A route that is deterministically gated off for the sweep identities (system
    admin, or a HARD_DISABLED feature flag) and is absent from
    ``DEACTIVATED_ROUTES`` makes the staging mobile-layout sweep fail at deploy
    time. Add the route to ``DEACTIVATED_ROUTES`` with its per-route gate reason.
    """
    routes, groups = _load_manifest()
    deactivated = _parse_deactivated_routes(_SPEC_PATH.read_text(encoding="utf-8"))
    missing = _missing_deactivations(routes, groups, deactivated, HARD_DISABLED_FLAGS)
    assert not missing, (
        "Gated-off manifest routes missing from DEACTIVATED_ROUTES in "
        f"frontend/tests/e2e/mobile-layout.spec.ts: {missing}. These deactivate for the "
        "sweep identities (system_admin_only, or a HARD_DISABLED feature flag) so the "
        "mobile-layout sweep would fail at deploy time (FAR-2993/FAR-1850). Add each "
        "route to DEACTIVATED_ROUTES with the gate that redirects it as the reason."
    )


def test_deactivated_routes_only_cover_swept_routes_with_a_declared_gate() -> None:
    """No arbitrary skips: every entry is a swept route that declares a real gate."""
    routes, groups = _load_manifest()
    deactivated = _parse_deactivated_routes(_SPEC_PATH.read_text(encoding="utf-8"))
    problems = _arbitrary_deactivations(routes, groups, deactivated)
    assert not problems, f"DEACTIVATED_ROUTES contains entries that are not a swept manifest route or whose route declares no gate: {problems}. Silent sweep skips are forbidden (FAR-1850): every entry must name a route whose manifest entry carries a real gate."


# ── Detection proof: the logic actually flags the FAR-2993 class ─────────────
#
# These run the SAME helpers on synthetic inputs. They fail if the detection
# stops reporting a gated-off route that is missing from the map — a "clean"
# result from logic that never reports is the exact failure mode this guard
# exists to prevent.

_SYNTHETIC_SPEC = """
const DEACTIVATED_ROUTES: Record<string, string> = {
  '/admin/system/x': 'system_admin_only — route entry flag',
  '/assistant': 'feature_flag: assistant — HARD_DISABLED',
}

const DEACTIVATED_ROUTES_SET = new Set(Object.keys(DEACTIVATED_ROUTES))
"""


def test_synthetic_map_parses_all_entries() -> None:
    parsed = _parse_deactivated_routes(_SYNTHETIC_SPEC)
    assert set(parsed) == {"/admin/system/x", "/assistant"}


def test_detection_reports_missing_system_admin_route() -> None:
    routes = {
        "/ok": {"name": "ok"},
        "/admin/system/y": {"name": "y", "system_admin_only": True},
    }
    groups: dict = {}
    deactivated = {"/assistant": "feature_flag: assistant"}
    missing = _missing_deactivations(routes, groups, deactivated, HARD_DISABLED_FLAGS)
    assert missing == ["/admin/system/y"]


def test_detection_reports_sidebar_system_admin_route() -> None:
    routes = {"/admin/housekeeping": {"name": "hk", "sidebar_group": "system"}}
    groups = {"system": {"system_admin_only": True}}
    missing = _missing_deactivations(routes, groups, {}, HARD_DISABLED_FLAGS)
    assert missing == ["/admin/housekeeping"]


def test_detection_reports_missing_hard_disabled_flag_route() -> None:
    """The exact FAR-2993 class: a HARD_DISABLED feature-flag route absent from the map."""
    routes = {
        "/settings/assistant": {"name": "a", "feature_flag": "assistant"},
        "/admin/notification-delivery": {"name": "n", "feature_flag": "webhook_notification_log"},
    }
    # 'assistant' is HARD_DISABLED; 'webhook_notification_log' is not.
    missing = _missing_deactivations(routes, {}, {}, HARD_DISABLED_FLAGS)
    assert missing == ["/settings/assistant"]


def test_detection_does_not_require_renderable_gated_routes() -> None:
    """Roles / permissions / entitlement / preview render for the sweep — not forced into the map."""
    routes = {
        "/admin/users": {"name": "u", "required_roles": ["admin"]},
        "/analytics": {"name": "a", "required_permissions": ["analytics.query"]},
        "/settings/teams": {"name": "t", "required_entitlement": "team"},
        "/risk-assessment": {"name": "r", "visibility": "private_preview"},
        "/admin/notification-delivery": {"name": "n", "feature_flag": "webhook_notification_log"},
    }
    missing = _missing_deactivations(routes, {}, {}, HARD_DISABLED_FLAGS)
    assert not missing


def test_detection_reports_deactivated_route_with_no_gate() -> None:
    """Reverse direction: an entry for an ungated route is an arbitrary skip."""
    routes = {"/pipelines": {"name": "pipelines"}}
    problems = _arbitrary_deactivations(routes, {}, {"/pipelines": "looks flaky"})
    assert problems == ["/pipelines (declares no gate — arbitrary skip)"]


def test_detection_reports_deactivated_entry_for_non_swept_route() -> None:
    routes = {"/oauth/authorize": {"name": "oauth"}}
    problems = _arbitrary_deactivations(routes, {}, {"/oauth/authorize": "whatever"})
    assert problems == ["/oauth/authorize (not a swept manifest route)"]
