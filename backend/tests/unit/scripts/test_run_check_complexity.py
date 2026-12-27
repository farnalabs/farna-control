"""Unit tests for scripts/run_check_complexity.py (FAR-3616).

The changed-files complexity gate must fail a newly changed complex function,
pass an unchanged legacy complex function, pass clean code, and ratchet a
legacy function that was already complex at the base revision.
"""

from __future__ import annotations

import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script = _parent / "scripts" / "run_check_complexity.py"
    if _script.exists():
        break
else:
    raise RuntimeError("Could not find scripts/run_check_complexity.py")

_loader = SourceFileLoader("run_check_complexity", str(_script))
mod = module_from_spec(spec_from_loader(_loader.name, _loader))
assert mod is not None
sys.modules[_loader.name] = mod
_loader.exec_module(mod)

_PY_REL = "backend/src/farna/example.py"
_TS_REL = "frontend/src/lib/busy.ts"
_VUE_REL = "frontend/src/views/BusyView.vue"
_HANDLER_NAME = "handler"


def _complex_python(branches: int) -> str:
    body = "".join(f"    if x == {index}:\n        return {index}\n" for index in range(branches))
    return f"def legacy(x: int) -> int:\n{body}    return -1\n\n\ndef helper() -> int:\n    return 1\n"


def _complex_ts(branches: int) -> str:
    body = "".join(f"  if (x === {index}) {{\n    return {index}\n  }}\n" for index in range(branches))
    return f"export function busy(x: number): number {{\n{body}  return -1\n}}\n"


def _helper_line(source: str) -> int:
    return source.count("\n", 0, source.index("def helper")) + 1


def test_clean_python_function_passes() -> None:
    source = "def clean(x: int) -> int:\n    if x:\n        return 1\n    return 0\n"
    functions = mod.measure_python(source)

    findings = mod.findings_for_file(_PY_REL, source, None, [(functions[0].start_line, functions[0].end_line)], 15)

    assert functions[0].complexity == 2
    assert not findings


def test_complex_changed_function_fails() -> None:
    source = _complex_python(16)
    functions = mod.measure_python(source)
    fn = functions[0]

    findings = mod.findings_for_file(_PY_REL, source, None, [(fn.start_line, fn.end_line)], 15)

    assert fn.complexity > 15
    assert len(findings) == 1
    assert "legacy" in findings[0]
    assert "> 15" in findings[0]


def test_unchanged_legacy_complex_function_passes() -> None:
    source = _complex_python(16)
    functions = mod.measure_python(source)
    helper_line = _helper_line(source)

    findings = mod.findings_for_file(_PY_REL, source, None, [(helper_line, helper_line)], 15)

    assert functions[0].complexity > 15
    assert not findings


def test_changed_legacy_function_at_base_complexity_passes() -> None:
    source = _complex_python(16)
    fn = mod.measure_python(source)[0]

    findings = mod.findings_for_file(_PY_REL, source, source, [(fn.start_line, fn.end_line)], 15)

    assert not findings


def test_changed_function_increased_over_threshold_fails() -> None:
    base_source = _complex_python(10)
    source = _complex_python(16)
    fn = mod.measure_python(source)[0]

    findings = mod.findings_for_file(_PY_REL, source, base_source, [(fn.start_line, fn.end_line)], 15)

    assert len(findings) == 1
    assert "base 11" in findings[0]


def test_complex_changed_typescript_function_fails() -> None:
    source = _complex_ts(16)
    functions = mod.measure_js(source)
    fn = max(functions, key=lambda item: item.complexity)

    findings = mod.findings_for_file(_TS_REL, source, None, [(fn.start_line, fn.end_line)], 15)

    assert fn.complexity > 15
    assert len(findings) == 1
    assert "busy" in findings[0]


def test_complex_changed_vue_function_fails() -> None:
    source = f'<template><div /></template>\n<script setup lang="ts">\n{_complex_ts(16)}</script>\n'
    functions = mod.measure_vue(source)
    fn = max(functions, key=lambda item: item.complexity)

    findings = mod.findings_for_file(_VUE_REL, source, None, [(fn.start_line, fn.end_line)], 15)

    assert fn.complexity > 15
    assert len(findings) == 1
    assert "busy" in findings[0]


def test_clean_typescript_and_vue_functions_pass() -> None:
    ts_source = "export function clean(x: number): number {\n  if (x > 0) {\n    return 1\n  }\n  return 0\n}\n"
    vue_source = f'<template><div /></template>\n<script setup lang="ts">\n{ts_source}</script>\n'
    ts_fn = mod.measure_js(ts_source)[0]
    vue_fn = mod.measure_vue(vue_source)[0]

    ts_findings = mod.findings_for_file(_TS_REL, ts_source, None, [(ts_fn.start_line, ts_fn.end_line)], 15)
    vue_findings = mod.findings_for_file(_VUE_REL, vue_source, None, [(vue_fn.start_line, vue_fn.end_line)], 15)

    assert ts_fn.complexity == 2
    assert not ts_findings
    assert not vue_findings


def test_nested_arrow_decisions_are_not_charged_to_outer_function() -> None:
    source = "function outer(x: number) {\n  if (x) {\n    return xs.map((y) => {\n      if (y) { return 1 }\n      return 0\n    })\n  }\n  return 0\n}\n"

    functions = mod.measure_js(source)
    outer = next(item for item in functions if item.name == "outer")

    assert outer.complexity == 2


def test_nested_python_function_inside_control_flow_is_measured() -> None:
    inner_body = "".join(f"            if y == {index}:\n                return {index}\n" for index in range(20))
    source = f"def outer(x: int) -> int:\n    if x:\n        def inner(y: int) -> int:\n{inner_body}            return -1\n        return inner\n    return -1\n"

    functions = mod.measure_python(source)
    outer = next(item for item in functions if item.name == "outer")
    inner = next(item for item in functions if item.name == "outer.inner")
    findings = mod.findings_for_file(_PY_REL, source, None, [(inner.start_line, inner.end_line)], 15)

    assert outer.complexity == 2
    assert inner.complexity > 15
    assert len(findings) == 1
    assert "outer.inner" in findings[0]


@pytest.mark.parametrize(
    ("declaration", "expected_name"),
    [
        ("const handler: Handler = async (x: number): Promise<number> => {", _HANDLER_NAME),
        ("const handler = async (x: number) => {", _HANDLER_NAME),
        ("const handler: Handler = (x: number): Promise<number> => {", _HANDLER_NAME),
    ],
)
def test_named_arrow_keeps_its_name_including_async_and_typed_forms(declaration: str, expected_name: str) -> None:
    source = f"{declaration}\n  if (x > 0) {{\n    return 1\n  }}\n  return 0\n}}\n"

    functions = mod.measure_js(source)

    named = [item for item in functions if item.name == expected_name]
    assert len(named) == 1
    assert named[0].complexity == 2


def test_police_file_scope_excludes_tests_and_generated_schema() -> None:
    assert mod.is_police_file("backend/src/farna/example.py")
    assert mod.is_police_file("frontend/src/lib/example.ts")
    assert mod.is_police_file("frontend/src/views/Example.vue")
    assert mod.is_police_file("scripts/run_check_complexity.py")
    assert not mod.is_police_file("frontend/src/__tests__/Example.spec.ts")
    assert not mod.is_police_file("frontend/src/lib/api/schema.ts")
    assert not mod.is_police_file("backend/tests/unit/scripts/test_x.py")


def test_no_changed_product_files_is_a_noop(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(mod, "changed_files", lambda repo_root, base: [])

    rc = mod.main([])

    captured = capsys.readouterr()
    assert rc == 0
    assert "nothing to check" in captured.out


def test_main_fails_on_complex_changed_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    source = _complex_python(16)
    target = tmp_path / _PY_REL
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    diff = f"--- a/{_PY_REL}\n+++ b/{_PY_REL}\n@@ -1,1 +1,1 @@\n-def legacy(x: int) -> int:\n+def legacy(x: int) -> int:\n"
    monkeypatch.setattr(mod, "changed_files", lambda repo_root, base: [_PY_REL])
    monkeypatch.setattr(mod, "_base_source", lambda repo_root, base, relpath: None)
    monkeypatch.setattr(mod, "_git", lambda repo_root, *args: subprocess.CompletedProcess(args=[], returncode=0, stdout=diff, stderr=""))

    rc = mod.main(["--repo-root", str(tmp_path)])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err
    assert "legacy" in captured.err
