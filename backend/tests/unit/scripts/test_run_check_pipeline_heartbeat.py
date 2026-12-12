"""Unit tests for ``scripts/run_check_pipeline_heartbeat.py``.

The wrapper is what pre-commit invokes (the commit-time heartbeat gate), so its
exit contract - 0 when the manifest matches the ``schedule:`` tree, 1 when it
does not or an artefact cannot be read - is what the hook depends on. These
tests pin that contract with a fake checker; the check itself is exercised in
``test_check_pipeline_heartbeat.py``.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest

for parent in Path(__file__).resolve().parents:
    _script_path = parent / "scripts" / "run_check_pipeline_heartbeat.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_check_pipeline_heartbeat.py)")

_loader = SourceFileLoader("run_check_pipeline_heartbeat", str(_script_path))
mod = module_from_spec(spec_from_loader("run_check_pipeline_heartbeat", _loader))
_loader.exec_module(mod)


class _FakeManifestError(ValueError):
    """Stands in for the checker's ``ManifestError`` so the except clause matches."""


def _fake_checker(problems: list[str] | None = None, error: Exception | None = None) -> Any:
    """A checker whose ``verify_manifest_against_tree`` returns or raises on cue."""

    class _FakeChecker:
        ManifestError = _FakeManifestError

        def verify_manifest_against_tree(self, root: Any) -> list[str]:
            if error is not None:
                raise error
            return problems or []

    return _FakeChecker()


def _use_fake_checker(monkeypatch: pytest.MonkeyPatch, checker: Any) -> None:
    monkeypatch.setattr(mod, "_load_checker", lambda: checker)
    # main() chdirs to REPO_ROOT as a convenience for a manual run; a no-op keeps
    # the test process's working directory stable.
    monkeypatch.setattr(mod.os, "chdir", lambda _path: None)


def test_main_returns_zero_when_the_tree_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_fake_checker(monkeypatch, _fake_checker(problems=[]))
    assert mod.main() == 0


def test_main_returns_one_when_the_tree_disagrees(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _use_fake_checker(monkeypatch, _fake_checker(problems=["missing manifest entry for new.yml: ..."]))
    assert mod.main() == 1
    err = capsys.readouterr().err
    assert "disagree" in err
    assert "missing manifest entry" in err


def test_main_returns_one_when_the_manifest_is_malformed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _use_fake_checker(monkeypatch, _fake_checker(error=_FakeManifestError("bad manifest")))
    assert mod.main() == 1
    assert "could not be checked" in capsys.readouterr().err


def test_main_returns_one_when_an_artefact_cannot_be_read(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _use_fake_checker(monkeypatch, _fake_checker(error=OSError("permission denied")))
    assert mod.main() == 1
    assert "could not be checked" in capsys.readouterr().err
