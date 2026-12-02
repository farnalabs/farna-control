"""FAR-2986 follow-up: ``upgrade._alembic_heads`` resolves the INSTALL, not the CWD.

``_alembic_heads`` reads the OLD runtime's code heads, and the native installer
runs that helper from whatever directory the operator happens to be in. Built
from ``alembic.ini`` alone, the ``Config`` inherited that file's RELATIVE
``script_location``, so alembic resolved ``src/farna/db/migrations`` against the
working directory and raised ``Path doesn't exist`` - which the resolver turned
into ``["unknown"]``, silently making the pending-migration decision undecidable.

These tests pin the two halves of the fix:

* a working directory OUTSIDE the install still resolves that install's heads
  (the behavioural contract - this is the assertion the old construction fails);
* the resolver delegates to the shared
  :func:`farna.db.health_checks.build_alembic_config`, so the install-anchored
  resolution cannot be re-duplicated here and drift from the boot fast-path.
"""

from __future__ import annotations

from pathlib import Path

from farna.db import health_checks
from farna.launcher import upgrade as upgrade_module

#: A revision id no real migration tree ships, so a stray parse of the repo's
#: own tree can never satisfy the assertion by coincidence.
_FAKE_HEAD = "c0ffee1234"


def _build_fake_install(root: Path) -> tuple[Path, Path]:
    """A minimal install tree laid out exactly like a shipped bundle.

    Returns the (launcher module file, health-checks module file) paths, so the
    caller can point each module's ``__file__`` at the simulated install and the
    module-relative lookups land in it.
    """
    backend = root / "backend"
    migrations = backend / "src" / "farna" / "db" / "migrations"
    (migrations / "versions").mkdir(parents=True)
    (migrations / "versions" / "0001_init.py").write_text(
        f"revision = {_FAKE_HEAD!r}\ndown_revision = None\nbranch_labels = None\ndepends_on = None\n",
        encoding="utf-8",
    )
    # ``script_location`` stays RELATIVE, exactly as the shipped alembic.ini
    # records it - that is the value that made the resolver cwd-dependent.
    (backend / "alembic.ini").write_text("[alembic]\nscript_location = src/farna/db/migrations\n", encoding="utf-8")

    launcher_dir = backend / "src" / "farna" / "launcher"
    launcher_dir.mkdir(parents=True)
    module_file = launcher_dir / "upgrade.py"
    module_file.write_text("", encoding="utf-8")

    health_module = backend / "src" / "farna" / "db" / "health_checks.py"
    health_module.write_text("", encoding="utf-8")
    return module_file, health_module


def test_heads_resolve_from_a_working_directory_outside_the_install(tmp_path: Path, monkeypatch) -> None:
    """The heads of the INSTALL are read even when cwd is somewhere else."""
    module_file, health_module = _build_fake_install(tmp_path)
    monkeypatch.setattr(upgrade_module, "__file__", str(module_file))
    # The install-anchored ini lookup lives in the shared helper, so the
    # simulated install must own that module's __file__ too.
    monkeypatch.setattr(health_checks, "__file__", str(health_module))

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert upgrade_module._alembic_heads() == [_FAKE_HEAD]


def test_heads_delegate_to_the_shared_install_anchored_config(monkeypatch) -> None:
    """The resolver reuses the shared helper instead of rebuilding a Config."""
    calls: list[Path | None] = []
    real_build = health_checks.build_alembic_config

    def _record(alembic_ini: Path | None = None) -> object:
        calls.append(alembic_ini)
        return real_build(alembic_ini)

    monkeypatch.setattr(health_checks, "build_alembic_config", _record)

    heads = upgrade_module._alembic_heads()

    # No argument: the helper's own module-relative ini lookup decides the
    # install, so no caller can pass a cwd-relative path back in.
    assert calls == [None]
    assert "unknown" not in heads
