"""Architecture guard: the supported PostgreSQL range stays one consistent story.

FAR-2867 widened the supported database beyond PostgreSQL 16 to the tested range
16, 17 and 18. The range is stated authoritatively in
``docs/system-requirements.md``; this test keeps every surface that names or
pins a PostgreSQL version in agreement with it:

- the authoritative docs (range stated, ``16 only`` claim gone, config reference
  links through to the authority);
- the nightly supported-version matrix (a job runs 16, 17 and 18, and it is a
  scheduled/dispatch workflow, never a per-PR one);
- the image tag the matrix aliases its target major under equals the tag the
  integration fixture actually pulls, so the matrix cannot silently test 16
  while labelling itself 18;
- Renovate holds ``postgres`` to the range instead of disabling a major bump
  outright, so an in-range bump is reviewed and an out-of-range one is never
  proposed;
- every Compose file and every workflow that pins a ``postgres:<major>`` image
  sits inside the range;
- the bundled native PostgreSQL major is inside the range and still matches the
  root Compose major (``bundle-release.yml``'s parity assertion).

A drift in any of these is a silently wrong support claim, so it fails here
rather than after a customer install.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

# Repo root (four levels up from tests/architecture/ -> tests/ -> backend/ -> repo root).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# The one authoritative range. If this changes, every surface below must change
# with it.
_SUPPORTED_MAJORS = ("16", "17", "18")
_SUPPORTED_RANGE_TEXT = "PostgreSQL 16, 17 and 18"

_SYSTEM_REQUIREMENTS = _REPO_ROOT / "docs" / "system-requirements.md"
_CONFIGURATION_REFERENCE = _REPO_ROOT / "docs" / "configuration-reference.md"
_MATRIX_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "postgres-version-matrix.yml"
_CONFTEST = _REPO_ROOT / "backend" / "tests" / "integration" / "conftest.py"
_RENOVATE = _REPO_ROOT / "renovate.json"
_BUNDLE_PINS = _REPO_ROOT / "scripts" / "bundle-versions.env"

_COMPOSE_FILES = (
    _REPO_ROOT / "docker-compose.yml",
    _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml",
    _REPO_ROOT / "deploy" / "compose" / "docker-compose.test.yml",
)

_POSTGRES_MAJOR = re.compile(r"postgres:(\d+)")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _compose_postgres_majors() -> dict[Path, str]:
    """Map each Compose file to the major from its ``postgres:<major>`` image."""
    majors: dict[Path, str] = {}
    for path in _COMPOSE_FILES:
        match = _POSTGRES_MAJOR.search(_read(path))
        assert match is not None, f"{path.relative_to(_REPO_ROOT)} does not pin a postgres:<major> image"
        majors[path] = match.group(1)
    return majors


def test_system_requirements_states_the_authoritative_range() -> None:
    text = _read(_SYSTEM_REQUIREMENTS)
    assert _SUPPORTED_RANGE_TEXT in text
    assert "authoritative" in text.lower()
    for major in _SUPPORTED_MAJORS:
        assert major in text


def test_configuration_reference_drops_the_single_major_claim_and_links_out() -> None:
    text = _read(_CONFIGURATION_REFERENCE)
    assert "PostgreSQL 16 is the only supported" not in text
    assert _SUPPORTED_RANGE_TEXT in text
    assert "(./system-requirements.md)" in text


def test_matrix_workflow_runs_every_supported_major_on_a_schedule() -> None:
    text = _read(_MATRIX_WORKFLOW)
    # Raw-text checks: PyYAML resolves bare `on:` to the boolean True key.
    assert "schedule:" in text
    assert "workflow_dispatch:" in text
    data = yaml.safe_load(text)
    matrix = data["jobs"]["integration"]["strategy"]["matrix"]
    assert matrix["pg"] == list(_SUPPORTED_MAJORS)
    # fail-fast false so one red major cannot hide the others.
    assert data["jobs"]["integration"]["strategy"]["fail-fast"] is False


def test_matrix_alias_tag_matches_the_suite_image() -> None:
    """The matrix re-tags its target major under the tag the fixture pins.

    If either side drifts, the suite would run the wrong server while the job
    label claims a supported major - the exact silent gap this guards.
    """
    workflow = _read(_MATRIX_WORKFLOW)
    conftest = _read(_CONFTEST)

    alias_match = re.search(r'pinned="(postgres:[^"]+)"', workflow)
    assert alias_match is not None, "matrix workflow no longer defines the `pinned=` alias tag"
    fixture_match = re.search(r'PostgresContainer\(\s*"([^"]+)"', conftest, re.DOTALL)
    assert fixture_match is not None, "integration conftest no longer pins a PostgresContainer image"
    assert alias_match.group(1) == fixture_match.group(1)


def test_renovate_holds_postgres_to_the_range_for_review() -> None:
    data = json.loads(_read(_RENOVATE))
    postgres_rules = [rule for rule in data["packageRules"] if "postgres" in rule.get("matchPackageNames", []) and "major" in rule.get("matchUpdateTypes", [])]
    assert postgres_rules, "renovate.json has no postgres major rule - the range hold was deleted, not replaced"
    rule = postgres_rules[0]
    assert rule["allowedVersions"] == ">=16 <19"
    assert rule.get("automerge") is False
    # The hold must not have been reverted to an outright disable.
    assert rule.get("enabled", True) is not False


def test_every_compose_pin_is_inside_the_range() -> None:
    majors = _compose_postgres_majors()
    for path, major in majors.items():
        assert major in _SUPPORTED_MAJORS, f"{path.relative_to(_REPO_ROOT)} pins postgres:{major}, outside {_SUPPORTED_MAJORS}"


def test_every_workflow_postgres_pin_is_inside_the_range() -> None:
    for path in sorted((_REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        for major in _POSTGRES_MAJOR.findall(_read(path)):
            assert major in _SUPPORTED_MAJORS, f"{path.name} pins postgres:{major}, outside {_SUPPORTED_MAJORS}"


def test_native_bundle_pin_is_inside_the_range_and_matches_root_compose() -> None:
    pins = _read(_BUNDLE_PINS)
    match = re.search(r"^PG_MAJOR=(\d+)$", pins, re.MULTILINE)
    assert match is not None, "scripts/bundle-versions.env has no PG_MAJOR pin"
    bundle_major = match.group(1)
    assert bundle_major in _SUPPORTED_MAJORS
    # bundle-release.yml asserts bundle PG_MAJOR == root docker-compose.yml major;
    # keep that parity true here too so the assertion cannot drift unnoticed.
    assert bundle_major == _compose_postgres_majors()[_REPO_ROOT / "docker-compose.yml"]
