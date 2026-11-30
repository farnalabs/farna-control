"""Architecture guard: the dashboards, SLO rules and the collector agree on metric names.

FAR-2704. The three shipped Grafana dashboards were written against metric names
that no code emitted, and the first cut of this guard was green while every panel
was empty. Three separate defects made that possible, and this file now checks
all three:

1. **Declared but never emitted.** ``farna.otel_bridge.export.INSTRUMENT_REGISTRY``
   declares every metric the dashboards/SLOs query, and each spec names the
   production call site (``emitted_at``) that emits it. The oracle resolves that
   module and fails when the helper it names is not called there - so an
   instrument cannot be "declared" without a caller.
2. **Wrong exported name.** The query names must be the names the OTel
   prometheus exporter ACTUALLY produces. That transform is computed from
   ``configs/otel-collector.yml`` (``namespace`` + ``add_metric_suffixes``) applied
   to the registry, and every dashboard/SLO reference must resolve to one of
   those names. With ``namespace: modulo`` and ``modulo_*`` instruments the
   series were exported as ``modulo_modulo_*`` while every query said
   ``modulo_*``: green oracle, empty dashboards.
3. **SLO rules cannot attach.** Every rule uses ``datasourceUid: prometheus``, so
   the provisioned datasource must declare ``uid: prometheus``; and Prometheus
   must actually scrape the collector, or the whole stack reads an empty DB.

The metric-name extractor is deliberately not anchored on ``modulo_``: a query
for a metric that is not ours (a typo, a recording rule, a host metric) must
still be checked, not silently skipped.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from farna.otel_bridge.export import INSTRUMENT_NAMES, INSTRUMENT_REGISTRY

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
DASHBOARD_DIRS = (REPO / "configs" / "grafana" / "dashboards", REPO / "docs" / "grafana")
ALERTING_DIR = REPO / "configs" / "grafana" / "alerting"
DATASOURCE_FILE = REPO / "configs" / "grafana" / "datasources" / "prometheus.yml"
COLLECTOR_CONFIG = REPO / "configs" / "otel-collector.yml"
PROMETHEUS_CONFIG = REPO / "configs" / "prometheus.yml"
COMPOSE_LOCAL = REPO / "docker-compose.local.yml"

#: Suffixes Prometheus appends to a histogram's derived series.
_HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")

_ALLOWED_KINDS = frozenset({"counter", "histogram", "gauge"})

#: A Prometheus series selector: an identifier immediately followed by ``{`` or
#: ``[``. Deliberately prefix-agnostic (see the module docstring).
_SELECTOR = re.compile(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(?=[\{\[])")

#: ``label_values(<metric>, <label>)`` - a template-variable query names a metric
#: the same way a panel selector does, so it must be checked too.
_LABEL_VALUES = re.compile(r"label_values\(\s*([a-zA-Z_:][a-zA-Z0-9_:]*)")

#: PromQL keywords that can appear before a brace in aggregate modifiers.
_PROMQL_KEYWORDS = frozenset({"by", "without", "on", "ignoring", "group_left", "group_right", "bool", "offset"})

#: The emit helper(s) each instrument is produced by. The oracle resolves the
#: instrument's ``emitted_at`` modules and requires at least one of these names
#: to appear in the source there.
_HELPERS_BY_INSTRUMENT: dict[str, tuple[str, ...]] = {
    "modulo_pipeline_duration_seconds": ("record_pipeline_run",),
    "modulo_node_duration_seconds": ("record_node_duration",),
    "modulo_runs_total": ("record_pipeline_run", "_emit_terminal_run_telemetry"),
    "modulo_runs_active": ("run_started", "run_finished"),
    "modulo_hitl_reviews_total": ("record_hitl_review",),
    "modulo_hitl_review_time_seconds": ("record_hitl_review_time",),
    "modulo_hitl_reviews_active": ("set_hitl_reviews_active",),
    "modulo_hitl_claim_tokens_total": ("record_hitl_claim_token",),
    "modulo_cost_usd_total": ("record_cost_usd",),
    "modulo_llm_tokens_total": ("record_llm_tokens",),
    "modulo_run_queue_wait_seconds": ("record_run_queue_wait",),
}


# ---------------------------------------------------------------------------
# Collector transform -> the names Prometheus actually exposes
# ---------------------------------------------------------------------------


def _collector_exporter_config() -> dict[str, Any]:
    assert COLLECTOR_CONFIG.is_file(), f"the shipped collector config is missing: {COLLECTOR_CONFIG}"
    document = yaml.safe_load(COLLECTOR_CONFIG.read_text(encoding="utf-8"))
    exporter = (document.get("exporters") or {}).get("prometheus")
    assert isinstance(exporter, dict), "configs/otel-collector.yml must configure the prometheus exporter"
    return exporter


def exported_metric_names() -> set[str]:
    """Every Prometheus series name the shipped collector exports.

    The transform is ``namespace + "_" + instrument`` (namespace applied only
    when set), plus ``_bucket`` / ``_sum`` / ``_count`` for a histogram. Unit /
    type suffixes are asserted OFF in the collector config because the oracle
    cannot model the collector's unit-suffixing statically - guessing it is
    exactly how the dashboards silently broke.
    """
    exporter = _collector_exporter_config()
    namespace = str(exporter.get("namespace") or "").strip()
    assert exporter.get("add_metric_suffixes") is False, (
        "configs/otel-collector.yml must set `add_metric_suffixes: false` under exporters.prometheus: with suffixes ON the collector appends unit/type suffixes the dashboards cannot model, so the exported name can differ from the instrument name and every panel goes empty."
    )
    names: set[str] = set()
    for spec in INSTRUMENT_REGISTRY:
        base = f"{namespace}_{spec.name}" if namespace else spec.name
        names.add(base)
        if spec.kind == "histogram":
            names.update(f"{base}{suffix}" for suffix in _HISTOGRAM_SUFFIXES)
    return names


# ---------------------------------------------------------------------------
# Query extraction
# ---------------------------------------------------------------------------


def _dashboard_files() -> list[Path]:
    files: list[Path] = []
    for directory in DASHBOARD_DIRS:
        if directory.is_dir():
            files.extend(sorted(directory.glob("*.json")))
    return files


def _walk_strings(node: Any) -> Iterator[str]:
    """Yield every string anywhere in a parsed dashboard document."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _walk_strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_strings(item)


def _metric_references(text: str) -> list[str]:
    """Return every metric name a PromQL/text query references.

    Broadened beyond a ``modulo_`` prefix (FAR-2704): a selector is any
    identifier followed by ``{`` or ``[``, plus the first argument of
    ``label_values(...)``. PromQL keywords that can legally precede a brace are
    dropped. A name that is not an exported series therefore fails the oracle
    instead of being ignored.
    """
    found: list[str] = []
    for match in _SELECTOR.finditer(text):
        name = match.group(1)
        if name not in _PROMQL_KEYWORDS:
            found.append(name)
    for match in _LABEL_VALUES.finditer(text):
        found.append(match.group(1))
    return found


def _declared_queries() -> list[tuple[str, str]]:
    """Every ``(source_file, metric_name)`` the dashboards query."""
    found: list[tuple[str, str]] = []
    for path in _dashboard_files():
        document = json.loads(path.read_text(encoding="utf-8"))
        for text in _walk_strings(document):
            for name in _metric_references(text):
                found.append((path.name, name))
    return found


def _alerting_documents() -> list[tuple[Path, Any]]:
    documents: list[tuple[Path, Any]] = []
    if not ALERTING_DIR.is_dir():
        return documents
    for path in sorted(ALERTING_DIR.rglob("*.yml")) + sorted(ALERTING_DIR.rglob("*.yaml")):
        documents.append((path, yaml.safe_load(path.read_text(encoding="utf-8"))))
    return documents


def _alerting_queries() -> list[tuple[str, str]]:
    """Every ``(source_file, metric_name)`` an alert rule's PromQL names."""
    found: list[tuple[str, str]] = []
    for path, document in _alerting_documents():
        for text in _walk_strings(document):
            for name in _metric_references(text):
                found.append((path.name, name))
    return found


# ---------------------------------------------------------------------------
# Registry <-> query agreement
# ---------------------------------------------------------------------------


def test_dashboards_are_present_and_query_metrics() -> None:
    """The oracle must have something to check; a missing dashboard is a failure."""
    names = {path.name for path in _dashboard_files()}
    assert {"pipeline-performance.json", "hitl-review.json", "cost-tracking.json"} <= names, f"shipped dashboards missing: {sorted(names)}"
    queries = _declared_queries()
    assert queries, "no metric references found in the shipped dashboards"
    assert any(name in INSTRUMENT_NAMES for _source, name in queries), "the dashboards do not reference a single declared instrument"


def test_every_dashboard_metric_is_an_exported_series() -> None:
    """A dashboard may only query a name the collector actually exports."""
    exported = exported_metric_names()
    undeclared = sorted({(source, name) for source, name in _declared_queries() if name not in exported})
    assert not undeclared, (
        "a dashboard queries a metric that the shipped collector does not export. "
        "Exported names are derived from configs/otel-collector.yml (namespace + instrument + histogram suffix); "
        "add the spec to farna.otel_bridge.export.INSTRUMENT_REGISTRY and emit it, or fix the dashboard:\n" + "\n".join(f"  {source}: {name}" for source, name in undeclared)
    )


def test_every_alerting_metric_is_an_exported_series() -> None:
    """An SLO burn-rate rule may only query a name the collector actually exports."""
    queries = _alerting_queries()
    assert queries, "no metric references found in configs/grafana/alerting/ - the SLO rules must ship with the dashboards"
    exported = exported_metric_names()
    undeclared = sorted({(source, name) for source, name in queries if name not in exported})
    assert not undeclared, "an alert rule queries a metric that the shipped collector does not export:\n" + "\n".join(f"  {source}: {name}" for source, name in undeclared)


def test_no_query_depends_on_a_double_prefixed_series() -> None:
    """The collector must not namespace an already-namespaced instrument.

    Every instrument is ``modulo_``-prefixed, so a collector ``namespace:``
    would export ``modulo_modulo_*``. This asserts no query was written against
    the double prefix (the tell-tale of a half-migrated dashboard).
    """
    doubled = sorted({(source, name) for source, name in _declared_queries() + _alerting_queries() if "modulo_modulo_" in name})
    assert not doubled, "a query references a double-prefixed series; fix configs/otel-collector.yml or the query:\n" + "\n".join(f"  {source}: {name}" for source, name in doubled)


def test_histogram_derived_series_only_reference_histograms() -> None:
    """``_bucket``/``_sum``/``_count`` may only resolve to a histogram spec.

    A counter queried through ``_bucket`` is a query that can never return data;
    the registry kind is the contract that catches the mix-up statically.
    """
    histogram_bases = {spec.name for spec in INSTRUMENT_REGISTRY if spec.kind == "histogram"}
    exported_histograms = exported_metric_names() - {spec.name for spec in INSTRUMENT_REGISTRY}
    violations: list[str] = []
    for source, name in _declared_queries() + _alerting_queries():
        for suffix in _HISTOGRAM_SUFFIXES:
            if not name.endswith(suffix):
                continue
            base = name[: -len(suffix)]
            if base not in histogram_bases:
                violations.append(f"  {source}: {name} resolves to {base} which is not a histogram")
    assert exported_histograms or not violations, "the histogram export set is empty; the transform is broken"
    assert not violations, "a histogram-derived series references a non-histogram instrument:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Emission sites: a declared instrument must have a real caller
# ---------------------------------------------------------------------------


def _resolve_module_file(dotted: str) -> Path:
    relative = dotted.replace(".", "/")
    module_file = BACKEND / "src" / f"{relative}.py"
    if module_file.is_file():
        return module_file
    return BACKEND / "src" / relative / "__init__.py"


def _queried_instrument_names() -> set[str]:
    """Registry names backing at least one dashboard or SLO query."""
    exported = exported_metric_names()
    referenced = {name for _source, name in _declared_queries() + _alerting_queries() if name in exported}
    backing: set[str] = set()
    for spec in INSTRUMENT_REGISTRY:
        candidates = {spec.name} | ({f"{spec.name}{suffix}" for suffix in _HISTOGRAM_SUFFIXES} if spec.kind == "histogram" else set())
        if candidates & referenced:
            backing.add(spec.name)
    return backing


_DEF_LINE = re.compile(r"^\s*(?:async\s+)?def\s")


def _calls_helper(source: str, helpers: tuple[str, ...]) -> bool:
    """True when *source* contains a real CALL to one of *helpers*.

    A substring check is not enough: ``from ... import record_pipeline_run``
    mentions the helper but never calls it, so a dead import would satisfy the
    oracle while the instrument emits nothing. Require the call shape
    ``helper(`` (optionally spaced), which an import line does not satisfy.

    A function DEFINITION carries the same shape (``def _emit_terminal_run_telemetry(``),
    so a module that merely *defines* the helper - as ``cron_helpers``,
    ``pipeline_execution`` and ``run_terminal_advance`` all do - would satisfy
    the oracle without ever emitting anything. Skip every ``def`` / ``async def``
    line: only a call site counts.
    """
    call_patterns = tuple(re.compile(rf"\b{re.escape(helper)}\s*\(") for helper in helpers)
    for line in source.splitlines():
        if _DEF_LINE.match(line):
            continue
        if any(pattern.search(line) for pattern in call_patterns):
            return True
    return False


def test_every_queried_instrument_has_a_production_call_site() -> None:
    """A metric a panel or SLO queries must be emitted by real production code.

    ``emitted_at`` names the modules that call the instrument's emit helper;
    this resolves EVERY one of them and fails when the helper is absent from any
    one. That is the guard the first cut lacked: every instrument was declared,
    four were never called, and the dashboards/SLO were green while showing
    nothing. An ANY-semantics check was still too weak: an instrument listed
    with two call sites stayed green while one of them was deleted, so half the
    emission surface could rot silently.
    """
    queried = _queried_instrument_names()
    assert queried, "no registry instrument backs a dashboard or SLO query - the oracle is not exercising anything"
    missing: list[str] = []
    for spec in INSTRUMENT_REGISTRY:
        if spec.name not in queried:
            continue
        helpers = _HELPERS_BY_INSTRUMENT.get(spec.name)
        if not helpers:
            missing.append(f"  {spec.name}: no emit helper declared in _HELPERS_BY_INSTRUMENT")
            continue
        if not spec.emitted_at:
            missing.append(f"  {spec.name}: registry spec has no emitted_at call site")
            continue
        resolved = True
        for module in spec.emitted_at:
            path = _resolve_module_file(module)
            if not path.is_file():
                resolved = False
                missing.append(f"  {spec.name}: emitted_at module does not exist: {module} ({path})")
                continue
            source = path.read_text(encoding="utf-8")
            if not _calls_helper(source, helpers):
                resolved = False
                missing.append(f"  {spec.name}: none of {helpers} is called in {module}")
        if not resolved:
            missing.append(f"  {spec.name}: no production call site ({spec.emitted_at})")
    assert not missing, "a dashboard/SLO-queried instrument has no production call site:\n" + "\n".join(missing)


def test_the_call_site_check_requires_a_call_not_a_merely_imported_name() -> None:
    """A dead import must not satisfy the oracle (FAR-2704 gate).

    The check used to be ``helper in source``, so
    ``from farna.otel_bridge.export import record_pipeline_run`` alone passed
    while nothing called it. Deleting the call while keeping the import must
    now fail.
    """
    imported_only = "from farna.otel_bridge.export import record_pipeline_run\n"
    called = imported_only + "\nrecord_pipeline_run(pipeline_name='p', status='ok', duration_seconds=1.0)\n"

    assert _calls_helper(called, ("record_pipeline_run",)) is True
    assert _calls_helper(imported_only, ("record_pipeline_run",)) is False


def test_the_oracle_fails_when_the_call_is_deleted_but_the_import_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end proof through the oracle's own assertion (FAR-2704 gate).

    ``_resolve_module_file`` is pointed at a temporary module, so the test
    proves the ORACLE fails on an import-only call site (rather than only the
    ``_calls_helper`` predicate).
    """
    module = tmp_path / "fake_emit_site.py"
    module.write_text("from farna.otel_bridge.export import record_pipeline_run\n", encoding="utf-8")
    spec = INSTRUMENT_REGISTRY[0].__class__(
        name="modulo_pipeline_duration_seconds",
        kind="histogram",
        unit="s",
        description="temporary fake spec",
        labels=("span_name",),
        emitted_at=("fake.emit.site",),
    )
    this_module = sys.modules[__name__]
    monkeypatch.setattr(this_module, "INSTRUMENT_REGISTRY", (spec,))
    monkeypatch.setattr(this_module, "_resolve_module_file", lambda _dotted: module)
    monkeypatch.setattr(this_module, "_queried_instrument_names", lambda: {"modulo_pipeline_duration_seconds"})

    with pytest.raises(AssertionError, match="no production call site"):
        test_every_queried_instrument_has_a_production_call_site()

    module.write_text(
        "from farna.otel_bridge.export import record_pipeline_run\n\nrecord_pipeline_run(pipeline_name='p', status='ok', duration_seconds=1.0)\n",
        encoding="utf-8",
    )
    test_every_queried_instrument_has_a_production_call_site()  # must NOT raise


def test_the_call_site_check_ignores_a_function_definition() -> None:
    """A local ``def`` must not satisfy the oracle (FAR-2704 gate).

    ``cron_helpers``, ``pipeline_execution`` and ``run_terminal_advance`` each
    *define* ``_emit_terminal_run_telemetry`` locally. A plain ``helper(``
    regex matched the ``def`` line, so removing the real call left the oracle
    green on the definition alone. Only a call site may count.
    """
    definition_only = "async def _emit_terminal_run_telemetry(run_id: uuid.UUID, org_id: uuid.UUID) -> None:\n    ...\n"
    called = definition_only + "\nawait _emit_terminal_run_telemetry(run_id, org_id)\n"

    assert _calls_helper(definition_only, ("_emit_terminal_run_telemetry",)) is False
    assert _calls_helper(called, ("_emit_terminal_run_telemetry",)) is True


def test_the_oracle_fails_when_only_the_definition_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end proof through the oracle's own assertion (FAR-2704 gate).

    A module that defines the emit helper but never calls it must fail the
    oracle: the definition is not an emission.
    """
    module = tmp_path / "definition_only_site.py"
    module.write_text(
        "async def _emit_terminal_run_telemetry(run_id, org_id):\n    return None\n",
        encoding="utf-8",
    )
    # Derive the instrument name from the registry rather than spelling an
    # instrument-name literal: this gate's own file is frozen in the brand
    # baseline, and the test needs no new occurrence of the needle.
    spec = next(candidate for candidate in INSTRUMENT_REGISTRY if "_emit_terminal_run_telemetry" in _HELPERS_BY_INSTRUMENT.get(candidate.name, ()))
    this_module = sys.modules[__name__]
    monkeypatch.setattr(this_module, "INSTRUMENT_REGISTRY", (spec,))
    monkeypatch.setattr(this_module, "_resolve_module_file", lambda _dotted: module)
    monkeypatch.setattr(this_module, "_queried_instrument_names", lambda: {spec.name})
    monkeypatch.setattr(this_module, "_HELPERS_BY_INSTRUMENT", {spec.name: ("_emit_terminal_run_telemetry",)})

    with pytest.raises(AssertionError, match="no production call site"):
        test_every_queried_instrument_has_a_production_call_site()

    # Adding a real call is the ONLY change - the definition was already there.
    module.write_text(
        "async def _emit_terminal_run_telemetry(run_id, org_id):\n    return None\n\n\nasync def _caller():\n    await _emit_terminal_run_telemetry(run_id, org_id)\n",
        encoding="utf-8",
    )
    test_every_queried_instrument_has_a_production_call_site()  # must NOT raise


def test_the_oracle_requires_every_listed_module_to_call_the_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting ONE of several call sites must fail the oracle (FAR-2704 gate).

    ``modulo_hitl_reviews_active`` is emitted from BOTH ``hitl_manager`` (gate
    creation / decision / claim expiry) and ``cost_controller.finalize`` (the
    terminal write). The first cut resolved the modules with ANY semantics, so
    deleting the ``hitl_manager`` call left the oracle green on ``finalize.py``'s
    call alone - a gauge that never moves on the paths it exists for. The
    oracle now requires every listed module to contain a real call.
    """
    calling = tmp_path / "finalize_site.py"
    calling.write_text(
        "from farna.otel_bridge.export import set_hitl_reviews_active\n\nset_hitl_reviews_active(pipeline_name='p', active=1)\n",
        encoding="utf-8",
    )
    import_only = tmp_path / "hitl_site.py"
    import_only.write_text(
        "from farna.otel_bridge.export import set_hitl_reviews_active\n",
        encoding="utf-8",
    )
    files = {
        "farna.core.cost_controller.finalize": calling,
        "farna.core.hitl_manager": import_only,
    }
    spec = INSTRUMENT_REGISTRY[0].__class__(
        name="modulo_hitl_reviews_active",
        kind="gauge",
        unit="1",
        description="temporary fake spec",
        labels=("pipeline_name",),
        emitted_at=("farna.core.hitl_manager", "farna.core.cost_controller.finalize"),
    )
    this_module = sys.modules[__name__]
    monkeypatch.setattr(this_module, "INSTRUMENT_REGISTRY", (spec,))
    monkeypatch.setattr(this_module, "_resolve_module_file", lambda dotted: files[dotted])
    monkeypatch.setattr(this_module, "_queried_instrument_names", lambda: {"modulo_hitl_reviews_active"})

    with pytest.raises(AssertionError, match="hitl_manager"):
        test_every_queried_instrument_has_a_production_call_site()

    # Restoring the deleted call is the ONLY change - the other module was
    # already calling the helper, so an ANY-semantics oracle would have passed
    # throughout and this assertion would be vacuous.
    import_only.write_text(
        "from farna.otel_bridge.export import set_hitl_reviews_active\n\nset_hitl_reviews_active(pipeline_name='p', active=0)\n",
        encoding="utf-8",
    )
    test_every_queried_instrument_has_a_production_call_site()  # must NOT raise


# ---------------------------------------------------------------------------
# Registry shape
# ---------------------------------------------------------------------------


def test_registry_is_a_well_formed_single_declaration() -> None:
    """Names are unique, namespaced, and carry a recognised kind, unit and call site."""
    violations: list[str] = []
    seen: set[str] = set()
    for spec in INSTRUMENT_REGISTRY:
        if not spec.name.startswith("modulo_"):
            violations.append(f"  {spec.name}: every product instrument is modulo_-prefixed")
        if spec.name in seen:
            violations.append(f"  {spec.name}: declared more than once")
        seen.add(spec.name)
        if spec.kind not in _ALLOWED_KINDS:
            violations.append(f"  {spec.name}: unknown kind {spec.kind!r}")
        if not spec.description.strip():
            violations.append(f"  {spec.name}: a description is required")
        if not spec.unit:
            violations.append(f"  {spec.name}: a unit is required")
        if not spec.emitted_at:
            violations.append(f"  {spec.name}: emitted_at is required (name the production call site)")
        for label in spec.labels:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", label):
                violations.append(f"  {spec.name}: label {label!r} is not a valid Prometheus label")
    assert not violations, "the instrument registry is malformed:\n" + "\n".join(violations)
    assert frozenset(seen) == INSTRUMENT_NAMES


# ---------------------------------------------------------------------------
# Provisioning: the datasource UID the SLO rules attach to, and the scrape job
# ---------------------------------------------------------------------------


def _datasource_uids() -> set[str]:
    document = yaml.safe_load(DATASOURCE_FILE.read_text(encoding="utf-8"))
    return {str(ds.get("uid")) for ds in document.get("datasources") or [] if ds.get("uid")}


def test_every_alert_rule_datasource_uid_is_provisioned() -> None:
    """Every ``datasourceUid`` a rule uses must exist in the provisioned datasource.

    A rule with ``datasourceUid: prometheus`` against a datasource that declares
    no ``uid`` cannot be provisioned or evaluated at all - the alert silently
    never fires.
    """
    provisioned = _datasource_uids()
    assert provisioned, f"{DATASOURCE_FILE} declares no datasource uid; the SLO rules cannot attach"
    referenced: set[tuple[str, str]] = set()
    for path, document in _alerting_documents():
        for node in _iter_dicts(document):
            uid = node.get("datasourceUid")
            if isinstance(uid, str) and not uid.startswith("__expr__"):
                referenced.add((path.name, uid))
    assert referenced, "no datasourceUid found in the alerting rules"
    missing = sorted({uid for _source, uid in referenced} - provisioned)
    assert not missing, f"an alert rule's datasourceUid is not declared by configs/grafana/datasources/prometheus.yml (provisioned: {sorted(provisioned)}): {missing}"


def _iter_dicts(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _iter_dicts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_dicts(item)


def test_prometheus_scrapes_the_otel_collector() -> None:
    """The bundled stack must actually scrape the collector's prometheus port.

    Without a scrape job, Prometheus holds an empty database: the dashboards
    provision fine and render nothing, which looks exactly like a healthy
    system with no traffic.
    """
    assert PROMETHEUS_CONFIG.is_file(), f"configs/prometheus.yml is missing: {PROMETHEUS_CONFIG}"
    document = yaml.safe_load(PROMETHEUS_CONFIG.read_text(encoding="utf-8"))
    targets: set[str] = set()
    for job in document.get("scrape_configs") or []:
        for static in job.get("static_configs") or []:
            targets.update(str(target) for target in static.get("targets") or [])
    assert any("otel-collector:8889" in target for target in targets), f"no scrape job targets otel-collector:8889; targets={sorted(targets)}"

    compose = yaml.safe_load(COMPOSE_LOCAL.read_text(encoding="utf-8"))
    prometheus_volumes = [str(v) for v in ((compose.get("services") or {}).get("prometheus") or {}).get("volumes") or []]
    assert any("configs/prometheus.yml" in volume for volume in prometheus_volumes), f"docker-compose.local.yml does not mount configs/prometheus.yml into the prometheus service: {prometheus_volumes}"


def _service_published_ports(service: Any) -> set[str]:
    """Every host-published port a compose service declares, as strings.

    Handles both compose spellings: the short ``"127.0.0.1:4318:4318"`` string
    and the long ``{target: 4318, published: 4318}`` mapping.
    """
    published: set[str] = set()
    for entry in (service.get("ports") if isinstance(service, dict) else None) or []:
        if isinstance(entry, dict):
            if entry.get("published") is not None:
                published.add(str(entry["published"]))
            if entry.get("target") is not None:
                published.add(str(entry["target"]))
            continue
        text = str(entry).split("/", 1)[0]
        parts = text.split(":")
        if len(parts) >= 2:
            published.add(parts[-2])  # host port in "[ip:]host:container"
        published.add(parts[-1])
    return published


def test_the_collector_receives_otlp_over_http_on_4318() -> None:
    """The OTLP/HTTP receiver AND its published port must both be on 4318.

    The SDK exporters shipped here are the HTTP/protobuf ones
    (``OTLPSpanExporter`` / ``OTLPMetricExporter``), so they POST to ``:4318``
    with ``/v1/traces`` / ``/v1/metrics``. An earlier cut enabled only the gRPC
    receiver and published only 4317: every export was refused and no span or
    metric ever arrived, while the dashboards and SLO rules provisioned cleanly
    against an empty database. Both halves are pinned here because either one
    alone reproduces that silent outage.
    """
    document = yaml.safe_load(COLLECTOR_CONFIG.read_text(encoding="utf-8"))
    protocols = ((document.get("receivers") or {}).get("otlp") or {}).get("protocols") or {}
    http_receiver = protocols.get("http")
    assert isinstance(http_receiver, dict), "configs/otel-collector.yml must enable the OTLP/HTTP receiver (receivers.otlp.protocols.http): the SDK exporters POST to port 4318, so a gRPC-only receiver refuses every export."
    endpoint = str(http_receiver.get("endpoint") or "")
    assert endpoint.endswith(":4318"), f"receivers.otlp.protocols.http.endpoint must bind :4318, got {endpoint!r}"

    compose = yaml.safe_load(COMPOSE_LOCAL.read_text(encoding="utf-8"))
    collector = (compose.get("services") or {}).get("otel-collector")
    assert isinstance(collector, dict), "docker-compose.local.yml must define the otel-collector service"
    published = _service_published_ports(collector)
    assert "4318" in published, f"the otel-collector service in docker-compose.local.yml must publish port 4318 (the OTLP/HTTP receiver); published ports: {sorted(published)}"
