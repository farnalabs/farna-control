"""Architecture guard: every run-status write names a declared lifecycle status.

The exhaustive model check in ``test_run_lifecycle_model.py`` proves properties of
the DECLARED transition relation (``farna.lifecycle.TRANSITIONS``). That proof is
only worth something if production writes cannot slip outside the relation — a
writer that stamps a status the table never declares, or moves a run along an edge
the table never contains, is a state the model never explored.

This census (T2) statically scans ``backend/src/farna`` for the four run-status
writer shapes and asserts:

* every status string LITERAL in a status position is a member of the declared
  vocabulary (``lifecycle.ALL_RUN_STATUSES``);
* every ``target_status`` is a DECLARED target, and where the source is also a
  literal it is a DECLARED edge ``source -> target``.

Writer shapes scanned
---------------------
* ``transition_run(..., target_status=...)`` — the fenced transition authority.
* ``update_run_status(session, run_id, <status>, ...)`` — the store-write chokepoint
  (its third positional argument, or a ``status=`` keyword).
* any ``target_status=`` keyword anywhere.
* raw SQL ``UPDATE runs ... SET status = '<literal>'``.

Known gaps — NOT papered over
-----------------------------
A static scan sees literals, not values. Each of these slips past it and is a
deliberate, documented limit of this guard rather than a proof of safety:

1. A DYNAMICALLY constructed status (``status`` / ``ctx.status`` /
   ``write.status`` / a function parameter) is resolved to "unknown" and only
   surfaced, never validated. Several legitimate chokepoint call sites pass a
   computed status (e.g. ``update_run_status(session, run_id, write.status, ...)``).
2. A raw-SQL write whose status is BOUND (``SET status = :parked_status``) or
   wrapped in a CAST (``SET status = CAST(:target AS text)``) carries no literal
   to check.
3. A raw-SQL write naming a VALID-but-WRONG status (a literal that is a real
   status but not a legal edge from the row's current status) cannot be judged
   statically: the census does not know which statuses the WHERE clause admits.
4. ``allowed_from`` on ``transition_run`` is generally a computed frozenset, so the
   source side of that edge is not statically checked here.

These gaps are the reason the exhaustive MODEL is the primary proof and this
census is a cheap drift alarm, not a replacement.
"""

from __future__ import annotations

import ast
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from farna import lifecycle as lc
from tests.unit._source_scan import iter_source_text

logger = logging.getLogger(__name__)

SRC = Path(__file__).resolve().parent.parent.parent / "src" / "farna"

#: ``update_run_status(session, run_id, status, ...)`` — target is positional #3.
_UPDATE_STATUS_POSITION = 2

_SOURCE_KEYWORDS = frozenset({"from_status"})

DECLARED_STATUSES = frozenset(lc.ALL_RUN_STATUSES)
DECLARED_TARGETS = frozenset(transition.to_status for transition in lc.TRANSITIONS)
DECLARED_EDGES = frozenset((transition.from_status, transition.to_status) for transition in lc.TRANSITIONS if transition.from_status is not None)

#: Every ``STATUS_*`` (and the two public alias) constant name -> its literal.
_LIFECYCLE_STATUS_NAMES: dict[str, str] = {name: value for name, value in vars(lc).items() if name.startswith("STATUS_") and isinstance(value, str)}
_LIFECYCLE_STATUS_NAMES.update({name: value for name, value in vars(lc).items() if name in {"AWAITING_HUMAN_STATUS", "HITL_PARKED_STATUS"} and isinstance(value, str)})


class WriteSite(NamedTuple):
    """One statically-scanned run-status write site."""

    path: Path
    line: int
    kind: str
    target: str | None
    target_expr: str | None
    source: str | None


def _parse_sources() -> list[tuple[Path, ast.Module]]:
    sources: list[tuple[Path, ast.Module]] = []
    for path, text in iter_source_text(SRC):
        if any(part == "migrations" for part in path.relative_to(SRC).parts[:-1]):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, UnicodeDecodeError):
            continue
        sources.append((path, tree))
    return sources


def _module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                constants[target.id] = node.value.value
    return constants


def _resolve(node: ast.AST | None, constants: dict[str, str]) -> tuple[str | None, str | None]:
    """Resolve a status expression to ``(literal, None)`` or ``(None, expression)``."""
    if node is None:
        return None, None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, None
    if isinstance(node, ast.Name):
        if node.id in constants:
            return constants[node.id], None
        if node.id in _LIFECYCLE_STATUS_NAMES:
            return _LIFECYCLE_STATUS_NAMES[node.id], None
    if isinstance(node, ast.Attribute) and node.attr in _LIFECYCLE_STATUS_NAMES:
        return _LIFECYCLE_STATUS_NAMES[node.attr], None
    try:
        return None, ast.unparse(node)
    except Exception:  # pragma: no cover - ast.unparse is total on parsed trees
        return None, "<unparseable>"


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _keyword(node: ast.Call, name: str) -> ast.AST | None:
    for keyword in node.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _scan_call(path: Path, node: ast.Call, constants: dict[str, str], sites: list[WriteSite]) -> None:
    name = _call_name(node)
    source_node = next((_keyword(node, key) for key in _SOURCE_KEYWORDS if _keyword(node, key) is not None), None)
    source, _source_expr = _resolve(source_node, constants)

    target_node: ast.AST | None = None
    if name == "transition_run":
        target_node = _keyword(node, "target_status")
    elif name == "update_run_status":
        target_node = node.args[_UPDATE_STATUS_POSITION] if len(node.args) > _UPDATE_STATUS_POSITION else _keyword(node, "status")
    if target_node is None and name not in {"update_run_status", "transition_run"}:
        # A bare ``target_status=`` keyword on any other call is still a writer.
        target_node = _keyword(node, "target_status")
    if target_node is None:
        return

    target, target_expr = _resolve(target_node, constants)
    kind = name or "target_status_keyword"
    sites.append(WriteSite(path, node.lineno, kind, target, target_expr, source))


def _scan_raw_sql(path: Path, tree: ast.Module, sites: list[WriteSite]) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        text = node.value
        lowered = text.lower()
        if "update" not in lowered or "runs" not in lowered:
            continue
        if "set" not in lowered or "status" not in lowered:
            continue
        for literal in _sql_status_literals(text):
            sites.append(WriteSite(path, node.lineno, "raw_sql_set_status", literal, None, None))


_SQL_SET_STATUS = re.compile(r"set\s+status\s*=\s*'([^']+)'", re.IGNORECASE)


def _sql_status_literals(text: str) -> list[str]:
    """Every ``SET status = '<literal>'`` value in a raw-SQL string (case-insensitive)."""
    return _SQL_SET_STATUS.findall(text)


@lru_cache(maxsize=1)
def collect_write_sites() -> tuple[WriteSite, ...]:
    """Statically scan every run-status write site in ``src/farna`` (parsed once)."""
    sites: list[WriteSite] = []
    for path, tree in _parse_sources():
        constants = _module_constants(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                _scan_call(path, node, constants, sites)
        _scan_raw_sql(path, tree, sites)
    return tuple(sites)


def _format(sites: list[WriteSite]) -> str:
    lines = []
    for site in sites:
        rendered = site.target if site.target is not None else (site.target_expr or "<dynamic>")
        source = f" from {site.source!r}" if site.source is not None else ""
        lines.append(f"  {site.path.relative_to(SRC.parent)}:{site.line} {site.kind}{source} -> {rendered!r}")
    return "\n".join(lines)


def test_resolved_status_literals_are_declared_statuses() -> None:
    """Every resolvable status literal in a writer position is a declared status."""
    offenders = [site for site in collect_write_sites() if site.target is not None and site.target not in DECLARED_STATUSES]
    assert not offenders, "run-status writers name a status outside the declared vocabulary:\n" + _format(offenders)


def test_resolved_targets_are_declared_targets_from_declared_sources() -> None:
    """Every resolved target is a declared target; a literal source must form a declared edge."""
    problem: list[WriteSite] = []
    for site in collect_write_sites():
        target_unknown = site.target is not None and site.target not in DECLARED_TARGETS
        source_unknown = site.target is not None and site.source is not None and (site.source, site.target) not in DECLARED_EDGES
        if target_unknown or source_unknown:
            problem.append(site)
    assert not problem, "run-status writer moves along an edge the lifecycle table does not declare:\n" + _format(problem)


def test_the_census_finds_write_sites() -> None:
    """A scanner that finds nothing would false-green the checks above."""
    sites = collect_write_sites()
    assert sites, "the writer census resolved no write sites; the scanner has regressed"
    assert any(site.target is not None for site in sites), "the census must resolve at least one literal status"


def test_dynamic_write_sites_are_surfaced_not_silently_skipped() -> None:
    """Report the dynamic write sites that the static checks cannot see (known gap)."""
    dynamic = [site for site in collect_write_sites() if site.target is None]
    logger.info("run-lifecycle writer census: %d write sites, %d dynamic (unverifiable) sites", len(collect_write_sites()), len(dynamic))
    for site in dynamic:
        logger.info("  dynamic write site: %s:%d (%s)", site.path.relative_to(SRC.parent), site.line, site.target_expr)
    # The gap is real and must stay visible: at least one legitimate chokepoint call
    # passes a computed status. If this ever becomes empty, update the module
    # docstring's "Known gaps" section rather than deleting this guard.
    assert dynamic
