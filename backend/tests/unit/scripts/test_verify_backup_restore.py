"""Unit tests for the nightly backup/restore gate's own control logic (FAR-2799).

The gate is ``scripts/verify_backup_restore.py``. Its legs need a real Postgres,
but the two pieces that decide whether the gate is TRUSTWORTHY do not:

* the step ledger - a leg that never ran must fail the gate instead of leaving
  its verification silently undone while the run still reports success;
* the role split - the restore's posture step must be pointed at the
  least-privilege application role, never at the privileged admin connection.
  Pointing both at the superuser is the FAR-2799 wiring that made the posture
  step "configure" the superuser as the app role.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "verify_backup_restore.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/verify_backup_restore.py)")

# Loaded by path (not `scripts.verify_backup_restore`): `backend/scripts` is on
# sys.path first and claims the `scripts` package name, the same reason
# test_restore_helpers.py loads its script by path.
_loader = SourceFileLoader("verify_backup_restore_gate_test", str(_script_path))
mod = module_from_spec(spec_from_loader("verify_backup_restore_gate_test", _loader))
_loader.exec_module(mod)

_ADMIN_URL = "postgresql://farna_control_test:farna_control_test@localhost:5432/farna_control_test"


def _enter_leg(ledger: Any, key: str) -> None:
    with ledger.leg(key):
        pass


def _run_all(ledger: Any) -> None:
    for key, _ in mod._LEGS:
        _enter_leg(ledger, key)


def test_a_complete_ledger_passes(capsys: pytest.CaptureFixture[str]) -> None:
    ledger = mod._GateLedger()
    _run_all(ledger)

    ledger.assert_all_ran()

    out = capsys.readouterr().out
    assert f"All {len(mod._LEGS)} gate legs executed and passed." in out


def test_each_leg_reports_completion_not_only_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The evidence must name a leg PASSED, so a marker cannot read as success."""
    ledger = mod._GateLedger((("only", "The only leg"),))
    with ledger.leg("only"):
        pass

    out = capsys.readouterr().out
    assert "[1/1] The only leg" in out
    assert "[1/1] PASSED: The only leg" in out


def test_a_skipped_leg_fails_the_gate(capsys: pytest.CaptureFixture[str]) -> None:
    """A leg that never executed must fail the gate, naming what was skipped."""
    ledger = mod._GateLedger()
    for key, _ in mod._LEGS:
        if key == "forward-drift":
            continue
        with ledger.leg(key):
            pass

    with pytest.raises(SystemExit) as exit_info:
        ledger.assert_all_ran()

    captured = capsys.readouterr()
    assert exit_info.value.code == 1
    assert "SKIPPED" in captured.err
    assert "forward-drift" in captured.err
    assert f"{len(mod._LEGS) - 1}/{len(mod._LEGS)} gate legs executed" in captured.err
    assert "GATE PASSED" not in captured.out
    assert "All" not in captured.out


def test_a_leg_whose_body_raises_is_not_counted() -> None:
    """A leg that started but raised is not a leg that ran."""
    ledger = mod._GateLedger()
    with pytest.raises(RuntimeError, match="boom"), ledger.leg("databases"):
        raise RuntimeError("boom")

    with pytest.raises(SystemExit):
        ledger.assert_all_ran()


def test_an_unknown_leg_fails_loudly() -> None:
    ledger = mod._GateLedger()
    with pytest.raises(SystemExit) as exit_info:
        _enter_leg(ledger, "not-a-leg")

    assert exit_info.value.code == 1


def test_a_leg_cannot_complete_twice() -> None:
    ledger = mod._GateLedger()
    _enter_leg(ledger, "databases")
    with pytest.raises(SystemExit) as exit_info:
        _enter_leg(ledger, "databases")

    assert exit_info.value.code == 1


def test_app_role_url_is_the_least_privilege_app_role_on_the_target() -> None:
    app_url = mod._app_role_url(_ADMIN_URL)

    assert mod._url_role(app_url) == mod._APP_ROLE
    assert f":{mod._APP_ROLE_PASSWORD}@" in app_url
    assert app_url.endswith("/farna_control_test")
    assert "localhost:5432" in app_url


def test_app_role_url_never_collapses_onto_the_admin_role() -> None:
    app_url = mod._app_role_url(_ADMIN_URL)

    assert mod._url_role(app_url) != mod._url_role(_ADMIN_URL)


def test_gate_refuses_the_application_role_as_the_admin_connection(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The FAR-2799 wiring must be refused at gate runtime, not just in CI."""
    monkeypatch.setattr(mod, "_check_client_tools", lambda: None)
    monkeypatch.setattr(mod, "_assert_role_reset_allowed", lambda *_a, **_k: None)
    monkeypatch.setattr(mod, "_head_revision", lambda: "head")
    monkeypatch.setattr(mod, "_parent_revision", lambda _head: "parent")

    with pytest.raises(SystemExit) as exit_info:
        mod.main(["--database-url", f"postgresql://{mod._APP_ROLE}:apppass@localhost:5432/farna_control_test"])

    assert exit_info.value.code == 1
    assert "privileged admin connection" in capsys.readouterr().err


def test_forward_drift_restore_hands_the_posture_step_the_app_role(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_invoke_cli", calls.append)
    app_url = mod._app_role_url(_ADMIN_URL)

    mod._restore_pre_upgrade_snapshot(_ADMIN_URL, app_url, tmp_path)

    argv = calls[0]
    assert argv[argv.index("--app-db-url") + 1] == app_url
