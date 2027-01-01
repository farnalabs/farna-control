from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest


def fake_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    module_name: str = "gate_probe_mod",
) -> types.SimpleNamespace:
    path = tmp_path / f"{module_name}.py"
    path.write_text(source, encoding="utf-8")
    mod = types.ModuleType(module_name)
    mod.__file__ = str(path)
    monkeypatch.setitem(sys.modules, module_name, mod)
    obj = types.SimpleNamespace(__module__=module_name)
    return types.SimpleNamespace(node=types.SimpleNamespace(obj=obj))
