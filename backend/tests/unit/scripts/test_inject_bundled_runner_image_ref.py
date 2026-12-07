"""Unit tests for ``scripts/inject_bundled_runner_image_ref.py`` (FAR-3045).

The native bundles are built from a tag/ref that does not carry the release
workflow's in-checkout rewrite of ``BUNDLED_RUNNER_IMAGE_REF``. These tests
exercise the REAL helper loaded from the repository script: a valid release pin
is injected, and the placeholder, a wrong repository and a malformed digest are
all rejected (fail closed) rather than baked into a shipped installer.
"""

from __future__ import annotations

import re
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "inject_bundled_runner_image_ref.py"
    if _script_path.exists():
        break
else:  # pragma: no cover - the repository always ships the script
    raise RuntimeError("Could not locate scripts/inject_bundled_runner_image_ref.py")

_loader = SourceFileLoader("inject_bundled_runner_image_ref", str(_script_path))
_module = module_from_spec(spec_from_loader(_loader.name, _loader))
assert _module is not None, "could not build the inject_bundled_runner_image_ref module spec"
sys.modules[_loader.name] = _module
_loader.exec_module(_module)

# The helper imports the sibling gate, so the tests can scope its permitted
# roots without a second copy of the path-traversal logic.
_check_module = sys.modules["scripts.check_released_runner_image_ref"]

_REAL_REF = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "a" * 64
_PLACEHOLDER_REF = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "0" * 64


def _template_source(image_ref: str) -> str:
    return f'OTHER = "keep"\nBUNDLED_RUNNER_IMAGE_REF = "{image_ref}"\nTRAILER = "keep"\n'


def _write_template(tmp_path: Path, image_ref: str) -> Path:
    template = tmp_path / "bundled_runner_template.py"
    template.write_text(_template_source(image_ref), encoding="utf-8")
    return template


def test_inject_replaces_only_the_reference_assignment() -> None:
    injected = _module.inject_image_ref(_template_source(_PLACEHOLDER_REF), _REAL_REF)

    assert f'BUNDLED_RUNNER_IMAGE_REF = "{_REAL_REF}"' in injected
    assert _PLACEHOLDER_REF not in injected
    assert 'OTHER = "keep"' in injected
    assert 'TRAILER = "keep"' in injected


def test_inject_rejects_the_placeholder_and_names_it() -> None:
    with pytest.raises(ValueError, match=_PLACEHOLDER_REF):
        _module.inject_image_ref(_template_source("ignored"), _PLACEHOLDER_REF)


@pytest.mark.parametrize(
    "bad_ref",
    [
        "ghcr.io/farnalabs/farna-control/backend@sha256:" + "a" * 64,
        "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:abc",
        "ghcr.io/farnalabs/farna-control/runner-opencode:latest",
        "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:" + "A" * 64,
    ],
)
def test_inject_rejects_wrong_repository_or_malformed_ref(bad_ref: str) -> None:
    with pytest.raises(ValueError, match=re.escape(bad_ref)):
        _module.inject_image_ref(_template_source(_PLACEHOLDER_REF), bad_ref)


def test_inject_rejects_a_missing_assignment() -> None:
    with pytest.raises(ValueError, match="exactly one BUNDLED_RUNNER_IMAGE_REF"):
        _module.inject_image_ref('SOMETHING_ELSE = "x"\n', _REAL_REF)


def test_inject_rejects_a_duplicated_assignment() -> None:
    source = _template_source(_PLACEHOLDER_REF) + f'BUNDLED_RUNNER_IMAGE_REF = "{_PLACEHOLDER_REF}"\n'
    with pytest.raises(ValueError, match="exactly one BUNDLED_RUNNER_IMAGE_REF"):
        _module.inject_image_ref(source, _REAL_REF)


def test_cli_injects_a_valid_ref_into_the_bundled_template(tmp_path: Path) -> None:
    template = _write_template(tmp_path, _PLACEHOLDER_REF)

    assert _module._main(["--template", str(template), "--image-ref", _REAL_REF]) == 0
    assert f'BUNDLED_RUNNER_IMAGE_REF = "{_REAL_REF}"' in template.read_text(encoding="utf-8")


def test_cli_check_passes_a_real_pin(tmp_path: Path) -> None:
    template = _write_template(tmp_path, _REAL_REF)

    assert _module._main(["--template", str(template), "--check"]) == 0


def test_cli_check_fails_the_placeholder_and_names_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    template = _write_template(tmp_path, _PLACEHOLDER_REF)

    assert _module._main(["--template", str(template), "--check"]) == 1
    assert _PLACEHOLDER_REF in capsys.readouterr().err


def test_cli_fails_when_the_template_is_missing(tmp_path: Path) -> None:
    assert _module._main(["--template", str(tmp_path / "absent.py"), "--check"]) == 1


def _scope_allowed_roots(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Restrict the shared guard to ``root`` so an outside file is provably outside."""
    monkeypatch.setattr(_check_module, "_allowed_input_roots", lambda: (root.resolve(),))


def test_valid_path_inside_permitted_root_still_injects_and_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    template = _write_template(allowed, _PLACEHOLDER_REF)
    _scope_allowed_roots(monkeypatch, allowed)

    assert _module._main(["--template", str(template), "--image-ref", _REAL_REF]) == 0
    assert f'BUNDLED_RUNNER_IMAGE_REF = "{_REAL_REF}"' in template.read_text(encoding="utf-8")
    assert _module._main(["--template", str(template), "--check"]) == 0


def test_absolute_escape_is_rejected_before_reading_or_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    # A VALID real pin: without the guard this would be read (and accepted).
    template = _write_template(outside, _REAL_REF)
    original = template.read_text(encoding="utf-8")
    _scope_allowed_roots(monkeypatch, allowed)

    assert _module._main(["--template", str(template), "--check"]) == 1
    assert "permitted roots" in capsys.readouterr().err
    assert _module._main(["--template", str(template), "--image-ref", _REAL_REF]) == 1
    assert template.read_text(encoding="utf-8") == original


def test_dotdot_traversal_is_rejected_before_reading_or_writing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    template = _write_template(outside, _REAL_REF)
    original = template.read_text(encoding="utf-8")
    _scope_allowed_roots(monkeypatch, allowed)
    escaping = allowed / ".." / "outside" / "bundled_runner_template.py"

    assert _module._main(["--template", str(escaping), "--check"]) == 1
    assert "permitted roots" in capsys.readouterr().err
    assert _module._main(["--template", str(escaping), "--image-ref", _REAL_REF]) == 1
    assert template.read_text(encoding="utf-8") == original


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs elevated privileges on Windows")
def test_symlink_escape_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _write_template(outside, _REAL_REF)
    link = allowed / "bundled_runner_template.py"
    link.symlink_to(target)
    _scope_allowed_roots(monkeypatch, allowed)

    assert _module._main(["--template", str(link), "--check"]) == 1
    assert "permitted roots" in capsys.readouterr().err
