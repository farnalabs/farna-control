"""Architecture guard: the glibc 2.35 build baseline stays pinned.

The shipped Linux bundle is built and smoke-tested inside an Ubuntu 22.04
runner/container so the bundled Python venv, PostgreSQL and Redis binaries stay
within a ``glibc 2.35`` floor and run on every supported Ubuntu LTS (22.04 and
24.04) and Debian 12+ (see ``scripts/bundle-versions.env`` and the guard comment
in ``.github/workflows/bundle-release.yml``). Bumping the runner/container OS
label raises that floor and silently breaks self-hosters.

Renovate is configured (FAR-3104) to hold ubuntu/macos runner-image majors and
to freeze the two glibc-baseline workflow files, so the grouped "GitHub Actions
majors" PR can never carry a runner-label bump again. ``linux-deb.yml``'s
packaging container is already pinned by
``tests/unit/scripts/test_linux_deb_contract.py``; this guard covers the
``bundle-release.yml`` baseline and re-asserts the Renovate holds so deleting
either cannot silently raise the floor.

A drift here is a silently broken install on Ubuntu 22.04/Debian 12, so it
fails in CI rather than after a customer upgrade.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO / ".github" / "workflows"
BUNDLE = WORKFLOWS / "bundle-release.yml"
RENOVATE = REPO / "renovate.json"

# The one baseline every bundle/packaging job must agree on.
_BASELINE_RUNNER = "ubuntu-22.04"
_BASELINE_CONTAINER = "ubuntu:22.04"
_BASELINE_GUARD_FRAGMENT = "Ubuntu 22.04 (glibc 2.35) build baseline"


def _yaml(path: Path) -> dict[str, Any]:
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), f"{path.name} is not a mapping"
    return parsed


def _rules() -> list[dict[str, Any]]:
    parsed = json.loads(RENOVATE.read_text(encoding="utf-8"))
    rules = parsed["packageRules"]
    assert isinstance(rules, list), "renovate packageRules is not a list"
    return rules


def test_bundle_build_job_stays_on_the_glibc_baseline() -> None:
    job = _yaml(BUNDLE)["jobs"]["bundle"]
    assert job["runs-on"] == _BASELINE_RUNNER


def test_native_firstrun_smoke_stays_on_the_glibc_baseline() -> None:
    job = _yaml(BUNDLE)["jobs"]["native-firstrun-smoke"]
    assert job["runs-on"] == _BASELINE_RUNNER
    assert job["container"] == _BASELINE_CONTAINER


def test_bundle_release_keeps_its_floor_guard_comment() -> None:
    text = BUNDLE.read_text(encoding="utf-8")
    assert _BASELINE_GUARD_FRAGMENT in text


def test_renovate_holds_ubuntu_runner_image_majors() -> None:
    holds = [rule for rule in _rules() if rule.get("matchDatasources") == ["github-runners"] and rule.get("matchPackageNames") == ["ubuntu"] and rule.get("matchUpdateTypes") == ["major"] and rule.get("enabled") is False and not rule.get("matchFileNames")]
    assert holds, "no renovate rule disabling ubuntu runner-image majors"


def test_renovate_holds_macos_runner_image_majors() -> None:
    holds = [rule for rule in _rules() if rule.get("matchDatasources") == ["github-runners"] and rule.get("matchPackageNames") == ["macos"] and rule.get("matchUpdateTypes") == ["major"] and rule.get("enabled") is False and not rule.get("matchFileNames")]
    assert holds, "no renovate rule disabling macos runner-image majors"


def test_renovate_holds_ubuntu_container_image_majors_in_workflows() -> None:
    holds = [rule for rule in _rules() if rule.get("matchDatasources") == ["docker"] and rule.get("matchPackageNames") == ["ubuntu"] and rule.get("matchUpdateTypes") == ["major"] and rule.get("matchFileNames") == [".github/workflows/**"] and rule.get("enabled") is False]
    assert holds, "no renovate rule disabling ubuntu container-image majors in workflows"


_GLIBC_BASELINE_FILES = {
    ".github/workflows/bundle-release.yml",
    ".github/workflows/linux-deb.yml",
}


def _is_glibc_baseline_pin(rule: dict[str, Any]) -> bool:
    datasources = set(rule.get("matchDatasources") or [])
    files = set(rule.get("matchFileNames") or [])
    return datasources == {"github-runners", "docker"} and rule.get("matchPackageNames") == ["ubuntu"] and files == _GLIBC_BASELINE_FILES and rule.get("enabled") is False


def test_renovate_freezes_both_glibc_baseline_workflow_files() -> None:
    assert any(_is_glibc_baseline_pin(rule) for rule in _rules()), "no renovate rule freezing the glibc-baseline workflow files"
