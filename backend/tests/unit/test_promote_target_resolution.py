"""FAR-3090: promote targets and publishes the commit the validated RC proved.

``promote`` used to resolve ``origin/main`` once and tag whatever the promote
PR squash-merged onto. On v0.4.6 the validated RC was ``2ba8dcaea9`` while the
GA tag landed four commits later at ``c5eeacab13``, so the shipped tree was one
the RC validation never saw.

These tests execute the real ``resolve-target`` run block for ``mode=promote``
against a real local repository and bare remote. They pin:

* the target resolving to the validated RC commit even when ``origin/main`` has
  advanced past it;
* the marker taking precedence over the RC tag, and the RC tag resolving the
  target when no marker exists yet (the promote step still refuses to tag GA
  without the marker);
* every fail-closed reason: disagreeing marker/RC tag, neither existing, and a
  marker commit that is not reachable from ``origin/main``.

The publish half (the GA tag created at the release-metadata commit, not the
merge commit) is rehearsed end-to-end in
``tests/unit/test_deploy_workflow_rehearsal.py``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release-unified.yml"
RELEASE_DOCS = REPO_ROOT / "docs" / "release-process.md"

RESOLVE_STEP = "Resolve the target commit (pin or origin/main)"
PROMOTE_STEP = "Promote to GA and lift freeze"
VERSION = "1.2.3"
GA_TAG = f"v{VERSION}"


def _workflow() -> dict:
    loaded = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "release-unified.yml did not parse as a mapping"
    return loaded


def _step(job: str, name: str) -> dict:
    steps = _workflow()["jobs"][job]["steps"]
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one {name!r} in {job!r}, found {len(matches)}"
    return dict(matches[0])


def _resolve_run() -> str:
    run = _step("resolve-target", RESOLVE_STEP).get("run")
    assert isinstance(run, str), "the resolve step must contain a shell run block"
    return run


def _promote_run() -> str:
    run = _step("release", PROMOTE_STEP).get("run")
    assert isinstance(run, str), "the promote step must contain a shell run block"
    return run


def _git(cwd: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    result = subprocess.run(  # noqa: S603 - fixed executable from PATH and test-controlled arguments
        [git, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout.strip()


def _commit(repo: Path, name: str, message: str) -> str:
    (repo / name).write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A repo whose main holds an RC commit and a later commit on top of it."""
    repo = tmp_path / "repo"
    origin = tmp_path / "origin.git"
    repo.mkdir()
    subprocess.run(  # noqa: S603 - fixed git executable and test-controlled args
        [shutil.which("git") or "git", "init", "--bare", str(origin)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    subprocess.run(  # noqa: S603 - fixed git executable and test-controlled args
        [shutil.which("git") or "git", "init", "-b", "main", str(repo)],
        check=True,
        capture_output=True,
        timeout=30,
    )
    _commit(repo, "base.txt", "base")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "origin", "main")
    rc_sha = _commit(repo, "rc.txt", "release candidate change (#123)")
    _git(repo, "push", "origin", "main")
    main_tip = _commit(repo, "after-rc.txt", "commit after the RC (#124)")
    _git(repo, "push", "origin", "main")
    return repo, origin, rc_sha, main_tip


def _tag(repo: Path, name: str, commit: str, *, annotated: bool = True) -> None:
    args = ["tag", "-a", name, "-m", name, commit] if annotated else ["tag", name, commit]
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args)


def _push_tags(repo: Path) -> None:
    _git(repo, "push", "origin", "--tags", "--force")


def _run_resolve(repo: Path, tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    output = tmp_path / "resolve-output"
    output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "resolve-summary"),
        "MODE": "promote",
        "VERSION": VERSION,
        "RESUME": "false",
        "REQUESTED_SHA": "",
    }
    bash = shutil.which("bash") or "bash"
    result = subprocess.run(  # noqa: S603 - repository-owned workflow text under test
        [bash, "-eo", "pipefail", "-c", _resolve_run()],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    outputs: dict[str, str] = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
    return result, outputs


@pytest.mark.posix_only
def test_promote_resolves_the_validated_rc_commit_when_main_has_advanced(tmp_path: Path) -> None:
    repo, _origin, rc_sha, main_tip = _repo(tmp_path)
    _tag(repo, f"{GA_TAG}-rc2", rc_sha)
    _tag(repo, f"validated/{GA_TAG}-rc2", rc_sha)
    _push_tags(repo)

    result, outputs = _run_resolve(repo, tmp_path)

    assert result.returncode == 0, result.stderr + result.stdout
    assert main_tip != rc_sha, "the fixture must have advanced main past the RC"
    assert outputs["target_sha"] == rc_sha
    assert outputs["target_pinned"] == "true"
    assert f"validated/{GA_TAG}-rc2" in result.stdout


@pytest.mark.posix_only
def test_promote_refuses_when_the_marker_and_rc_tag_disagree(tmp_path: Path) -> None:
    repo, _origin, rc_sha, _main_tip = _repo(tmp_path)
    _tag(repo, f"{GA_TAG}-rc1", rc_sha)
    _tag(repo, f"validated/{GA_TAG}-rc1", "HEAD~2")
    _push_tags(repo)

    result, outputs = _run_resolve(repo, tmp_path)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[promote_marker_disagrees]" in combined
    assert "validation and RC tags disagree" in combined
    assert not outputs


@pytest.mark.posix_only
def test_promote_refuses_when_neither_the_rc_tag_nor_the_marker_exists(tmp_path: Path) -> None:
    repo, _origin, _rc_sha, _main_tip = _repo(tmp_path)

    result, _outputs = _run_resolve(repo, tmp_path)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[promote_rc_tag_missing]" in combined
    assert "no validated release candidate to promote" in combined


@pytest.mark.posix_only
def test_promote_refuses_a_validated_commit_that_is_not_reachable_from_main(tmp_path: Path) -> None:
    repo, _origin, _rc_sha, _main_tip = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side", "HEAD^")
    side_sha = _commit(repo, "side.txt", "never merged")
    _tag(repo, f"{GA_TAG}-rc1", side_sha)
    _tag(repo, f"validated/{GA_TAG}-rc1", side_sha)
    _push_tags(repo)
    _git(repo, "checkout", "-q", "main")

    result, _outputs = _run_resolve(repo, tmp_path)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "[promote_target_not_on_main]" in combined
    assert "not reachable from origin/main" in combined


@pytest.mark.posix_only
def test_promote_falls_back_to_the_rc_tag_without_a_marker(tmp_path: Path) -> None:
    repo, _origin, rc_sha, _main_tip = _repo(tmp_path)
    _tag(repo, f"{GA_TAG}-rc1", rc_sha)
    _push_tags(repo)

    result, outputs = _run_resolve(repo, tmp_path)

    assert result.returncode == 0, result.stderr + result.stdout
    assert outputs["target_sha"] == rc_sha
    assert "no validation marker" in result.stdout
    # The promote step still refuses to tag GA without the marker.
    promote = _promote_run()
    assert 'VALIDATED_TAG="validated/${LATEST_RC}"' in promote
    assert "No validation marker ${VALIDATED_TAG}" in promote


def test_promote_step_consumes_the_single_resolved_target() -> None:
    step = _step("release", PROMOTE_STEP)
    assert step["env"]["TARGET_SHA"] == "${{ needs.resolve-target.outputs.target_sha }}"
    script = _promote_run()
    # The resolved target is used; origin/main is only fetched to prove reachability.
    assert 'if [ "$RC_SHA" != "$TARGET_SHA" ]; then' in script
    assert 'git merge-base --is-ancestor "$RC_SHA" origin/main' in script
    assert "HEAD_SHA=$(git rev-parse origin/main)" not in script


def test_promote_publishes_the_release_metadata_commit_not_the_merge_commit() -> None:
    script = _promote_run()
    # The changelog commit is built on the validated target...
    assert 'git checkout -B "$BRANCH" "$RC_SHA"' in script
    # ...its tree may differ only in CHANGELOG.md...
    assert 'git diff --name-only "$RC_SHA" "$METADATA_SHA"' in script
    # ...and the GA tag is created at that commit, with the merge only proving
    # the metadata landed on main.
    assert 'git tag -a "$GA_TAG"' in script
    assert '"$METADATA_SHA"' in script
    assert 'git checkout --detach "$METADATA_SHA"' in script
    assert 'git checkout --detach "$MERGED_SHA"' not in script
    assert "promote_sha=$METADATA_SHA" in script


def test_release_docs_state_which_tree_the_ga_tag_carries() -> None:
    docs = RELEASE_DOCS.read_text(encoding="utf-8")
    assert "validated tree plus release metadata" in docs
    assert "release-metadata commit" in docs
    assert "FAR-3090" in docs
