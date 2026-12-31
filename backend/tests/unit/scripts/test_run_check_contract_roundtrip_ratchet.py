"""Unit tests for scripts/run_check_contract_roundtrip_ratchet.py (FAR-3615).

The fast pre-push contract check must behave like the CI ratchet without
starting a server or database: a changed route handler with no sample fails, an
untouched route (including a baseline-covered one) passes, a covered changed
route passes, and no changed API files is a no-op.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script = _parent / "scripts" / "run_check_contract_roundtrip_ratchet.py"
    if _script.exists():
        break
else:
    raise RuntimeError("Could not find scripts/run_check_contract_roundtrip_ratchet.py")

_loader = SourceFileLoader("run_check_contract_roundtrip_ratchet", str(_script))
mod = module_from_spec(spec_from_loader(_loader.name, _loader))
assert mod is not None
sys.modules[_loader.name] = mod
_loader.exec_module(mod)

REPO_ROOT = Path(__file__).resolve().parents[4]
_REL = "backend/src/farna/api/routes/widgets.py"
_API_PREFIX = "/api/v1"
_IMPORT_LINE = "from fastapi import APIRouter"
_ROUTER_PREFIX_LINE = f'router = APIRouter(prefix="{_API_PREFIX}")'
_RETURN_EMPTY = "    return []"
_RETURN_NONE = "    return None"
_WIDGET_ROUTE_ID = "get /api/v1/widgets"
_CHANGED_API_FILES_ATTR = "changed_api_files"

_SOURCE = (
    _IMPORT_LINE
    + "\n"
    + _ROUTER_PREFIX_LINE
    + """

@router.get("/widgets")
async def list_widgets():
    return []

@router.post("/widgets")
async def create_widget(payload: dict):
    if payload:
        return payload
    return {}

def helper(value: int) -> int:
    return value + 1
"""
)


def _diff_at_line(relpath: str, line_no: int, old: str, new: str) -> str:
    return f"--- a/{relpath}\n+++ b/{relpath}\n@@ -{line_no},1 +{line_no},1 @@\n-{old}\n+{new}\n"


def _changed_routes(diff_text: str, source: str = _SOURCE) -> list[object]:
    return mod.changed_routes_from_diff(diff_text, {_REL: source}, REPO_ROOT)


def test_changed_covered_route_passes() -> None:
    diff_text = _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE)
    changed = _changed_routes(diff_text)

    findings = mod.ratchet_findings(changed, frozenset({_WIDGET_ROUTE_ID}), frozenset(), frozenset(), frozenset())

    assert not findings
    assert changed[0].route_id == _WIDGET_ROUTE_ID


def test_changed_uncovered_route_fails() -> None:
    diff_text = _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE)
    changed = _changed_routes(diff_text)

    findings = mod.ratchet_findings(changed, frozenset(), frozenset(), frozenset(), frozenset())

    assert len(findings) == 1
    assert _WIDGET_ROUTE_ID in findings[0]
    assert "no round-trip case" in findings[0]


def test_unchanged_helper_change_passes() -> None:
    diff_text = _diff_at_line(_REL, 15, "    return value + 1", "    return value + 2")
    changed = _changed_routes(diff_text)

    assert not changed


def test_baseline_covered_unchanged_route_passes() -> None:
    diff_text = _diff_at_line(_REL, 15, "    return value + 1", "    return value + 3")
    changed = _changed_routes(diff_text)
    baseline = frozenset({_WIDGET_ROUTE_ID, "post /api/v1/widgets"})

    findings = mod.ratchet_findings(changed, frozenset(), frozenset(), frozenset(), baseline)

    assert not findings


def test_changed_baselined_route_is_not_excused() -> None:
    diff_text = _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE)
    changed = _changed_routes(diff_text)
    baseline = frozenset({_WIDGET_ROUTE_ID})

    findings = mod.ratchet_findings(changed, frozenset(), frozenset(), frozenset(), baseline)

    assert len(findings) == 1
    assert "only excuses unchanged routes" in findings[0]


def test_changed_contract_only_sample_without_payload_fails() -> None:
    diff_text = _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE)
    changed = _changed_routes(diff_text)

    findings = mod.ratchet_findings(changed, frozenset({_WIDGET_ROUTE_ID}), frozenset({_WIDGET_ROUTE_ID}), frozenset(), frozenset())

    assert len(findings) == 1
    assert "SAMPLE_PAYLOADS" in findings[0]


def test_changed_contract_only_sample_with_payload_passes() -> None:
    diff_text = _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE)
    changed = _changed_routes(diff_text)

    findings = mod.ratchet_findings(changed, frozenset({_WIDGET_ROUTE_ID}), frozenset({_WIDGET_ROUTE_ID}), frozenset({"/api/v1/widgets"}), frozenset())

    assert not findings


def test_include_in_schema_false_route_is_ignored() -> None:
    source = (
        _IMPORT_LINE
        + "\n\n"
        + _ROUTER_PREFIX_LINE
        + """


@router.get("/.well-known/meta", include_in_schema=False)
async def metadata():
    return {}
"""
    )
    diff_text = _diff_at_line(_REL, 6, "    return {}", "    return {'x': 1}")
    changed = mod.changed_routes_from_diff(diff_text, {_REL: source}, REPO_ROOT)

    assert not changed


def test_starlette_path_converter_is_normalised() -> None:
    source = (
        _IMPORT_LINE
        + "\n\n"
        + _ROUTER_PREFIX_LINE
        + """


@router.get("/items/{slug:path}")
async def get_item(slug: str):
    return {"slug": slug}
"""
    )
    routes = mod.extract_static_routes(source, _REL)

    assert routes[0].path == "/api/v1/items/{slug}"


def test_unresolved_decorator_path_fails_closed() -> None:
    source = (
        _IMPORT_LINE
        + "\n\n"
        + _ROUTER_PREFIX_LINE
        + """


@router.get(MISSING_PATH_CONSTANT)
async def get_thing():
    return {}
"""
    )
    routes = mod.extract_static_routes(source, _REL)
    findings = mod.ratchet_findings(routes, frozenset(), frozenset(), frozenset(), frozenset())

    assert "<unresolved:" in routes[0].path
    assert len(findings) == 1
    assert "no round-trip case" in findings[0]


def test_real_contract_module_samples_are_parsed() -> None:
    samples = mod.load_samples(REPO_ROOT)

    assert "get /api/v1/me" in samples.covered
    assert "/api/v1/me" in samples.payload_keys
    assert "post /api/v1/onboarding/starter-pipeline" in samples.contract_only
    assert "get /api/v1/admin/org" in samples.covered
    assert "get /scim/v2/Users" in samples.covered


def test_no_changed_api_files_is_a_noop(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, _CHANGED_API_FILES_ATTR, lambda repo_root, base: [])

    rc = mod.main([])

    captured = capsys.readouterr()
    assert rc == 0
    assert "nothing to check" in captured.out


def test_main_fails_on_uncovered_changed_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / _REL
    target.parent.mkdir(parents=True)
    target.write_text(_SOURCE, encoding="utf-8")
    monkeypatch.setattr(mod, _CHANGED_API_FILES_ATTR, lambda repo_root, base: [_REL])
    monkeypatch.setattr(mod, "load_samples", lambda repo_root: mod.RoundtripSamples(frozenset(), frozenset(), frozenset(), frozenset()))
    monkeypatch.setattr(mod, "_git", lambda repo_root, *args: _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE))

    rc = mod.main(["--repo-root", str(tmp_path)])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err
    assert _WIDGET_ROUTE_ID in captured.err


def test_main_passes_on_covered_changed_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / _REL
    target.parent.mkdir(parents=True)
    target.write_text(_SOURCE, encoding="utf-8")
    monkeypatch.setattr(mod, _CHANGED_API_FILES_ATTR, lambda repo_root, base: [_REL])
    monkeypatch.setattr(mod, "load_samples", lambda repo_root: mod.RoundtripSamples(frozenset({_WIDGET_ROUTE_ID}), frozenset(), frozenset(), frozenset()))
    monkeypatch.setattr(mod, "_git", lambda repo_root, *args: _diff_at_line(_REL, 6, _RETURN_EMPTY, _RETURN_NONE))

    rc = mod.main(["--repo-root", str(tmp_path)])

    captured = capsys.readouterr()
    assert rc == 0
    assert "OK" in captured.out
