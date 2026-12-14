"""Unit tests for scripts/run_check_ticket_id_comments.py (FAR-3191).

The guard is a shrink-only ratchet: the current ``(file, ticket-id)`` pairs are
frozen in a baseline, and the checker fails only when a NEW bracketed ticket id
appears in a production comment or docstring. These tests drive the real
``main`` against a temp tree with a re-pointed ``REPO_ROOT`` / ``SCAN_ROOTS`` /
``BASELINE_PATH`` (the same seam the sibling script tests use).
"""

from __future__ import annotations

import re
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_check_ticket_id_comments.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_check_ticket_id_comments.py)")

_loader = SourceFileLoader("run_check_ticket_id_comments", str(script_path))
mod = module_from_spec(spec_from_loader("run_check_ticket_id_comments", _loader))
# dataclasses resolves a class's module through sys.modules during decoration,
# so the loaded module must be registered before it is executed.
sys.modules[_loader.name] = mod
_loader.exec_module(mod)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _point_at(tmp_path: Path, monkeypatch) -> Path:
    """Re-point the module at a temp tree with backend/src and frontend/src roots."""
    backend_src = tmp_path / "backend" / "src"
    frontend_src = tmp_path / "frontend" / "src"
    monkeypatch.setattr(mod, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(mod, "SCAN_ROOTS", [backend_src, frontend_src])
    monkeypatch.setattr(mod, "BASELINE_PATH", tmp_path / "baseline.txt")
    return tmp_path


def _baseline(*entries: str) -> str:
    return "".join(f"{entry}\n" for entry in entries)


def test_clean_file_passes(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "# A plain comment with no ticket id.\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_new_bracketed_ticket_id_in_comment_fails(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "# Fixed the retry loop (FAR-9999).\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    err = capsys.readouterr().err
    assert "FAR-9999" in err
    assert "mod.py:1" in err


def test_new_bracketed_ticket_id_in_docstring_fails(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", '"""Module doc (FAR-9999)."""\n\nVALUE = 1\n')
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    assert "FAR-9999" in capsys.readouterr().err


def test_ticket_id_frozen_in_baseline_passes(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "# Legacy note (FAR-1234).\n")
    _write(tmp_path / "baseline.txt", _baseline("backend/src/pkg/mod.py\tFAR-1234"))

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_adr_reference_is_not_a_ticket_id(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(
        tmp_path / "backend/src/pkg/mod.py",
        '"""Explains the layering (ADR 047) and (ADR-058)."""\n\n# See (ADR 12) too.\n',
    )
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_ticket_id_in_code_string_is_not_a_comment(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(
        tmp_path / "backend/src/pkg/mod.py",
        'ERROR_MESSAGE = "the request failed (FAR-9999)"\n\n\ndef handler() -> str:\n    return "boom (FAR-9999)"\n',
    )
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_frontend_line_comment_is_scanned(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "frontend/src/stores/thing.ts", "// persist the target (FAR-9999)\nexport const x = 1;\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    assert "FAR-9999" in capsys.readouterr().err


def test_frontend_url_in_string_is_not_a_comment(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "frontend/src/lib/api.ts", 'export const base = "https://example.com/api";\n')
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_frontend_block_comment_is_scanned(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "frontend/src/stores/thing.ts", "/* retired path (FAR-9999) */\nexport const x = 1;\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    assert "FAR-9999" in capsys.readouterr().err


def test_frontend_division_is_not_a_comment(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "frontend/src/lib/math.ts", "export const ratio = total / count;\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_vue_html_comment_is_scanned(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(
        tmp_path / "frontend/src/views/Home.vue",
        "<template>\n  <!-- legacy wrapper (FAR-9999) -->\n  <div />\n</template>\n",
    )
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    assert "FAR-9999" in capsys.readouterr().err


def test_migrations_are_excluded(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/farna/db/migrations/versions/0001_x.py", "# schema change (FAR-9999)\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_colocated_tests_are_excluded(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "frontend/src/__tests__/Thing.spec.ts", "// assertion (FAR-9999)\n")
    _write(tmp_path / "frontend/src/Widget.spec.ts", "// assertion (FAR-9999)\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 0
    assert "clean" in capsys.readouterr().err


def test_update_baseline_freezes_current_tree(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "# Fixed it (FAR-9999).\n")
    baseline_path = tmp_path / "baseline.txt"

    assert mod.main(["--update-baseline"]) == 0
    assert "backend/src/pkg/mod.py\tFAR-9999" in baseline_path.read_text(encoding="utf-8")
    capsys.readouterr()
    assert mod.main([]) == 0


def test_unparseable_python_tokenization_fails_closed(tmp_path, monkeypatch, capsys):
    """A file whose tokenizer fails is reported, not silently skipped (FAR-3191)."""
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", 'VALUE = """unterminated\n')
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    err = capsys.readouterr().err
    assert "cannot tokenize" in err
    assert "mod.py" in err


def test_unparseable_python_parse_fails_closed(tmp_path, monkeypatch, capsys):
    """A file that tokenizes but will not parse is reported, not skipped (FAR-3191)."""
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "VALUE = 1 +\n")
    _write(tmp_path / "baseline.txt", "")

    assert mod.main([]) == 1
    err = capsys.readouterr().err
    assert "cannot parse" in err
    assert "mod.py" in err


def test_update_baseline_refuses_unparseable_source(tmp_path, monkeypatch, capsys):
    """--update-baseline must not write a partial baseline from an unscannable tree."""
    _point_at(tmp_path, monkeypatch)
    _write(tmp_path / "backend/src/pkg/mod.py", "VALUE = 1 +\n")

    assert mod.main(["--update-baseline"]) == 1
    assert "cannot parse" in capsys.readouterr().err


def test_repository_tree_has_no_new_bracketed_ticket_ids(capsys):
    """The real guard, over the real tree, reports no NEW bracketed ticket id.

    End-to-end proof for the pre-commit gate: this runs the same ``main()`` path
    the hook runs - the real ``backend/src`` and ``frontend/src`` trees against
    the committed baseline, using the module's real defaults (no monkeypatch, no
    re-pointed temp tree). If a bracketed ticket id is reintroduced into a
    production comment or docstring it becomes a NEW ``(file, id)`` pair,
    ``main`` returns 1, and this test fails.

    The non-vacuous guards matter: an empty scan (wrong root or suffix set)
    would return 0 without proving anything, so the production file set and the
    reported occurrence count are asserted non-empty. The scan is the checker's
    real cost (~1400 files), so ``main`` is invoked exactly once here.
    """
    files = mod.iter_scan_files()
    assert files, "the ticket-id guard found no production source files to scan"
    assert mod._load_baseline(mod.BASELINE_PATH), "the committed baseline is empty; the ratchet has nothing to compare"

    assert mod.main([]) == 0

    err = capsys.readouterr().err
    assert "no new bracketed ticket ids" in err
    occurrence_count = re.search(r"(\d+) occurrence\(s\)", err)
    assert occurrence_count is not None
    assert int(occurrence_count.group(1)) > 0


def test_parse_baseline_rejects_malformed_entry():
    with pytest.raises(ValueError, match="malformed entry"):
        mod.parse_baseline("not a tab separated line\n", source="baseline.txt")


def test_parse_baseline_rejects_non_ticket_id():
    with pytest.raises(ValueError, match="not a Linear ticket id"):
        mod.parse_baseline("backend/src/pkg/mod.py\tADR-047\n", source="baseline.txt")


def test_graph_validator_comment_ids_are_all_baselined():
    """graph_validator/__init__.py carries no bracketed ticket id outside the baseline.

    Regression proof for de-bracketing the drifted ticket ids in this module: the
    file is scanned through the checker's own file scanner and every id it finds
    must already be frozen in the shrink-only baseline. Reintroducing a bracketed
    id there becomes a pair the baseline does not hold, so this fails.
    """
    rel = "backend/src/farna/core/graph_validator/__init__.py"
    path = Path(mod.REPO_ROOT) / rel
    baselined = {ticket for relpath, ticket in mod._load_baseline(mod.BASELINE_PATH) if relpath == rel}
    found = {occurrence.ticket for occurrence in mod.scan_file(path)}
    assert found <= baselined, f"bracketed ticket id(s) outside the baseline in {rel}: {sorted(found - baselined)}"


def test_launcher_entry_comment_ids_are_all_baselined():
    """launcher/entry.py carries no bracketed ticket id outside the baseline.

    Regression proof for de-bracketing the drifted ticket ids in this module: the
    file is scanned through the checker's own file scanner and every id it finds
    must already be frozen in the shrink-only baseline. Reintroducing a bracketed
    id there becomes a pair the baseline does not hold, so this fails.
    """
    rel = "backend/src/farna/launcher/entry.py"
    path = Path(mod.REPO_ROOT) / rel
    baselined = {ticket for relpath, ticket in mod._load_baseline(mod.BASELINE_PATH) if relpath == rel}
    found = {occurrence.ticket for occurrence in mod.scan_file(path)}
    assert found <= baselined, f"bracketed ticket id(s) outside the baseline in {rel}: {sorted(found - baselined)}"
