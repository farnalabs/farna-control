"""Architecture test: the product map stays consistent with shipped routes.

``frontend/src/manifest.yaml`` is the single source of truth for the product
surface — every page, sidebar group and sidebar order, plus the breadcrumb /
parent / permission metadata that the frontend router, the ``/api/v1/manifest``
endpoint and Assistant's documentation indexer all read from it. Drift between the
map and the real frontend router silently does two opposite things: a page
that exists (e.g. a shipped view, system-admin pages) is invisible to the product
map, and a page the map advertises can be a dead redirect that no longer
renders.

This suite pins the invariants a healthy product map must keep:

- every route entry carries the core fields its consumers rely on
  (``name`` / ``breadcrumb`` / ``type`` / ``deprecated``);
- ``sidebar_group`` references resolve to a declared group;
- ``sidebar_order`` is unique among the visible (non-``detail_page``) items
  of a group, so the sidebar sort order is fully deterministic;
- every mapped route resolves to a rendered router page (not a redirect-only
  alias) and every non-auth router page has a map entry;
- every ``elements`` record carries ``testid`` / ``type``, is unique within
  its route, and its ``testid`` resolves to a real ``data-testid`` in the
  shipped frontend (ADR-008: no orphaned elements, every static testid exists
  in a template);
- the sidebar rendering config (``config/navigation.ts``) covers every
  sidebar-linked route — otherwise the nav falls back to a generic icon and
  a ``nav.<name>`` label key that no locale defines — and every referenced
  ``labelKey`` resolves in ``locales/en-US.js`` while every icon resolves in
  ``components/SvgIcon.vue``.
"""

from __future__ import annotations

import functools
import re
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import yaml

from tests.architecture._ci_gate_pins import gate_step_violations

try:
    # libyaml bindings: ~20x faster than the pure-Python SafeLoader on the
    # 128KB manifest these tests re-parse per assertion (the elements loop
    # alone parsed it once per route — ~60s of pure-Python scanning).
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # pragma: no cover - pure-Python PyYAML fallback
    from yaml import SafeLoader as _SafeLoader

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
MANIFEST_PATH = REPO_ROOT / "frontend" / "src" / "manifest.yaml"
ROUTER_PATH = REPO_ROOT / "frontend" / "src" / "router" / "index.ts"
NAVIGATION_PATH = REPO_ROOT / "frontend" / "src" / "config" / "navigation.ts"
LOCALE_PATH = REPO_ROOT / "frontend" / "src" / "locales" / "en-US.js"
SVG_ICON_PATH = REPO_ROOT / "frontend" / "src" / "components" / "SvgIcon.vue"

#: Shared nav parsing + invariant helpers — the SAME module the pre-commit / CI
#: gate ``scripts/run_validate_nav_config.py`` imports, so the gate and this
#: suite can never drift into enforcing different rules against navigation.ts
#: (the silent half of a two-parser drift is the looser reader returning an
#: empty problem set).
_nav_shared_loader = SourceFileLoader("nav_config_shared", str(REPO_ROOT / "scripts" / "nav_config_shared.py"))
_nav_shared = module_from_spec(spec_from_loader("nav_config_shared", _nav_shared_loader))
_nav_shared_loader.exec_module(_nav_shared)

# Auth / public / dev / error / refusal plumbing that is intentionally not part
# of the product map (no breadcrumb or sidebar surface a user navigates to).
# ``locked-route`` is the FAR-2664 refusal surface a below-tier deep link lands
# on: it renders, but it is not a capability of its own.
NON_PRODUCT_ROUTES = frozenset({"login", "org-login", "auth-callback", "not-found", "dev-metrics", "demo", "locked-route", "setup"})

#: The frontend router file defines every route at a ``path:`` key indented at
#: least six spaces (top-level records sit at six, NESTED children — e.g. the
#: Runners page's route-per-tab children, FAR-591 — sit deeper); everything
#: after the routes array (``scrollBehavior``, guards) is non-route and must
#: not be parsed. Route objects may be written one key per line or inline on a
#: single line (``{ path: ..., name: ..., component: ... }``), so a member key
#: starts either at line start or after a comma on the same line. A route is a
#: page when its block carries a ``component:`` and a pure alias when it only
#: carries a ``redirect:``.
_ROUTE_MEMBER_PREFIX = r"(?:^\s*(?:\{[ \t]*)?|,[ \t]*)"
_ROUTE_BLOCK_START = re.compile(r"^\s*(?:\{[ \t]*)?path: '[^']*'", re.MULTILINE)
_ROUTE_NAME = re.compile(_ROUTE_MEMBER_PREFIX + r"name: '([^']+)'", re.MULTILINE)
_HAS_COMPONENT = re.compile(_ROUTE_MEMBER_PREFIX + r"component:", re.MULTILINE)
_IS_REDIRECT = re.compile(_ROUTE_MEMBER_PREFIX + r"redirect:", re.MULTILINE)
_SPREAD_IMPORT = re.compile(r"import\s*\{\s*(\w+)\s*\}\s*from\s*'(\./[^']+)'")
_ROUTE_SPREAD = re.compile(r"^[ \t]*\.\.\.(\w+),?[ \t]*$", re.MULTILINE)

#: Shared static testid scanner — the SAME module ``scripts/pr_ready.py``
#: imports, so the product-map gate and the pre-PR checker cannot drift.
_testid_shared_loader = SourceFileLoader("testid_scanner_shared", str(REPO_ROOT / "scripts" / "testid_scanner.py"))
_testid_shared = module_from_spec(spec_from_loader("testid_scanner_shared", _testid_shared_loader))
_testid_shared_loader.exec_module(_testid_shared)

_TESTID_LITERAL = _testid_shared.TESTID_LITERAL
_static_testids_in_expression = _testid_shared.static_testids_in_expression
_static_testids_in_text = _testid_shared.static_testids_in_text
_DATA_TEST_ID_TYPO = _testid_shared.DATA_TEST_ID_TYPO


def _route_texts() -> list[str]:
    """Router route source plus every route array module spread into it."""
    text = ROUTER_PATH.read_text(encoding="utf-8")
    texts = [text.split("scrollBehavior", 1)[0]]
    spread_names = set(_ROUTE_SPREAD.findall(text))
    for identifier, relative in _SPREAD_IMPORT.findall(text):
        if identifier not in spread_names:
            continue
        module_path = (ROUTER_PATH.parent / relative).with_suffix(".ts")
        if not module_path.is_file():
            raise AssertionError(f"router spreads imported route array {identifier!r} from missing module {relative!r}")
        module_text = module_path.read_text(encoding="utf-8")
        texts.append("\n".join(f"    {line}" for line in module_text.splitlines()))
    return texts


def _named_routes() -> dict[str, dict[str, bool]]:
    """Map each router route name to whether it renders and/or redirects."""
    named: dict[str, dict[str, bool]] = {}
    for text in _route_texts():
        starts = list(_ROUTE_BLOCK_START.finditer(text))
        for index, match in enumerate(starts):
            end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
            block = text[match.start() : end]
            name_match = _ROUTE_NAME.search(block)
            if name_match is None:
                continue
            named[name_match.group(1)] = {
                "renders": _HAS_COMPONENT.search(block) is not None,
                "redirects": _IS_REDIRECT.search(block) is not None,
            }
    return named


def _load_manifest() -> dict:
    with MANIFEST_PATH.open() as handle:
        data = yaml.load(handle, Loader=_SafeLoader)
    if not isinstance(data, dict):
        raise AssertionError("manifest.yaml root must be a mapping")
    if not isinstance(data.get("routes"), dict):
        raise AssertionError("manifest.yaml must declare a 'routes' mapping")
    return data


def test_manifest_route_entries_have_core_fields():
    routes = _load_manifest()["routes"]
    incomplete: dict[str, list[str]] = {}
    for path, entry in routes.items():
        if not isinstance(entry, dict):
            incomplete[path] = ["<entry is not a mapping>"]
            continue
        missing = sorted({"name", "breadcrumb", "type", "deprecated"} - set(entry))
        if missing:
            incomplete[path] = missing
    assert not incomplete, "manifest routes missing core fields consumed by the router / sidebar / docs indexer:\n" + "\n".join(f"  {path} -> {fields}" for path, fields in sorted(incomplete.items()))


def test_sidebar_group_references_resolve():
    data = _load_manifest()
    groups = set(data.get("sidebar_groups", {}))
    dangling = _nav_shared.sidebar_group_references(data["routes"], groups)
    assert not dangling, "manifest routes reference undeclared sidebar_groups:\n" + "\n".join(f"  {path} -> {group}" for path, group in sorted(dangling))


def test_sidebar_order_unique_within_group():
    conflicts = _nav_shared.sidebar_order_conflicts(_load_manifest()["routes"])
    assert not conflicts, "duplicate sidebar_order within a group leaves the sort order ambiguous:\n" + "\n".join(f"  {group} order {order}: {first} and {second}" for group, order, first, second in conflicts)


def test_mapped_routes_exist_in_router():
    routes = _load_manifest()["routes"]
    router_names = set(_named_routes())
    missing = {path: entry["name"] for path, entry in routes.items() if isinstance(entry, dict) and entry.get("name") and entry["name"] not in router_names}
    assert not missing, "manifest routes with no corresponding frontend router route:\n" + "\n".join(f"  {path} -> {name}" for path, name in sorted(missing.items()))


def test_mapped_routes_render_a_page_not_a_redirect():
    named = _named_routes()
    routes = _load_manifest()["routes"]
    redirect_only = {path: entry["name"] for path, entry in routes.items() if isinstance(entry, dict) and entry.get("name") and entry["name"] in named and not named[entry["name"]]["renders"]}
    assert not redirect_only, "manifest advertises pages the router only redirects away from; drop the map entry or ship the page:\n" + "\n".join(f"  {path} -> {name}" for path, name in sorted(redirect_only.items()))


def test_route_names_are_unique_across_manifest():
    routes = _load_manifest()["routes"]
    seen: dict[str, str] = {}
    duplicated: list[str] = []
    for path, entry in routes.items():
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        name = entry["name"]
        if name in seen:
            duplicated.append(f"  {name}: {seen[name]} and {path}")
        else:
            seen[name] = path
    assert not duplicated, "duplicate route names corrupt the router's manifestByName lookup and breadcrumb hierarchy; each route must be uniquely named:\n" + "\n".join(duplicated)


def test_route_parent_hierarchy_is_acyclic_and_resolves():
    routes = _load_manifest()["routes"]
    invalid = []
    for path, entry in routes.items():
        if not isinstance(entry, dict):
            continue
        if not entry.get("parent"):
            continue
        parent = entry["parent"]
        if parent not in routes:
            invalid.append(f"{path} -> dangling parent {parent!r} (not a route path)")
            continue

        seen: set[str] = set()
        cursor: str | None = parent
        while cursor:
            if cursor in seen:
                invalid.append(f"{path} -> circular parent chain involving {cursor!r}")
                break
            seen.add(cursor)
            next_entry = routes[cursor]
            cursor = next_entry.get("parent") if isinstance(next_entry, dict) else None
    assert not invalid, "dangling or circular parent references break breadcrumbs and Assistant's page hierarchy:\n" + "\n".join(invalid)


def _load_elements() -> dict[str, list[dict]]:
    data = _load_manifest()
    elements = data.get("elements")
    assert isinstance(elements, dict), "manifest.yaml must declare an 'elements' mapping"
    return elements


def _static_testids_in_frontend() -> frozenset[str]:
    """Every static testid literal shipped anywhere in the frontend."""
    src = set()
    for path in (REPO_ROOT / "frontend" / "src").rglob("*"):
        if path.suffix not in {".vue", ".ts", ".js"}:
            continue
        try:
            src.update(_static_testids_in_text(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return frozenset(src)


def test_static_testid_scanner_recognises_prop_forms():
    """Positive control: each accepted testid-prop shape is collected."""
    cases = {
        '<Pagination prev-testid="runs-list-prev-page" />': "runs-list-prev-page",
        "<Thing x-test-id='thing-x' />": "thing-x",
        '<Thing test-id="thing-x" />': "thing-x",
        "<Thing testid='thing-y' />": "thing-y",
        """<Thing :test-id="'thing-x'" />""": "thing-x",
        """<Thing :testid="'thing-y'" />""": "thing-y",
        """<Pagination :prev-testid="'runs-list-prev-page'" />""": "runs-list-prev-page",
        """<Pagination :prev-testid='"runs-list-prev-page"' />""": "runs-list-prev-page",
        '<Pagination :prev-testid="`runs-list-prev-page`" />': "runs-list-prev-page",
        """<Thing :row-testid="isOpen ? 'row-open' : 'row-closed'" />""": {"row-open", "row-closed"},
    }
    for source, expected in cases.items():
        collected = _static_testids_in_text(source)
        wanted = {expected} if isinstance(expected, str) else expected
        assert wanted <= collected, f"expected {sorted(wanted)} from {source!r}, got {sorted(collected)}"


def test_static_testid_scanner_ignores_computed_values():
    """Negative control: a computed testid is never collected as a literal."""
    cases = (
        """<Pagination :prev-testid="computedTestid" />""",
        '<Pagination :prev-testid="`page-${n}`" />',
        """<Pagination :prev-testid="'a' + suffix" />""",
        """<Thing :row-testid="isOpen ? 'row-open' : dynamic" />""",
        """<Thing :testid="computedTestid" />""",
        """<Thing :test-id="'a' + suffix" />""",
    )
    for source in cases:
        assert not _static_testids_in_text(source), f"computed value wrongly collected from {source!r}"


def test_element_entries_have_core_fields():
    elements = _load_elements()
    for path, items in elements.items():
        assert path in _load_manifest()["routes"], f"elements map an unregistered route: {path}"
        assert isinstance(items, list), f"elements for {path} must be a list"
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise AssertionError(f"elements[{path}][{index}] is not a mapping")
            missing = sorted({"testid", "type"} - set(item))
            assert not missing, f"elements[{path}][{index}] missing required fields: {missing}"


def test_element_testids_unique_within_route():
    elements = _load_elements()
    for path, items in elements.items():
        seen: dict[str, int] = {}
        for index, item in enumerate(items):
            testid = item.get("testid")
            if testid is None:
                continue
            if testid in seen:
                raise AssertionError(f"duplicate element testid {testid!r} in {path} (entries {seen[testid]} and {index})")
            seen[testid] = index


def test_element_testids_exist_in_frontend():
    elements = _load_elements()
    live = _static_testids_in_frontend()
    dangling = {testid: path for path, items in elements.items() for item in items if (testid := item.get("testid")) not in live}
    assert not dangling, "elements reference data-testids that do not exist in the frontend:\n" + "\n".join(f"  {path} -> {testid}" for testid, path in sorted(dangling.items()))


def test_no_data_test_id_typo_in_frontend():
    """No frontend source uses the ``data-test-id`` typo instead of ``data-testid``.

    The element inventory (``_TESTID_LITERAL``), ``test_element_testids_exist_in_frontend``
    and Playwright's ``getByTestId`` all key on the exact ``data-testid``
    attribute. A ``data-test-id`` control renders a different attribute, so it
    is silently invisible to the product map and to the e2e suite — the guard
    that is supposed to catch an unregistered testid never sees it. Fail closed
    on the typo so a shipped control cannot regress into the blind spot (the
    2026-10-05 walk normalised the ``CheckEditorView`` policy-gate surface and
    three ``PageHeader`` titles back to ``data-testid``).
    """
    src = REPO_ROOT / "frontend" / "src"
    offenders: dict[str, list[int]] = {}
    for path in src.rglob("*"):
        if path.suffix not in {".vue", ".ts", ".js"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = [index for index, line in enumerate(text.splitlines(), start=1) if _DATA_TEST_ID_TYPO.search(line)]
        if lines:
            offenders[path.relative_to(REPO_ROOT).as_posix()] = lines
    assert not offenders, "frontend source uses the 'data-test-id' typo instead of 'data-testid' (invisible to the product map element guard and Playwright getByTestId):\n" + "\n".join(f"  {path}: lines {', '.join(map(str, lines))}" for path, lines in sorted(offenders.items()))


def test_mapped_route_elements_cover_owning_view_testids():
    """Every static ``data-testid`` in a route's owning view is documented.

    The manifest is the single source of truth for the product surface, and
    Assistant's ``search_documentation`` tool builds its page inventory from it
    (ADR 008). ``test_element_testids_exist_in_frontend`` only guards the
    manifest -> frontend direction (documented elements must ship); this test
    guards the reverse direction for whole-page views so a newly shipped
    panel/control does not silently stay invisible to the product map.

    It is intentionally scoped to whole-page view components that own their
    testids end to end (no shared/imported controls), keeping the assertion
    deterministic and free of shared-component noise.

    The list covers every manifest route rendered by a single whole-page view
    component: each view's static ``data-testid`` literals must be registered
    in the product map ``elements`` inventory, or the surface it ships stays
    invisible to Assistant's docs indexer and to ``/api/v1/manifest``.

    Routes that compose a page from a layout plus route-per-tab (or per-tab
    leaf) components — e.g. the FAR-591 D5 Runners page — map to a tuple of
    owning views so every static testid of the tab surface is registered, not
    just the layout's. The status strip of the Runners page
    (``components/runners/RunnerStatusStrip.vue``) renders on both tabs and is
    part of each tab's page surface, so it is listed with both.

    A detail page that renders shared components owns those components' static
    testids too, so they are listed alongside the page view — e.g. the run
    detail page (``/runs/:id``, ``RunDetailView.vue``) surfaces
    ``shared/JsonViewer.vue``, ``shared/ErrorAlert.vue`` and
    ``hitl/HitlReviewCard.vue``, whose shipped testids are part of its surface.
    Components that render children own those children's testids as well —
    ``hitl/HitlReviewCard.vue`` embeds ``HitlBriefing.vue``, so its briefing
    surface is part of every route that renders the gate card.

    Every whole-page view that gates its content behind the plan entitlement
    surface (``components/FeatureGate.vue``, which embeds ``LockIcon.vue``)
    owns the gate's only static testid — ``lock-icon`` — just like the FilterBar
    search surface. The gate wraps the page content, so a newly shipped control
    on the entitlement card would otherwise stay invisible to Assistant's docs
    indexer and to ``/api/v1/manifest`` on every gated route. The gate's own
    markers (``feature-gate`` / ``feature-gate-disabled`` / ``feature-gate-lock``
    / ``feature-gate-title``) are per-instance: they carry a ``useId()`` suffix
    (FAR-2714 / FAR-2719) so several gates on one page never collide, which makes
    them dynamic testids. They are therefore deliberately NOT registered as
    static manifest elements, and a route listing ``FeatureGate.vue`` only
    contributes the embedded ``lock-icon``.

    A page header with an action slot owns the ``PageHeader`` right-slot
    surface: the shared ``components/shared/PageHeader.vue`` strips only render
    its static ``page-header-right`` testid when the owning view passes a
    ``#right`` slot, so those routes list the component alongside the page view
    and register ``page-header-right`` in their elements inventory.

    A page whose ``FilterBar`` receives a ``search`` prop owns the search-bar
    surface too: ``components/shared/FilterBar.vue`` only ships its static
    ``filter-bar-search`` / ``filter-bar-search-wrapper`` testids when ``search``
    is configured, so those routes list the component and register the search
    surface in their elements inventory.

    A page that renders the shared ``components/shared/JsonViewer.vue``
    (an expanded audit payload, a system-config entry value, a feedback
    correction proposal, a run-output diff leg, or a raw inferred schema) owns
    no static testids: the whole viewer surface — the root, the toolbar
    (copy / expand-all / collapse-all) and the long-string toggle controls
    (expand / collapse / truncated / expanded) — carries a ``useId()`` suffix
    (FAR-2714 / FAR-2719 / FAR-2724) so several viewers on one page never
    collide. Those are dynamic testids and are deliberately not registered as
    static manifest elements, so listing the component on a route contributes
    nothing to its elements inventory. Likewise ``/assistant`` embeds
    ``components/analytics/AnalyticsChart.vue``
    through ``AssistantChat.vue`` for analytics-chart turns, so the chart surface
    (``analytics-chart`` / ``analytics-chart-canvas`` / ``analytics-chart-empty``)
    is registered on the route.

    A page whose ``ErrorAlert`` receives a dismiss (``on-dismiss`` plus a
    ``dismissLabel`` — the shared ``components/shared/ErrorAlert.vue`` only
    ships ``error-alert-dismiss`` when both are configured) owns the dismiss
    surface: the hitl-review claim-failure banner (``/settings/hitl-review``)
    passes both, and the org product-analytics error strip surfaces it through
    ``components/product-analytics/ProductAnalyticsSettings.vue`` ->
    ``components/product-analytics/ProductAnalyticsError.vue``
    (``/admin/org``), so those routes list the components and register
    ``error-alert-dismiss`` in their elements inventory.

    SHELL-LEVEL COMPONENTS (design statement, not an exemption). A component
    mounted by the authenticated shell (``components/AppLayout.vue``) rather
    than by a route renders on every authenticated route. Its testids are
    registered ONCE, on the route where the surface is actionable — the licence
    renewal notice (``components/licence/LicenceRenewalNotice.vue``, FAR-2075)
    on ``/settings/license``, the first-run wizard modal and spotlight overlay on
    ``/`` — exactly as the shell itself is not listed as an owning view of
    every route. The assertions below remain unchanged: a registered element
    must still render on the route it is registered for.
    """
    elements = _load_elements()
    for route, view_rel in OWNED_PAGES.items():
        view_rels = view_rel if isinstance(view_rel, (tuple, list)) else (view_rel,)
        documented = {item.get("testid") for item in elements.get(route, [])}
        missing = sorted({testid for view_rel in view_rels for testid in (t for match in _TESTID_LITERAL.findall((REPO_ROOT / view_rel).read_text(encoding="utf-8")) for t in match if t)} - documented)
        assert not missing, f"static data-testids in {', '.join(view_rels)} are missing from the product map elements for {route} (invisible to Assistant's docs indexer / /api/v1/manifest):\n" + "\n".join(f"  {t}" for t in missing)


OWNED_PAGES = {
    "/": (
        "frontend/src/views/DashboardView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/onboarding/SpotlightOverlay.vue",
        "frontend/src/components/onboarding/FirstRunWizardModal.vue",
        "frontend/src/components/onboarding/FirstRunWizardGoalStep.vue",
        "frontend/src/components/onboarding/FirstRunWizardActionScreen.vue",
        "frontend/src/components/onboarding/ReferenceStackWizard.vue",
        "frontend/src/components/onboarding/OnboardingModelStep.vue",
        "frontend/src/components/onboarding/OnboardingSourceStep.vue",
        "frontend/src/components/onboarding/SourceForgeConnection.vue",
        "frontend/src/components/onboarding/SourceForgeScopeSummary.vue",
        "frontend/src/components/onboarding/SourceForgeConnectForm.vue",
        "frontend/src/components/onboarding/SourceForgeConnectionFeedback.vue",
        "frontend/src/components/onboarding/SourceForgeTargetPicker.vue",
        "frontend/src/components/onboarding/SourceForgeTargetManualForm.vue",
        "frontend/src/components/onboarding/SourceLocalWorkspace.vue",
        "frontend/src/components/runners/WorkspaceFolderSelector.vue",
        "frontend/src/components/onboarding/RunnerSelectionStep.vue",
        "frontend/src/components/onboarding/FirstRunWizardResultScreen.vue",
        "frontend/src/components/onboarding/OnboardingOutcomeResult.vue",
        "frontend/src/components/onboarding/OnboardingChangeFacts.vue",
        "frontend/src/components/onboarding/OnboardingNextSteps.vue",
        "frontend/src/components/runs/RunFieldProvenance.vue",
        "frontend/src/components/onboarding/RunnerPrerequisiteGate.vue",
        "frontend/src/components/runs/RunBindingSnapshot.vue",
        "frontend/src/components/DashboardNotificationsPanel.vue",
        "frontend/src/components/dashboard/DashboardSystemOverview.vue",
    ),
    "/accept-invite": "frontend/src/views/AcceptInviteView.vue",
    "/oauth/authorize": "frontend/src/views/OAuthConsentView.vue",
    "/evidence": "frontend/src/views/EvidenceView.vue",
    "/governance": (
        "frontend/src/views/GovernanceStackView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/workspace-rules": "frontend/src/views/WorkspaceRulesView.vue",
    "/workspaces": (
        "frontend/src/views/WorkspacesView.vue",
        "frontend/src/components/workspaces/WorkspaceFormDialog.vue",
        "frontend/src/components/workspaces/WorkspaceDeleteDialog.vue",
        "frontend/src/components/shared/PageHeader.vue",
    ),
    "/system-maps": (
        "frontend/src/views/SystemMapsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
    ),
    "/system-maps/:id": (
        "frontend/src/views/SystemMapDetailView.vue",
        "frontend/src/components/system-maps/SystemMapGraphEditor.vue",
        "frontend/src/components/system-maps/SystemMapHeaderBar.vue",
        "frontend/src/components/system-maps/SystemMapRevisionSidebar.vue",
        "frontend/src/components/system-maps/SystemMapDiscoveryPanel.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
    ),
    "/risk-assessment": (
        "frontend/src/views/RiskAssessmentView.vue",
        "frontend/src/components/risk-assessment/RiskAssessmentFacets.vue",
        "frontend/src/components/risk-assessment/RiskAssessmentSummaryCard.vue",
        "frontend/src/components/risk-assessment/RiskAssessmentTable.vue",
        "frontend/src/components/risk-assessment/ActionBadge.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
        "frontend/src/components/shared/EmptyState.vue",
        "frontend/src/components/ui/data-table/DataTable.vue",
    ),
    "/determination": (
        "frontend/src/views/DeterminationView.vue",
        "frontend/src/components/determination/DeterminationScanPanel.vue",
        "frontend/src/components/determination/DeterminationProposalPanel.vue",
        "frontend/src/components/determination/DeterminationReviewPanel.vue",
        "frontend/src/components/determination/DeterminationEvidenceRefs.vue",
        "frontend/src/components/determination/DeterminationEvidencePanel.vue",
        "frontend/src/components/determination/DeterminationProvenanceTrail.vue",
        "frontend/src/components/determination/DeterminationComparisonPanel.vue",
        "frontend/src/components/determination/DeterminationComparisonProvenance.vue",
        "frontend/src/components/determination/DeterminationRerunPanel.vue",
        "frontend/src/components/determination/DeterminationRerunAttempt.vue",
        "frontend/src/components/determination/DeterminationRerunSourceSummary.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
    ),
    "/admin/air-gap": "frontend/src/views/AdminAirGapView.vue",
    "/admin/update-check": "frontend/src/views/AdminUpdateCheckView.vue",
    "/admin/audit": (
        "frontend/src/views/AdminAuditView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/JsonViewer.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/connectors": (
        "frontend/src/views/AdminConnectorsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/costs": (
        "frontend/src/views/AdminCostBreakdownView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/costs/controls": (
        "frontend/src/views/AdminCostControlsView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/costs/components": (
        "frontend/src/views/CostComponentsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/costs/limits": (
        "frontend/src/views/AdminSpendLimitsView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/evidence-redaction": (
        "frontend/src/views/AdminEvidenceRedactionView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
    ),
    "/admin/compliance/evidence-index": ("frontend/src/views/ComplianceEvidenceIndexView.vue",),
    "/admin/errors": (
        "frontend/src/views/AdminErrorsView.vue",
        "frontend/src/components/shared/FilterBar.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/errors/:id": (
        "frontend/src/views/AdminErrorDetailView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/JsonViewer.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/system/orgs": (
        "frontend/src/views/AdminSystemOrgsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/admin/orgs/OrgCreateDialog.vue",
        "frontend/src/components/admin/orgs/OrgRenameDialog.vue",
        "frontend/src/components/admin/orgs/OrgDeleteDialog.vue",
        "frontend/src/components/admin/orgs/OrgMembersPanel.vue",
        "frontend/src/components/admin/orgs/OrgAddMemberDialog.vue",
    ),
    "/admin/features": ("frontend/src/views/AdminFeaturesView.vue",),
    "/settings/features": ("frontend/src/views/PersonalFeaturesView.vue",),
    "/admin/housekeeping": (
        "frontend/src/views/AdminHousekeepingView.vue",
        "frontend/src/components/DbCapacityBanner.vue",
        "frontend/src/components/shared/PageHeader.vue",
    ),
    "/admin/notification-delivery": (
        "frontend/src/views/AdminNotificationDeliveryLogView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/assistant": (
        "frontend/src/views/AdminAssistantView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/runners/profiles": (
        "frontend/src/views/AdminRunnersView.vue",
        "frontend/src/views/runners/RunnersProfilesTab.vue",
        "frontend/src/components/runners/RunnerStatusStrip.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/runners/concurrency": (
        "frontend/src/views/AdminRunnersView.vue",
        "frontend/src/views/runners/RunnersConcurrencyTab.vue",
        "frontend/src/components/runners/RunnerStatusStrip.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/runners/profiles/new": (
        "frontend/src/views/environment-profiles/EnvironmentProfileForm.vue",
        "frontend/src/components/runners/WorkspaceFolderSelector.vue",
    ),
    "/admin/runners/profiles/:id/edit": (
        "frontend/src/views/environment-profiles/EnvironmentProfileForm.vue",
        "frontend/src/components/runners/WorkspaceFolderSelector.vue",
    ),
    "/admin/run-retention": (
        "frontend/src/views/AdminRunRetentionView.vue",
        "frontend/src/components/DbCapacityBanner.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/system/config": (
        "frontend/src/views/AdminSystemConfigView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/JsonViewer.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/users": (
        "frontend/src/views/AdminUsersView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/node-categories": (
        "frontend/src/views/AdminNodeCategoriesView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/org": (
        "frontend/src/views/AdminOrgSettingsView.vue",
        "frontend/src/components/product-analytics/ProductAnalyticsSettings.vue",
        "frontend/src/components/product-analytics/ProductAnalyticsError.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/plugins": (
        "frontend/src/views/AdminPluginsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/trigger-events": "frontend/src/views/SettingsTriggerEventLogView.vue",
    "/library/collections/:id": (
        "frontend/src/views/CollectionDetailView.vue",
        # FAR-2973: the same tier -> backend control the install step uses.
        "frontend/src/components/library/TierBackendMappingFields.vue",
    ),
    "/library/:id/create-pipeline": "frontend/src/views/LibraryPipelineWizard.vue",
    "/composites/:id/editor": (
        "frontend/src/views/pipeline/CompositeEditorView.vue",
        "frontend/src/components/pipeline/NodeRunnerSection.vue",
    ),
    "/pipelines/:id/editor": (
        "frontend/src/views/PipelineEditorView.vue",
        "frontend/src/components/pipeline/PipelineEnvironmentProfileControl.vue",
        "frontend/src/components/pipeline/PipelineLostRunPolicyControl.vue",
        "frontend/src/components/pipeline/PipelineQueuePriorityControl.vue",
        "frontend/src/components/pipeline/NodeRunnerSection.vue",
        "frontend/src/components/pipeline/NodeAgentVersionSection.vue",
        "frontend/src/components/pipeline/PipelineSnapshotTimeline.vue",
        "frontend/src/components/pipeline/PipelineNodeBadges.vue",
        "frontend/src/components/pipeline/SandboxCommandsEditor.vue",
        "frontend/src/components/pipeline/SnapshotLockCard.vue",
        "frontend/src/components/pipelines/FolderListError.vue",
    ),
    "/runs": (
        "frontend/src/views/RunsListView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/FilterBar.vue",
    ),
    "/agents/:id/version": "frontend/src/views/AgentVersionView.vue",
    "/runs/:id/activity": (
        "frontend/src/views/RunAgentActivityView.vue",
        "frontend/src/components/runs/AgentActivityRecord.vue",
    ),
    "/runs/:id": (
        "frontend/src/views/RunDetailView.vue",
        "frontend/src/components/runs/RunAttemptHistory.vue",
        "frontend/src/components/runs/RunLostRunHistoryCard.vue",
        "frontend/src/components/runs/RunCapabilityDeltas.vue",
        "frontend/src/components/runs/RunDetectionOnlyOutputs.vue",
        "frontend/src/components/runs/RunTimestamps.vue",
        "frontend/src/components/runs/RunFieldProvenance.vue",
        "frontend/src/components/runs/RunAgentProvenance.vue",
        "frontend/src/components/runs/RunNotProven.vue",
        "frontend/src/components/runs/RunBindingSnapshot.vue",
        "frontend/src/components/runs/RunTraceRefsBlock.vue",
        "frontend/src/components/runs/ForgeEnforcementNotice.vue",
        "frontend/src/components/shared/JsonViewer.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
        "frontend/src/components/hitl/HitlReviewCard.vue",
        "frontend/src/components/HitlBriefing.vue",
    ),
    "/settings/notifications": "frontend/src/views/SettingsNotificationsView.vue",
    "/settings/email": (
        "frontend/src/views/SettingsEmailView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/error-forwarders": (
        "frontend/src/views/SettingsErrorForwardersView.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/monitoring": (
        "frontend/src/views/SettingsMonitorConfigView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/hitl-review": (
        "frontend/src/views/SettingsHitlReviewView.vue",
        "frontend/src/components/shared/FilterBar.vue",
        "frontend/src/components/shared/ErrorAlert.vue",
        "frontend/src/components/hitl/HitlReviewCard.vue",
        "frontend/src/components/HitlBriefing.vue",
    ),
    "/settings/guardrails": (
        "frontend/src/views/SettingsGuardrailsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
    ),
    "/settings/mcp": (
        "frontend/src/views/SettingsMcpView.vue",
        "frontend/src/components/settings/McpOauthClientsCard.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/observability": (
        "frontend/src/views/SettingsObservabilityView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/sso": (
        "frontend/src/views/SettingsSsoView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/SsoProviderForm.vue",
        "frontend/src/components/shared/JsonViewer.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/teams": (
        "frontend/src/views/SettingsTeamsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/triggers": (
        "frontend/src/views/SettingsTriggersView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/rate-limits": (
        "frontend/src/views/SettingsRateLimitsView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/settings/runtime-config": (
        "frontend/src/views/SettingsRuntimeConfigView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    # FAR-2075: LicenceRenewalNotice is mounted by the AUTHENTICATED SHELL
    # (components/AppLayout.vue), so it renders on every authenticated route,
    # not only here. It is registered once, on the licence route, because that
    # is where the administrator acts on the warning and where Assistant's
    # index should point — the same convention as `/` listing the
    # shell-rendered FirstRunWizardModal and SpotlightOverlay above. Deliberately
    # NOT repeated on every route: the element inventory describes what a route
    # shows, and duplicating one shell surface across every route would
    # misdescribe it as route-owned.
    "/settings/license": (
        "frontend/src/views/SettingsLicenseView.vue",
        "frontend/src/components/licence/LicenceRenewalNotice.vue",
    ),
    "/settings/assistant": (
        "frontend/src/views/UserAssistantSkillsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
    ),
    "/admin/model-backends": (
        "frontend/src/views/AdminModelBackendsView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/my-profile": (
        "frontend/src/views/MyProfileView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/admin/parameter-schemas": (
        "frontend/src/views/ParameterSchemasView.vue",
        "frontend/src/components/shared/PageHeader.vue",
    ),
    "/admin/product-analytics": (
        "frontend/src/views/AdminProductAnalyticsView.vue",
        "frontend/src/components/product-analytics/ProductAnalyticsConsentPrompt.vue",
    ),
    "/library": (
        "frontend/src/views/LibraryView.vue",
        "frontend/src/components/library/LibraryPrimitiveCard.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/FilterBar.vue",
    ),
    "/library/collections/new": "frontend/src/views/CollectionCreateView.vue",
    "/lifecycle-maps/:id": (
        "frontend/src/views/lifecycle-map/LifecycleMapView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/lifecycle-map/LifecycleMapRenderer.vue",
    ),
    "/lifecycle-maps/:id/editor": "frontend/src/views/lifecycle-map/LifecycleMapEditorView.vue",
    "/pipelines": (
        "frontend/src/views/PipelineListView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/FilterBar.vue",
        "frontend/src/components/pipelines/FolderTree.vue",
        "frontend/src/components/pipelines/FolderListError.vue",
    ),
    "/assistant": (
        "frontend/src/views/AssistantOnlyView.vue",
        "frontend/src/components/assistant/AssistantChat.vue",
        "frontend/src/components/analytics/AnalyticsChart.vue",
    ),
    "/schemas": (
        "frontend/src/views/SchemaListView.vue",
        "frontend/src/components/pipelines/FolderTree.vue",
        "frontend/src/components/pipelines/FolderListError.vue",
    ),
    "/analytics": "frontend/src/views/AnalyticsView.vue",
    "/checks": (
        "frontend/src/views/ChecksListView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/checks/editor": (
        "frontend/src/views/CheckEditorView.vue",
        "frontend/src/components/check/DecisionModelBackingFields.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/checks/proposals": (
        "frontend/src/views/CheckProposalsQueueView.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/feedback/inbox": (
        "frontend/src/views/FeedbackInboxView.vue",
        "frontend/src/components/shared/JsonViewer.vue",
    ),
    "/lifecycle-maps": (
        "frontend/src/views/lifecycle-map/LifecycleMapList.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/FilterBar.vue",
    ),
    "/notifications": "frontend/src/views/NotificationsPage.vue",
    "/pipelines/copy": (
        "frontend/src/views/CopyPipelineWizard.vue",
        "frontend/src/components/shared/FilterBar.vue",
    ),
    "/agents": (
        "frontend/src/views/agents/AgentsListView.vue",
        "frontend/src/components/agents/AgentsPageHeader.vue",
    ),
    "/agents/snippets": (
        "frontend/src/views/agents/AgentSnippetsView.vue",
        "frontend/src/components/agents/AgentsPageHeader.vue",
    ),
    "/agents/catalogue": "frontend/src/views/AgentCatalogueView.vue",
    "/agents/:id": (
        "frontend/src/views/agents/AgentDetailView.vue",
        "frontend/src/components/agents/AgentInheritanceSummary.vue",
        "frontend/src/components/agents/AgentResolvedPreview.vue",
    ),
    "/agents/:id/versions": (
        "frontend/src/views/agents/AgentVersionsView.vue",
        "frontend/src/components/agents/AgentVersionCompare.vue",
    ),
    # FAR-2901: one form view serves the agent create and edit routes.
    "/agents/new": (
        "frontend/src/views/AgentEditorView.vue",
        "frontend/src/components/agents/AgentInheritanceSummary.vue",
        "frontend/src/components/agents/AgentResolvedPreview.vue",
        "frontend/src/components/agents/AgentSnippetEditor.vue",
        "frontend/src/components/agents/AgentFileEditor.vue",
        "frontend/src/components/agents/AgentMcpEditor.vue",
        "frontend/src/components/agents/AgentSecretEditor.vue",
        "frontend/src/components/agents/AgentPermissionsEditor.vue",
    ),
    "/agents/:id/edit": (
        "frontend/src/views/AgentEditorView.vue",
        "frontend/src/components/agents/AgentInheritanceSummary.vue",
        "frontend/src/components/agents/AgentResolvedPreview.vue",
        "frontend/src/components/agents/AgentSnippetEditor.vue",
        "frontend/src/components/agents/AgentFileEditor.vue",
        "frontend/src/components/agents/AgentMcpEditor.vue",
        "frontend/src/components/agents/AgentSecretEditor.vue",
        "frontend/src/components/agents/AgentPermissionsEditor.vue",
    ),
    "/runs/diff": (
        "frontend/src/views/AgentOutputDiffView.vue",
        "frontend/src/components/shared/JsonViewer.vue",
    ),
    "/schemas/editor/:id": (
        "frontend/src/views/SchemaEditorView.vue",
        "frontend/src/components/shared/PageHeader.vue",
        "frontend/src/components/shared/FilterBar.vue",
        "frontend/src/components/FeatureGate.vue",
        "frontend/src/components/LockIcon.vue",
    ),
    "/schemas/infer": (
        "frontend/src/views/SchemaInferenceView.vue",
        "frontend/src/components/shared/JsonViewer.vue",
    ),
    "/setup/model-backend/:id": "frontend/src/views/setup/ModelBackendSetupView.vue",
    "/variants/compare": (
        "frontend/src/views/VariantCompareView.vue",
        "frontend/src/components/shared/JsonViewer.vue",
    ),
    "/variants/compare/:batchId": (
        "frontend/src/views/VariantBatchCompareView.vue",
        "frontend/src/components/shared/JsonViewer.vue",
    ),
}


@functools.cache
def _route_closure(route: str) -> frozenset[Path]:
    """The owning views of ``route`` plus every ``.vue`` they import transitively.

    A route's product surface is not just its whole-page view: shared components
    (``PageHeader``, ``FilterBar``, ``FeatureGate``/``LockIcon``, ``JsonViewer``,
    ``ErrorAlert``, per-tab leaves) render on the page and their static testids
    belong to it. This closure is what ``test_registered_elements_render_on_their_route``
    scans, mirroring exactly the components ``OWNED_PAGES`` pins for the reverse
    testid-coverage guard.
    """
    seen: set[Path] = set()
    owned = OWNED_PAGES[route]
    owned_files = owned if isinstance(owned, (tuple, list)) else (owned,)
    stack = [REPO_ROOT / rel for rel in owned_files]
    while stack:
        path = stack.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for module in re.findall(r"from\s+['\"]([^'\"]+\.vue)['\"]", text):
            if module.startswith("@/"):
                candidate = REPO_ROOT / "frontend" / "src" / module[2:]
            elif module.startswith(("./", "../")):
                candidate = (path.parent / module).resolve()
            else:
                continue
            if candidate.is_file():
                stack.append(candidate)
    return frozenset(seen)


def test_registered_elements_render_on_their_route():
    """No registered element is a phantom on its own route.

    ``test_element_testids_exist_in_frontend`` proves a documented testid exists
    SOMEWHERE in the frontend and ``test_mapped_route_elements_cover_owning_view_testids``
    proves the owning views' testids are registered -- but neither guards the
    "wrong route" drift direction: a testid registered on a route whose owning-view
    closure never renders it makes the product map advertise a surface the page
    never ships, so Assistant's ``search_documentation`` indexer and ``/api/v1/manifest``
    point a reader at a `data-testid` that can never match. The 2026-09-13 walk found
    exactly that on ``/admin/my-profile``: ``force-change-password-sign-out`` was
    documented there while its only render site is the app-level forced-password-gate
    (``frontend/src/views/ForceChangePasswordView.vue`` mounted by ``App.vue``), not the
    profile page, which never shipped the button.

    Each registered testid must appear as a quoted literal somewhere in the route's
    owning-view closure text. A quoted-literal match (rather than the static form
    matcher only) deliberately covers dynamic ``:data-testid`` bindings whose branch
    values are still literal strings shipped in the template -- e.g.
    ``admin-users-copy-password`` / ``admin-users-invite-copy-url`` under
    ``credentialKind === 'invite' ? ... : ...`` -- so those legitimately dynamic
    surfaces stay findable instead of being flagged.
    """
    elements = _load_elements()
    missing: dict[str, list[str]] = {}
    for route in sorted(OWNED_PAGES):
        closure_text = "".join(p.read_text(encoding="utf-8") for p in _route_closure(route))
        for item in elements.get(route, []):
            testid = item.get("testid")
            if testid is None:
                continue
            if not re.search(rf"['\"`]{re.escape(testid)}['\"`]", closure_text):
                missing.setdefault(route, []).append(testid)
    assert not missing, "registered elements that never render on their route (the product map advertises a surface the page does not ship; drop or re-home the element):\n" + "\n".join(f"  {route} -> {', '.join(testids)}" for route, testids in sorted(missing.items()))


def test_every_mapped_route_owns_a_component_closure():
    """Every mapped product route is in ``OWNED_PAGES`` (or a documented alias).

    ``test_mapped_route_elements_cover_owning_view_testids`` and
    ``test_registered_elements_render_on_their_route`` both iterate
    ``OWNED_PAGES``, so a route missing from that map is silently exempt from
    BOTH halves of the element guard: its shipped controls need not be
    documented, and its documented controls need not render. ``/governance``
    shipped exactly that way - a whole page (and its seven-level surface) with
    no element inventory and no reverse-coverage guard.

    A deprecated compatibility URL that mounts a component already owned by
    another route is an alias, not a second surface; it is recorded in
    ``_ROUTE_ALIAS_OWNERS`` and inherits the owner's coverage instead of
    duplicating the inventory.
    """
    owned = set(OWNED_PAGES)
    aliases = set(_ROUTE_ALIAS_OWNERS)
    uncovered = sorted(path for path in _load_manifest()["routes"] if path not in owned and path not in aliases)
    assert not uncovered, "mapped product routes with no OWNED_PAGES entry (exempt from both element-coverage guards - register the owning view(s), or record a documented alias):\n" + "\n".join(f"  {path}" for path in uncovered)
    stale_aliases = sorted(alias for alias, owner in _ROUTE_ALIAS_OWNERS.items() if owner not in owned)
    assert not stale_aliases, "aliases point at routes that are themselves unowned:\n" + "\n".join(f"  {alias} -> {_ROUTE_ALIAS_OWNERS[alias]}" for alias in stale_aliases)


#: Deprecated compatibility URLs that render a component already owned by the
#: route named in the value. They are not separate surfaces, so they inherit the
#: owner's element inventory rather than duplicating it.
_ROUTE_ALIAS_OWNERS: dict[str, str] = {
    "/admin/evidence": "/admin/compliance/evidence-index",
}


def test_every_non_auth_router_route_is_mapped():
    named = _named_routes()
    manifest_names = {entry["name"] for entry in _load_manifest()["routes"].values() if isinstance(entry, dict) and entry.get("name")}
    uncovered = sorted(name for name, info in named.items() if name not in manifest_names and name not in NON_PRODUCT_ROUTES and info["renders"])
    assert not uncovered, "frontend router pages with no product-map entry:\n" + "\n".join(f"  {name}" for name in uncovered) + "\nAdd each page to frontend/src/manifest.yaml or to NON_PRODUCT_ROUTES if it is auth/public/dev-only."


# ---------------------------------------------------------------------------
# Navigation sidebar config stays aligned with the product map.
#
# ``config/navigation.ts`` drives the sidebar entirely from the manifest: each
# sidebar-linked route resolves an icon + ``labelKey`` through ``routeConfigMap``.
# A route missing from that map falls back to a generic icon and a
# ``nav.<name>`` label key that no locale defines — the sidebar then renders
# the literal "nav.<name>" string. Every icon must also resolve in
# ``components/SvgIcon.vue``'s ``iconMap`` (unknown names render a generic
# placeholder with a console warning).
# ---------------------------------------------------------------------------


def _route_config_entries() -> dict[str, tuple[str, str]]:
    """Map sidebar route name -> (icon, labelKey) from ``navigation.ts``."""
    return _nav_shared.route_config_entries(NAVIGATION_PATH.read_text(encoding="utf-8"))


def _svg_icon_map_keys() -> frozenset[str]:
    text = SVG_ICON_PATH.read_text(encoding="utf-8")
    body = text.split("const iconMap: Record<string, unknown> = {", 1)[1].split("};", 1)[0]
    keys = set(re.findall(r"^\s{2}([A-Za-z0-9]+)(?::[^,\n]*)?,\s*$", body, re.MULTILINE))
    return frozenset(keys)


def _resolve_locale_path(obj: object, key: str) -> bool:
    current = obj
    for part in key.split("."):
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]
    return True


def _parse_js_object_text(text: str) -> dict:
    """Parse a JS object literal (double-quoted keys, primitive values) to a dict."""

    def _skip_ws(index: int) -> int:
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        return index

    def _parse(index: int) -> tuple[object, int]:
        index = _skip_ws(index)
        char = text[index]
        if char == "{":
            index += 1
            obj: dict = {}
            while True:
                index = _skip_ws(index)
                if text[index] == "}":
                    return obj, index + 1
                if not text.startswith('"', index):
                    raise AssertionError(f"expected quoted key near {text[index : index + 40]!r}")
                end = index + 1
                while end < len(text) and text[end] != '"':
                    end += 1
                key = text[index + 1 : end]
                index = _skip_ws(end + 1)
                if text[index] != ":":
                    raise AssertionError(f"expected ':' after key {key!r}")
                value, index = _parse(index + 1)
                obj[key] = value
                index = _skip_ws(index)
                if text[index] == ",":
                    index += 1
        elif char == '"':
            end = index + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == '"':
                    break
                end += 1
            return text[index + 1 : end], end + 1
        else:
            end = index
            while end < len(text) and text[end] not in ",} \t\r\n":
                end += 1
            return text[index:end], end
        return obj, index

    start = text.find("{")
    obj, _ = _parse(start)
    assert isinstance(obj, dict), "locale JS file must export an object literal"
    return obj


def _load_locale_object() -> dict:
    return _parse_js_object_text(LOCALE_PATH.read_text(encoding="utf-8"))


def test_sidebar_routes_have_navigation_icon_and_label():
    routes = _load_manifest()["routes"]
    uncovered = _nav_shared.nav_routes_missing_config(routes, set(_route_config_entries()))
    assert not uncovered, "sidebar-linked manifest routes missing a routeConfigMap icon/labelKey (nav falls back to a generic icon and an unresolved 'nav.<name>' label):\n" + "\n".join(f"  {path} -> {name}" for path, name in sorted(uncovered))


def test_navigation_config_keys_resolve_to_manifest_routes():
    stale = _nav_shared.dead_config_keys(_load_manifest()["routes"], set(_route_config_entries()))
    assert not stale, "routeConfigMap entries with no corresponding manifest route (dead sidebar config):\n" + "\n".join(f"  {name}" for name in stale)


def test_navigation_label_keys_resolve_in_default_locale():
    locale = _load_locale_object()
    unresolved = {name: label_key for name, (_icon, label_key) in _route_config_entries().items() if not _resolve_locale_path(locale, label_key)}
    manifest = _load_manifest()
    for group_id, group in manifest.get("sidebar_groups", {}).items():
        if not isinstance(group, dict):
            continue
        label_key = group.get("labelKey")
        if not label_key:
            continue
        if not _resolve_locale_path(locale, label_key):
            unresolved[f"sidebar_group:{group_id}"] = label_key
    assert not unresolved, "sidebar labelKeys that resolve to nothing in locales/en-US.js (the sidebar would render the literal key string):\n" + "\n".join(f"  {name} -> {key}" for name, key in sorted(unresolved.items()))


def test_navigation_icons_resolve_in_svg_icon_map():
    icon_map = _svg_icon_map_keys()
    unknown = {name: icon for name, (icon, _label_key) in _route_config_entries().items() if icon not in icon_map}
    assert not unknown, "routeConfigMap icons missing from SvgIcon.vue's iconMap (the sidebar renders a generic placeholder for these):\n" + "\n".join(f"  {name} -> {icon}" for name, icon in sorted(unknown.items()))


# --- FAR-3257: the product-map consistency gate must stay BLOCKING ----------
#
# This suite is the gate that catches a route/testid the manifest does not
# declare. It runs as its own step in ci.yml's unconditional `backend-lint` job
# so a PR gets immediate feedback instead of waiting a merge-train cycle. Until
# now the ONLY pin on it was the `-W`-flag parametrisation in
# `test_unit_unraisable_warning_gate.py`, which asserts the command carries the
# escalation and nothing about whether the step is blocking - so a
# `continue-on-error: true`, a `|| true` suffix, a step-level `if:` or a
# job-level `if:`/`needs:` could downgrade the gate while every pin stayed green
# (the same weakness FAR-3202 closed for the brand scan). The arm set lives in
# `tests/architecture/_ci_gate_pins.py` so it cannot drift from its siblings.

CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PRODUCT_MAP_CONSISTENCY_FILE = "tests/architecture/test_product_map_consistency.py"


def _ci_backend_lint_job() -> dict:
    """ci.yml's unconditional `Lint (Backend)` job."""
    assert CI_YML.exists(), f"Workflow file missing: {CI_YML}"
    workflow = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "ci.yml did not parse to a mapping"
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "ci.yml declares no jobs mapping"
    job = jobs.get("backend-lint")
    assert isinstance(job, dict), "ci.yml has no `backend-lint` job - the product-map consistency scan has no fast-tier home"
    return job


def _product_map_gate_violations(job: dict) -> list[str]:
    """Every way the product-map consistency gate can be made non-blocking or unreachable."""
    return gate_step_violations(
        job,
        gate_label="product-map consistency",
        token=PRODUCT_MAP_CONSISTENCY_FILE,
        job_label="the `backend-lint` job",
        step_condition_consequence="can skip the product-map scan on some PRs",
    )


def test_product_map_consistency_gate_is_blocking_on_every_pr() -> None:
    """The declared-testid gate must be a blocking step of the unconditional lint job."""
    violations = _product_map_gate_violations(_ci_backend_lint_job())
    assert not violations, "ci.yml no longer runs the product-map consistency gate as a blocking gate on every PR:\n" + "\n".join(violations)


#: A blocking product-map step - passes every arm of ``_product_map_gate_violations``.
_PRODUCT_MAP_STEP_RUN = 'uv run --no-build --no-sync python -m pytest tests/architecture/test_product_map_consistency.py -q --tb=short -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings'


def _synthetic_product_map_job(step_overrides: dict | None = None) -> dict:
    """A minimal ``Lint (Backend)``-shaped job carrying one product-map step.

    The base step is a valid blocking gate; ``step_overrides`` replaces/adds
    fields to simulate the specific non-blocking shapes this pin guards against.
    """
    step: dict = {"name": "Product map consistency (declared data-testids)", "run": _PRODUCT_MAP_STEP_RUN}
    step.update(step_overrides or {})
    return {"steps": [step]}


def test_product_map_guard_flags_a_missing_gate_step() -> None:
    """A lint job with no product-map step has dropped the gate."""
    violations = _product_map_gate_violations({"steps": [{"name": "Ruff", "run": "uv run --no-build --no-sync ruff check ."}]})
    assert any("has no step running" in violation for violation in violations), "guard did not flag a missing product-map step:\n" + "\n".join(violations)


def test_product_map_guard_flags_an_ambiguous_gate_step() -> None:
    """Two matching steps make the blocking guard ambiguous."""
    job = _synthetic_product_map_job()
    job["steps"].append({"name": "Product map consistency duplicate", "run": _PRODUCT_MAP_STEP_RUN})
    violations = _product_map_gate_violations(job)
    assert any("has 2 steps running" in violation for violation in violations), "guard did not flag an ambiguous product-map step:\n" + "\n".join(violations)


def test_product_map_guard_flags_an_advisory_step() -> None:
    """A step-level `continue-on-error` makes a failing product-map scan non-blocking."""
    violations = _product_map_gate_violations(_synthetic_product_map_job({"continue-on-error": True}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag an advisory product-map step:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_step_condition() -> None:
    """A step-level `if:` can skip the product-map scan on some PRs."""
    violations = _product_map_gate_violations(_synthetic_product_map_job({"if": "false"}))
    assert any("step carries an `if:`" in violation and "can skip the product-map scan" in violation for violation in violations), "guard did not flag a step-level `if:` on the product-map step:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_swallowed_exit() -> None:
    """A `|| exit 0` suffix turns a failing scan into a green step."""
    violations = _product_map_gate_violations(_synthetic_product_map_job({"run": _PRODUCT_MAP_STEP_RUN + " || exit 0"}))
    assert any("no-op fallback" in violation and "'|| exit 0'" in violation for violation in violations), "guard did not flag a `|| exit 0` no-op fallback on the product-map step:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_commented_out_gate_command() -> None:
    """A commented-out gate command is not a shell statement (FAR-3257)."""
    violations = _product_map_gate_violations(_synthetic_product_map_job({"run": "# " + _PRODUCT_MAP_STEP_RUN}))
    assert any("as a shell statement" in violation and "test_product_map_consistency.py" in violation for violation in violations), "guard did not flag a commented-out product-map gate:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_job_condition() -> None:
    """A job-level `if:` stops the product-map scan running on some PRs."""
    job = _synthetic_product_map_job()
    job["if"] = "github.event_name == 'push'"
    violations = _product_map_gate_violations(job)
    assert any("job carries an `if:`" in violation for violation in violations), "guard did not flag a job-level `if:`:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_job_dependency() -> None:
    """A job-level `needs:` means a skipped dependency skips the product-map scan."""
    job = _synthetic_product_map_job()
    job["needs"] = ["changes"]
    violations = _product_map_gate_violations(job)
    assert any("job carries a `needs:`" in violation for violation in violations), "guard did not flag a job-level `needs:`:\n" + "\n".join(violations)


def test_product_map_guard_flags_a_job_level_advisory() -> None:
    """A job-level `continue-on-error: true` makes a failing product-map scan non-blocking."""
    job = _synthetic_product_map_job()
    job["continue-on-error"] = True
    violations = _product_map_gate_violations(job)
    assert any("job is advisory" in violation for violation in violations), "guard did not flag a job-level advisory lint job:\n" + "\n".join(violations)


def test_product_map_guard_accepts_a_clean_blocking_step() -> None:
    """The blocking form passes: unconditional, non-advisory, no swallowed exit."""
    violations = _product_map_gate_violations(_synthetic_product_map_job())
    assert not violations, "guard must pass on a clean blocking product-map step:\n" + "\n".join(violations)
