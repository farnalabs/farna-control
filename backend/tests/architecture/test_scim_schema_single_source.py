"""Architecture test: every SCIM URN comes from the schema registry (FAR-3220).

FAR-3220 made :mod:`farna.scim.schema` the single description of the SCIM
attributes and schema URNs this install understands, so the filter parser, the
PATCH engine, discovery and validation cannot disagree with the serialisers
about them.

That guarantee is only as good as its weakest literal: a route that spells
``urn:ietf:params:scim:...`` itself re-introduces a second source of truth and
starts to drift from the registry the next time either side changes. This
guard scans the shipped backend for a SCIM URN outside the registry module, so
re-hardcoding one fails a pipeline instead of quietly forking the schema.

It is a structural check, not a conformance test: it never starts an app and
never reads a database.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "backend" / "src"
REGISTRY = SRC_ROOT / "farna" / "scim" / "schema.py"

#: The common prefix of every SCIM 2.0 identifier (schema URNs and the
#: protocol-message URNs the routes emit).
SCIM_URN_PREFIX = "urn:ietf:params:scim"


def _shipped_modules() -> list[Path]:
    return sorted(path for path in SRC_ROOT.rglob("*.py") if "__pycache__" not in path.parts)


def test_the_registry_module_exists() -> None:
    assert REGISTRY.is_file(), f"the SCIM schema registry is missing at {REGISTRY}"


def test_only_the_registry_module_declares_a_scim_urn() -> None:
    offenders = [path.relative_to(REPO_ROOT).as_posix() for path in _shipped_modules() if path != REGISTRY and SCIM_URN_PREFIX in path.read_text(encoding="utf-8")]
    assert not offenders, "SCIM URNs must come from farna/scim/schema.py, not be re-declared in shipped code: " + ", ".join(offenders)
