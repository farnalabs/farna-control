"""Architecture guard: the decision-model class phrase stays on its own backing.

ADR 066 §0 confines the phrase "System One" to the decision-model label
composition in ``typed_judge/naming.py``. No other source file may name it, and
no source line may combine it with a generative-LLM provider name, because a
model-backed judge must never be presented as a calibrated decision model.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.unit._source_scan import iter_source_text

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "farna"
_NAMING_FILE = "core/check_engine/typed_judge/naming.py"
_SYSTEM_ONE = re.compile(r"system\s+one", re.IGNORECASE)
_PROVIDER_NAME = re.compile(r"anthropic|openai|claude|gpt|gemini", re.IGNORECASE)


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _files_naming_the_class(source_root: Path = _SOURCE) -> list[str]:
    return [_relative(path, source_root) for path, text in iter_source_text(source_root) if _SYSTEM_ONE.search(text)]


def _provider_combination_lines(source_root: Path = _SOURCE) -> list[str]:
    offenders: list[str] = []
    for path, text in iter_source_text(source_root):
        for line_number, line in enumerate(text.splitlines(), start=1):
            if _SYSTEM_ONE.search(line) and _PROVIDER_NAME.search(line):
                offenders.append(f"{_relative(path, source_root)}:{line_number}")
    return offenders


def test_only_the_naming_module_names_the_decision_model_class() -> None:
    files = _files_naming_the_class()

    assert files
    assert files == [_NAMING_FILE]


def test_no_source_line_combines_the_class_phrase_with_a_model_provider() -> None:
    offenders = _provider_combination_lines()

    assert not offenders, "mixed decision-model and LLM labels: " + ", ".join(offenders)


def test_the_guard_detects_a_stray_file_and_a_provider_combination(tmp_path: Path) -> None:
    stray = tmp_path / "stray.py"
    stray.write_text('"""Uses the System One model phrase outside naming."""\n', encoding="utf-8")
    mixed = tmp_path / "mixed.py"
    mixed.write_text('LABEL = "System One via Claude"\n', encoding="utf-8")

    naming_files = _files_naming_the_class(tmp_path)
    combined = _provider_combination_lines(tmp_path)

    assert "stray.py" in naming_files
    assert "mixed.py" in naming_files
    assert len(combined) == 1
    assert combined[0].startswith("mixed.py:")
