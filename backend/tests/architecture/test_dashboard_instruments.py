"""Architecture guard: every dashboard/SLO metric is declared in the otel_bridge registry.

FAR-2704. The three shipped Grafana dashboards were written against metric names
that no code emitted: the bridge only produced spans, and none of the
``modulo_runs_*`` / ``modulo_hitl_*`` / ``modulo_cost_usd_total`` /
``modulo_llm_tokens_total`` instruments existed. A dashboard silently showing "No
data" is indistinguishable from a healthy system that has nothing to report, so
the gap survived for months.

The fix is a single registry - ``farna.otel_bridge.export.INSTRUMENT_REGISTRY`` -
that declares every metric the dashboards and the Farnalabs-operated SLO alerts
query. This test is the ORACLE: it parses the dashboard JSON (and the alerting
provisioning) for Prometheus metric names and fails when one is not declared.
Adding a panel that queries an undeclared metric, or renaming an instrument
without updating the dashboards, now fails CI instead of silently blanking a
panel.

The check deliberately resolves histogram suffixes (``_bucket``, ``_sum``,
``_count``) to the base instrument name, because Prometheus exposes a histogram
under those three derived series while OTel declares one instrument.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

from farna.otel_bridge.export import INSTRUMENT_NAMES, INSTRUMENT_REGISTRY

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
DASHBOARD_DIRS = (REPO / "configs" / "grafana" / "dashboards", REPO / "docs" / "grafana")
ALERTING_DIR = REPO / "configs" / "grafana" / "alerting"

#: A Prometheus metric name in a query. Anchored on ``modulo_`` because every
#: product instrument is namespaced; a stray identifier is not a metric.
_METRIC = re.compile(r"\b(modulo_[a-zA-Z0-9_]+)\b")

#: Suffixes Prometheus appends to a histogram's derived series.
_HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")

_ALLOWED_KINDS = frozenset({"counter", "histogram", "gauge"})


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


def _metric_references(text: str) -> Iterator[tuple[str, str]]:
    """Yield ``(raw_name, base_name)`` for every metric a query names.

    ``base_name`` resolves a histogram's derived series back to the declared
    instrument; a name that is already declared is its own base.
    """
    for raw in _METRIC.findall(text):
        if raw in INSTRUMENT_NAMES:
            yield raw, raw
            continue
        for suffix in _HISTOGRAM_SUFFIXES:
            if raw.endswith(suffix) and raw[: -len(suffix)] in INSTRUMENT_NAMES:
                yield raw, raw[: -len(suffix)]
                break


def _declared_queries() -> list[tuple[str, str, str]]:
    """Every ``(source_file, raw_name, base_name)`` the dashboards query."""
    found: list[tuple[str, str, str]] = []
    for path in _dashboard_files():
        document = json.loads(path.read_text(encoding="utf-8"))
        for text in _walk_strings(document):
            for raw, base in _metric_references(text):
                found.append((path.name, raw, base))
    return found


def _alerting_queries() -> list[tuple[str, str, str]]:
    """Every ``(source_file, raw_name, base_name)`` an alert rule's PromQL names."""
    found: list[tuple[str, str, str]] = []
    if not ALERTING_DIR.is_dir():
        return found
    for path in sorted(ALERTING_DIR.rglob("*.yml")) + sorted(ALERTING_DIR.rglob("*.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for text in _walk_strings(document):
            for raw, base in _metric_references(text):
                found.append((path.name, raw, base))
    return found


def test_dashboards_are_present_and_query_metrics() -> None:
    """The oracle must have something to check; a missing dashboard is a failure."""
    files = _dashboard_files()
    names = {path.name for path in files}
    assert {"pipeline-performance.json", "hitl-review.json", "cost-tracking.json"} <= names, f"shipped dashboards missing: {sorted(names)}"
    assert _declared_queries(), "no metric references found in the shipped dashboards"


def test_every_dashboard_metric_is_declared_in_the_registry() -> None:
    """A dashboard may only query an instrument the registry declares."""
    undeclared = sorted({(source, raw) for source, raw, _base in _declared_queries() if _base not in INSTRUMENT_NAMES})
    assert not undeclared, "dashboard queries a metric that is not declared in farna.otel_bridge.export.INSTRUMENT_REGISTRY (add the spec there, then emit it):\n" + "\n".join(f"  {source}: {raw}" for source, raw in undeclared)


def test_every_alerting_metric_is_declared_in_the_registry() -> None:
    """An SLO burn-rate rule may only query a declared instrument."""
    queries = _alerting_queries()
    assert queries, "no metric references found in configs/grafana/alerting/ - the SLO rules must ship with the dashboards"
    undeclared = sorted({(source, raw) for source, raw, _base in queries if _base not in INSTRUMENT_NAMES})
    assert not undeclared, "an alert rule queries a metric that is not declared in farna.otel_bridge.export.INSTRUMENT_REGISTRY:\n" + "\n".join(f"  {source}: {raw}" for source, raw in undeclared)


def test_histogram_derived_series_only_reference_histograms() -> None:
    """``_bucket``/``_sum``/``_count`` may only resolve to a histogram spec.

    A counter queried through ``_bucket`` is a query that can never return data;
    the registry kind is the contract that catches the mix-up statically.
    """
    kinds = {spec.name: spec.kind for spec in INSTRUMENT_REGISTRY}
    violations: list[str] = []
    for source, raw, base in _declared_queries() + _alerting_queries():
        if raw == base:
            continue
        if kinds.get(base) != "histogram":
            violations.append(f"  {source}: {raw} resolves to {base} ({kinds.get(base)!r}), not a histogram")
    assert not violations, "a histogram-derived series references a non-histogram instrument:\n" + "\n".join(violations)


def test_registry_is_a_well_formed_single_declaration() -> None:
    """Names are unique, namespaced, and carry a recognised kind and unit."""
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
        for label in spec.labels:
            if not re.fullmatch(r"[a-z][a-z0-9_]*", label):
                violations.append(f"  {spec.name}: label {label!r} is not a valid Prometheus label")
    assert not violations, "the instrument registry is malformed:\n" + "\n".join(violations)
    assert frozenset(seen) == INSTRUMENT_NAMES
