"""Architecture guard: the supported PostgreSQL range stays one consistent story.

FAR-2867 widened the supported database beyond PostgreSQL 16 to the tested range
16, 17 and 18. The range is stated authoritatively in
``docs/system-requirements.md``; this test keeps every surface that names or
pins a PostgreSQL version in agreement with it:

- the authoritative docs (range stated, ``16 only`` claim gone, config reference
  links through to the authority);
- the nightly supported-version matrix (a job runs 16, 17 and 18, and it is a
  scheduled/dispatch workflow, never a per-PR one);
- the nightlies that exercise a single suite: backup/restore runs its full round
  trip on every supported major with a matching-major PGDG client, and
  schemathesis keeps its five-group base on 16 but adds a bounded representative
  leg on 17 and 18, so the documented per-major proof matches the workflows;
- the suites that legitimately stay 16-only (BDD) are named as such in the docs,
  never implied to be covered;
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
import urllib.parse
from pathlib import Path

import yaml

# Repo root (four levels up from tests/architecture/ -> tests/ -> backend/ -> repo root).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# The one authoritative range. If this changes, every surface below must change
# with it.
_SUPPORTED_MAJORS = ("16", "17", "18")
_SUPPORTED_RANGE_TEXT = "PostgreSQL 16, 17 and 18"

# Product docs that must never re-assert the retired single-major claim or an
# unbounded "16+" range now that 16, 17 and 18 are the supported range.
_CONTRADICTION_DOCS = (
    _REPO_ROOT / "README.md",
    _REPO_ROOT / "CONTRIBUTING.md",
    _REPO_ROOT / "docs" / "system-requirements.md",
    _REPO_ROOT / "docs" / "configuration-reference.md",
    _REPO_ROOT / "docs" / "troubleshooting.md",
    _REPO_ROOT / "docs" / "deployment.md",
    _REPO_ROOT / "docs" / "deployment-journey.md",
    _REPO_ROOT / "docs" / "architecture.md",
    _REPO_ROOT / "docs" / "operations" / "admin-bypass.md",
    _REPO_ROOT / "docs" / "operations" / "backup.md",
    _REPO_ROOT / "docs" / "public-launch-checklist.md",
    _REPO_ROOT / "docs" / "product-map" / "core" / "db-abstraction-core.md",
    _REPO_ROOT / "docs" / "product-map" / "infra" / "backup-restore.md",
)

# Scoped deliberately to the RETIRED wording, so a statement that the bundled
# stack SHIPS PostgreSQL 16 (which is true) is never flagged.
_SINGLE_MAJOR_PATTERNS = (
    re.compile(r"PostgreSQL 16 is the only supported", re.IGNORECASE),
    re.compile(r"Postgres 16 is the only supported", re.IGNORECASE),
    re.compile(r"PostgreSQL 16 as the only supported", re.IGNORECASE),
    re.compile(r"Postgres 16 as the only supported", re.IGNORECASE),
    re.compile(r"PostgreSQL 16, which is the only supported", re.IGNORECASE),
    re.compile(r"PostgreSQL 16\+"),
    re.compile(r"Postgres 16\+"),
    re.compile(r"PostgreSQL 16 or later", re.IGNORECASE),
    re.compile(r"Postgres 16 or later", re.IGNORECASE),
    # A nightly suite described as running on a single major. `\s+` spans the
    # line wrap the docs use ("on Postgres 16\n  only").
    re.compile(r"on Postgres(?:QL)? 16\s+only", re.IGNORECASE),
    # Belt and braces: a gate described as testing a "throwaway Postgres 16"
    # cannot be proving 17/18.
    re.compile(r"throwaway Postgres(?:QL)? 16\b", re.IGNORECASE),
)

_SYSTEM_REQUIREMENTS = _REPO_ROOT / "docs" / "system-requirements.md"
_CONFIGURATION_REFERENCE = _REPO_ROOT / "docs" / "configuration-reference.md"
_MATRIX_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "postgres-version-matrix.yml"
_BACKUP_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "backup-restore-nightly.yml"
_SCHEMATHESIS_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "schemathesis-nightly.yml"
_CONFTEST = _REPO_ROOT / "backend" / "tests" / "integration" / "conftest.py"
_RENOVATE = _REPO_ROOT / "renovate.json"
_BUNDLE_PINS = _REPO_ROOT / "scripts" / "bundle-versions.env"

# The five schemathesis contract groups. All five stay on the 16 base; a single
# representative group carries the non-16 legs (FAR-2893).
_SCHEMATHESIS_GROUPS = ["pipelines", "schemas", "libraries", "connectors", "model-backends"]

_COMPOSE_FILES = (
    _REPO_ROOT / "docker-compose.yml",
    _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml",
    _REPO_ROOT / "deploy" / "compose" / "docker-compose.test.yml",
)

_POSTGRES_MAJOR = re.compile(r"(?<!@)postgres:(\d+)(?![\d/])")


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
    assert "16+" not in text
    assert _SUPPORTED_RANGE_TEXT in text
    assert "(./system-requirements.md)" in text


def test_system_requirements_cites_adr_071_for_the_range() -> None:
    text = _read(_SYSTEM_REQUIREMENTS)
    assert "071-supported-postgresql-range.md" in text
    assert "ADR 071" in text
    assert "ADR 068" in text
    assert "amends ADR 068" in text


def test_configuration_reference_cites_adr_071_for_the_range() -> None:
    text = _read(_CONFIGURATION_REFERENCE)
    assert "071-supported-postgresql-range.md" in text
    assert "ADR 071" in text
    assert "ADR 068" in text


def test_system_requirements_scopes_the_nightly_matrix_precisely() -> None:
    """The docs distinguish every nightly suite by the majors it exercises."""
    text = _read(_SYSTEM_REQUIREMENTS)
    normalised = " ".join(text.split())
    lowered = normalised.lower()
    assert "any regression on a supported major fails the nightly run" not in text
    for covered in ("schema", "migration", "integration"):
        assert covered in lowered
    # Backup/restore is no longer listed as single-major; its sentence names the
    # full range and the matching-major client requirement in the same breath.
    assert "the suites that remain single-major in ci are postgresql 16 only" not in lowered
    assert re.search(r"backup/restore gate \([^)]*\) runs its full round trip on postgresql 16, 17 and 18", lowered)
    assert "matching-major" in lowered
    # Schemathesis names the bounded non-16 leg and BDD names its 16-only status.
    # Anchored to the whole intended sentence rather than the "all five groups on
    # PostgreSQL 16" fragment, so an overclaim ("all five groups on PostgreSQL
    # 16, 17 and 18") cannot satisfy it by substring.
    assert re.search(
        r"schemathesis contract run \(`schemathesis-nightly\.yml`\) runs all five "
        r"groups on postgresql 16 and the `pipelines` group on postgresql 17 and 18",
        lowered,
    )
    assert re.search(r"bdd \(`bdd\.yml`\) remains postgresql 16-only", lowered)


def _workflow_matrix(path: Path) -> tuple[dict[str, object], dict[str, object]]:
    data = yaml.safe_load(_read(path))
    job = next(iter(data["jobs"].values()))
    return job, job["strategy"]["matrix"]


def test_backup_restore_covers_every_supported_major_with_matching_client() -> None:
    """Backup/restore must execute once per server major with its client major."""
    job, matrix = _workflow_matrix(_BACKUP_WORKFLOW)
    assert matrix["pg"] == list(_SUPPORTED_MAJORS)
    assert job["timeout-minutes"] == 30
    # fail-fast false so one red major cannot cancel the others unnoticed.
    assert job["strategy"]["fail-fast"] is False
    service = job["services"]["postgres"]
    assert service["image"] == "postgres:${{ matrix.pg }}-alpine"
    install = next(step for step in job["steps"] if step.get("name") == "Install matching Postgres client tools (PGDG)")
    install_run = install["run"]
    assert "apt.postgresql.org" in install_run
    assert '"postgresql-client-${{ matrix.pg }}"' in install_run
    # pg_wrapper picks the newest installed client, so the matrix client's bin
    # directory must be moved to the front of PATH or the gate may run a
    # different client major than the server it claims to prove.
    assert "/usr/lib/postgresql/${{ matrix.pg }}/bin" in install_run
    assert "$GITHUB_PATH" in install_run
    prove = next(step for step in job["steps"] if step.get("name", "").startswith("Prove the installed client major"))
    prove_run = prove["run"]
    assert "command -v pg_dump" in prove_run
    assert "/usr/lib/postgresql/${{ matrix.pg }}/bin/pg_dump" in prove_run
    assert "pg_dump --version" in prove_run
    assert "${{ matrix.pg }}" in prove_run
    assert "exit 1" in prove_run
    gate = next(step for step in job["steps"] if step.get("name") == "Run the backup / restore / upgrade gate")
    run = gate["run"]
    assert "verify_backup_restore.py" in run
    # FAR-2799: the gate must exercise the production-shaped role split. The
    # restore resolves its APPLICATION role from $DATABASE_URL, so that URL has
    # to name the least-privilege app role; the privileged administration
    # connection is passed explicitly through --database-url. Wire the superuser
    # into both and the restore configures the superuser as the app role, so the
    # posture assertion silently stops proving the real runtime posture.
    env_url = gate["env"]["DATABASE_URL"]
    assert urllib.parse.urlparse(env_url).username == "farna_control_app", f"gate DATABASE_URL must name the least-privilege app role, not {urllib.parse.urlparse(env_url).username!r}"
    admin_match = re.search(r"--database-url\s+(\S+)", run)
    assert admin_match is not None, "the gate no longer passes --database-url explicitly"
    admin_url = admin_match.group(1)
    assert urllib.parse.urlparse(admin_url).username == "farna_control_test", f"--database-url must carry the privileged admin role, not {urllib.parse.urlparse(admin_url).username!r}"
    assert urllib.parse.urlparse(admin_url).username != urllib.parse.urlparse(env_url).username, "the gate must not point DATABASE_URL and --database-url at the same role - that is the pre-FAR-2799 wiring"


def test_schemathesis_keeps_five_group_base_and_adds_non_16_representatives() -> None:
    """Every group remains on 16; pipelines is also proven on 17 and 18."""
    job, matrix = _workflow_matrix(_SCHEMATHESIS_WORKFLOW)
    assert matrix["group"] == _SCHEMATHESIS_GROUPS
    assert matrix["pg"] == ["16"]
    assert matrix["include"] == [
        {"group": "pipelines", "pg": "17"},
        {"group": "pipelines", "pg": "18"},
    ]
    assert job["strategy"]["fail-fast"] is False
    start = next(step for step in job["steps"] if step.get("name", "").startswith("Start Postgres"))
    assert "postgres:${{ matrix.pg }}-alpine" in start["run"]
    fuzz = next(step for step in job["steps"] if step.get("name") == "Schemathesis API fuzz testing")
    assert "test_schemathesis.py" in fuzz["run"]
    assert fuzz["env"]["SCHEMA_GROUP"] == "${{ matrix.group }}"


def test_product_docs_reject_the_retired_single_major_and_unbounded_range_claims() -> None:
    for path in _CONTRADICTION_DOCS:
        text = _read(path)
        for pattern in _SINGLE_MAJOR_PATTERNS:
            match = pattern.search(text)
            assert match is None, f"{path.relative_to(_REPO_ROOT)} still carries the retired claim {pattern.pattern!r}"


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


def test_matrix_proves_the_aliased_image_runs_the_target_major() -> None:
    """The alias step must PROVE the major, not print a banner.

    It pulls ``postgres:<matrix.pg>-alpine`` and the prove step runs the aliased
    image, compares the reported major to ``${{ matrix.pg }}`` and exits 1 on a
    mismatch. Without the comparison a failed re-tag silently tests 16 under a
    17/18 label.
    """
    text = _read(_MATRIX_WORKFLOW)
    steps = yaml.safe_load(text)["jobs"]["integration"]["steps"]
    alias = next((step for step in steps if str(step.get("name", "")).startswith("Pull PostgreSQL")), None)
    assert alias is not None, "matrix workflow no longer pulls the target image"
    assert 'target="postgres:${{ matrix.pg }}-alpine"' in alias["run"]
    prove = next((step for step in steps if step.get("name") == "Prove the alias runs the target major"), None)
    assert prove is not None, "matrix workflow no longer proves the aliased major"
    run = prove["run"]
    assert "postgres --version" in run
    assert "${{ matrix.pg }}" in run
    assert "exit 1" in run


def test_renovate_holds_postgres_to_the_range_for_review() -> None:
    data = json.loads(_read(_RENOVATE))
    postgres_rules = [rule for rule in data["packageRules"] if "postgres" in rule.get("matchPackageNames", [])]
    assert postgres_rules, "renovate.json has no postgres rule - the range hold was deleted, not replaced"

    # Renovate rejects allowedVersions combined with matchUpdateTypes in one
    # rule, so the range cap and the in-range major hold are two rules. The
    # contract is unchanged: an out-of-range major (19+) is never proposed, and
    # an in-range major bump (16 -> 17/18) is held for human review.
    range_rules = [rule for rule in postgres_rules if "allowedVersions" in rule]
    assert range_rules, "renovate.json no longer caps postgres with allowedVersions - an out-of-range major could be proposed"
    range_rule = range_rules[0]
    assert range_rule["allowedVersions"] == ">=16 <19"
    # The cap must not be confined to one update type - Renovate rejects an
    # allowedVersions rule that also sets matchUpdateTypes, and splitting it
    # that way would let an out-of-range bump through another rule.
    assert "matchUpdateTypes" not in range_rule, "an allowedVersions rule cannot also set matchUpdateTypes (Renovate rejects that combination)"

    major_rules = [rule for rule in postgres_rules if "major" in rule.get("matchUpdateTypes", [])]
    assert major_rules, "renovate.json has no postgres major rule - the in-range major hold was deleted, not replaced"
    assert major_rules[0].get("automerge") is False, "in-range postgres major bumps must be held for review, not merged unattended"

    # The hold must not have been reverted to an outright disable.
    for rule in postgres_rules:
        assert rule.get("enabled", True) is not False, "postgres must not be outright disabled - an in-range bump should still be proposed"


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
