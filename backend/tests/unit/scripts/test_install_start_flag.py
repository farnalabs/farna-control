"""FAR-3029 — the Linux installer's opt-in ``--start`` post-install step.

``scripts/install.sh`` grew a ``--start`` flag: after a successful install it
runs the freshly installed shim as ``farna-control start --detach`` once, so the
UI URL is printed. It is never automatic, and a start failure must WARN and
still exit 0 (the install itself succeeded). The installer also always points at
``farna-control service install`` for a persistent service.

These text pins run on every host. The end-to-end execution (running the real
installer with ``--start`` against a recording launcher) lives beside the
installer's other execution tests in ``test_install_activation_file.py``, which
is Linux-only because ``install.sh`` refuses non-Linux hosts by design.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"


def _text() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def test_usage_documents_the_start_flag() -> None:
    text = _text()
    assert "--start" in text
    assert "start\n                           --detach" in text or "start --detach" in text


def test_start_flag_sets_the_opt_in_variable() -> None:
    text = _text()
    assert "START_AFTER_INSTALL=0" in text
    assert "START_AFTER_INSTALL=1" in text


def test_start_runs_the_installed_shim_with_detach() -> None:
    text = _text()
    assert '"${shim}" start --detach' in text


def test_a_start_failure_warns_but_does_not_fail_the_install() -> None:
    text = _text()
    assert "the install itself succeeded" in text
    assert "farna-control start --detach" in text


def test_summary_always_points_at_service_install() -> None:
    assert "farna-control service install" in _text()
