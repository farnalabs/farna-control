"""Reuse the expand-only migration gate to label migrations (FAR-3138).

The upgrade preflight must say, for every migration a release would run, whether
it is additive or non-additive, and why. It does not re-implement that judgement:
it loads the repository's migration gate and the release-stop generator - the
same pair that produced :mod:`farna.schema_release.record` - and asks them.

* ``scripts/migration_gate.py`` imports each migration and runs its ``upgrade()``
  against a recording stand-in for ``alembic.op``. No database, no Alembic
  environment: it reads the structured operation objects and the annotated raw
  SQL.
* ``scripts/generate_schema_release_stops.py`` is what turns the gate's raw
  violations into the additive/non-additive decision the ``record`` encodes. Its
  ``_kind_for_violation`` is the load-bearing rule: an unannotated raw
  ``op.execute`` with no contraction token is additive SQL the gate cannot model,
  not an upgrade stop. Reusing that filter keeps this preflight and the ``record``
  in agreement by construction - a migration the record does not list as a stop
  is not reported here as non-additive on the annotation-only false positive.

Both are repository scripts, not packaged modules. When they are absent (the
Docker image and the native bundle ship ``backend/src`` only) the classifier
raises :class:`ClassifierUnavailableError`; the caller reports the classification as
unavailable and never guesses "additive". Point ``FARNA_CONTROL_MIGRATION_GATE``
at ``scripts/migration_gate.py`` to resolve the pair from an unusual layout.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

#: Environment override naming the gate script (its directory must also hold
#: ``generate_schema_release_stops.py``).
_GATE_ENV = "FARNA_CONTROL_MIGRATION_GATE"

#: Module name the loaded generator is registered under (stable for reuse).
_GENERATOR_MODULE_NAME = "farna_schema_release_stop_generator"

#: Directory name holding the two repository scripts.
_SCRIPTS_DIRNAME = "scripts"

#: ``schema_release/migration_classifier.py`` -> repo/bundle root is parents[4].
_PACKAGE_DEPTH_TO_ROOT = 4


class ClassifierUnavailableError(RuntimeError):
    """The repository classifier scripts are not present in this artefact."""


@dataclass(frozen=True)
class MigrationImpact:
    """One migration's additive/non-additive verdict.

    ``additive`` is ``False`` only for a genuine non-additive change; ``reason``
    then names the kind and the plain-language consequence. An additive
    migration carries an empty ``reason``.
    """

    revision: str
    path: str
    additive: bool
    reason: str


_cached_generator: ModuleType | None = None


def _candidate_script_dirs() -> list[Path]:
    """Directories that may hold ``migration_gate.py`` and the generator."""
    dirs: list[Path] = []
    override = os.environ.get(_GATE_ENV, "").strip()
    if override:
        dirs.append(Path(override).resolve().parent)
    here = Path(__file__).resolve()
    if len(here.parents) > _PACKAGE_DEPTH_TO_ROOT:
        dirs.append(here.parents[_PACKAGE_DEPTH_TO_ROOT] / _SCRIPTS_DIRNAME)
    dirs.append(Path.cwd() / _SCRIPTS_DIRNAME)
    return dirs


def _load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ClassifierUnavailableError(f"cannot build an import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # a broken/unimportable classifier is "cannot check"
        sys.modules.pop(name, None)
        raise ClassifierUnavailableError(f"cannot load the migration classifier from {path}: {exc}") from exc
    return module


def _generator_module() -> ModuleType:
    """Load (once) ``generate_schema_release_stops.py``, which owns the gate."""
    global _cached_generator
    if _cached_generator is not None:
        return _cached_generator
    tried: list[str] = []
    for directory in _candidate_script_dirs():
        gate_path = directory / "migration_gate.py"
        generator_path = directory / "generate_schema_release_stops.py"
        tried.append(str(directory))
        if gate_path.is_file() and generator_path.is_file():
            _cached_generator = _load_module(generator_path, _GENERATOR_MODULE_NAME)
            return _cached_generator
    raise ClassifierUnavailableError("the migration classifier scripts (migration_gate.py, generate_schema_release_stops.py) are not available; looked in: " + ", ".join(tried))


def classify_migration(path: Path) -> MigrationImpact:
    """Classify one migration file, reusing the repository gate + generator.

    ``additive`` is decided exactly as the committed ``record`` was generated: a
    gate violation is a stop only when the generator's ``_kind_for_violation``
    maps it to a kind (an annotation-only raw ``op.execute`` maps to ``None``).
    """
    generator = _generator_module()
    gate = generator.GATE
    try:
        revision, ops = gate._run_upgrade(path)
    except Exception as exc:  # fail closed: an unrunnable upgrade is not additive
        return MigrationImpact(
            revision=path.stem,
            path=str(path),
            additive=False,
            reason=f"the gate could not execute upgrade(): {type(exc).__name__}: {exc}",
        )
    violations = gate.classify_ops(ops, revision)
    sql_texts, sql_by_line = generator._sql_texts(ops)
    kinds = [kind for violation in violations if (kind := generator._kind_for_violation(violation, sql_texts, sql_by_line, ops)) is not None]
    ordered = generator._ordered_kinds(kinds)
    if not ordered:
        return MigrationImpact(revision=revision, path=str(path), additive=True, reason="")
    summary = "; ".join(generator._KIND_SUMMARY[kind] for kind in ordered)
    return MigrationImpact(revision=revision, path=str(path), additive=False, reason=f"{', '.join(ordered)}: {summary}")


def classify_migrations(paths: list[Path]) -> tuple[MigrationImpact, ...]:
    """Classify each migration in *paths*; raises :class:`ClassifierUnavailableError`."""
    return tuple(classify_migration(path) for path in paths)
