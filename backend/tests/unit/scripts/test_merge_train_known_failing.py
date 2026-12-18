"""Executable tests for the known-failing merge-train composition guard (FAR-3468).

Pins the contract that an unchanged candidate composition recorded as failing is
not re-validated with the full suite:

* admission parks the unchanged composition before build (no hold label, no
  penalty, no full validation spent), including the single-PR case;
* a changed source head, a moved main, a changed validation asset, a cleared
  record, or TTL expiry re-admits it;
* the candidate composition key is the existing fingerprint inputs key;
* unreadable state fails open (no invented block or skip);
* park notices are idempotent and only workflow-bot comments count as records.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest


def _load(script_name: str) -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    module = module_from_spec(spec_from_loader(module_name, loader))
    loader.exec_module(module)
    return module


fingerprint = _load("merge_train_fingerprint.py")
admit = _load("merge_train_admit.py")
te = fingerprint.te

_ENV = {
    "runner_os": "Linux",
    "runner_arch": "X64",
    "image_os": "ubuntu24",
    "image_version": "20261201",
    "python": "3.12.9",
}
_NOW_EPOCH = 1_700_000_000
_NOW = dt.datetime.fromtimestamp(_NOW_EPOCH, dt.UTC)
_FRESH_EPOCH = _NOW_EPOCH - 60


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.strip()


def _temp_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "asset.yml").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "asset.yml")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def _commit_file(repo: Path, name: str, content: str, message: str) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


def _composition(repo: Path, base_sha: str, heads: list[list[Any]], *, assets: tuple[str, ...] = ("asset.yml",), environment: dict[str, str] | None = None) -> dict[str, Any]:
    return fingerprint.composition_fingerprint(
        base_sha=base_sha,
        heads=heads,
        repo_root=repo,
        assets=assets,
        environment=_ENV if environment is None else environment,
    )


def _marker(inputs_fingerprint: str, *, epoch: int = _FRESH_EPOCH, train_fingerprint: str = "b" * 64) -> dict[str, Any]:
    return {"body": te.format_marker(inputs_fingerprint, train_fingerprint, epoch), "created_at": None}


def _stamp(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(number: int, head_sha: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR {number}",
        "head_ref": f"branch-{number}",
        "detail": "approved and fast-tier green at head",
        "head_sha": head_sha,
    }


def _manifest(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "repo": "owner/name",
        "admitted": records,
        "waiting": [],
        "skipped": [],
        "eligible_count": len(records),
        "deferred_count": 0,
        "batch_size": 4,
    }


def _comments(by_pr: dict[int, list[dict[str, Any]]]) -> Any:
    def reader(_repo: str, number: int) -> list[dict[str, Any]]:
        return by_pr.get(number, [])

    return reader


def _capture_comments(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    posted: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> str:
        posted.append(list(argv))
        return ""

    monkeypatch.setattr(admit, "_run", fake_run)
    return posted


def _posted_bodies(posted: list[list[str]]) -> list[str]:
    return [argv[argv.index("--body") + 1] for argv in posted if "--body" in argv]


def _bot_marker(body: str) -> dict[str, Any]:
    return {"body": body, "created_at": None}


def test_composition_inputs_fingerprint_matches_the_build_fingerprint_key(tmp_path: Path) -> None:
    """Admission keys the composition on the exact same inputs fingerprint the build computes."""
    repo, base_sha = _temp_repo(tmp_path)
    heads = [[4434, "a" * 40]]
    composition = _composition(repo, base_sha, heads)
    full = te.compute_fingerprint(
        base_sha=base_sha,
        tree_sha="c" * 40,
        heads=heads,
        repo_root=repo,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert composition["inputs_fingerprint"] == full["inputs_fingerprint"]


def test_unchanged_known_failing_composition_is_parked_by_admission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unchanged recorded failure is parked: no admission, no hold label, one clear notice."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    comments = [_marker(composition["inputs_fingerprint"]), _bot_marker(admit.RETRY_ONE_MARKER)]
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: comments}))
    posted = _capture_comments(monkeypatch)

    result = admit.park_known_failing_composition(
        "owner/name",
        _manifest([record]),
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert not result["admitted"]
    assert result["parked_known_failing"][0]["number"] == 4434
    assert result["parked_known_failing"][0]["inputs_fingerprint"] == composition["inputs_fingerprint"]
    assert result["skipped"][0]["number"] == 4434
    assert result["skipped"][0]["parked_known_failing"] is True
    assert "no full validation spent" in result["skipped"][0]["detail"]
    assert "no hold label" in result["skipped"][0]["detail"]
    bodies = _posted_bodies(posted)
    assert len(bodies) == 2
    park_bodies = [body for body in bodies if te.format_park_marker(composition["inputs_fingerprint"], _FRESH_EPOCH) in body]
    assert len(park_bodies) == 1
    assert "No hold label is applied" in park_bodies[0]
    assert "not a determination that any PR is at fault" in park_bodies[0]
    assert any(admit.RETRY_TWO_MARKER in body for body in bodies)
    for argv in posted:
        assert "labels" not in argv


def test_changed_source_revision_is_revalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new push (new head SHA) changes the composition key and is re-admitted."""
    repo, base_sha = _temp_repo(tmp_path)
    old_composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [_marker(old_composition["inputs_fingerprint"])]}))
    posted = _capture_comments(monkeypatch)
    new_record = _record(4434, "d" * 40)
    manifest = _manifest([new_record])

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert result is manifest
    assert len(result["admitted"]) == 1
    assert result["admitted"][0]["head_sha"] == "d" * 40
    assert "parked_known_failing" not in result
    assert not posted


def test_moved_main_is_revalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Main moving changes base_sha in the key and re-admits the composition."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    old_composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    _commit_file(repo, "other.txt", "moved\n", "main moved")
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [_marker(old_composition["inputs_fingerprint"])]}))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest([record])

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert result is manifest
    assert len(result["admitted"]) == 1
    assert "parked_known_failing" not in result
    assert not posted


def test_changed_validation_asset_is_revalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A change to a validation config/asset hash invalidates the recorded failure."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    old_composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    (repo / "asset.yml").write_text("v2\n", encoding="utf-8")
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [_marker(old_composition["inputs_fingerprint"])]}))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest([record])

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert result is manifest
    assert len(result["admitted"]) == 1
    assert "parked_known_failing" not in result
    assert not posted


def test_changed_environment_is_revalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment is part of the key, so a different runner image revalidates."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    old_composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [_marker(old_composition["inputs_fingerprint"])]}))
    _capture_comments(monkeypatch)
    manifest = _manifest([record])
    changed_env = {**_ENV, "image_version": "20261202"}

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=changed_env,
    )

    assert result is manifest
    assert len(result["admitted"]) == 1


def test_ttl_expiry_and_future_dated_markers_revalidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TTL expiry is the bounded liveness escape; a future-dated marker never extends it."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    inputs_fp = _composition(repo, base_sha, [[4434, "a" * 40]])["inputs_fingerprint"]
    _capture_comments(monkeypatch)
    manifest = _manifest([record])

    expired = _marker(inputs_fp, epoch=_NOW_EPOCH - 121 * 60)
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [expired]}))
    expired_result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert expired_result is manifest
    assert len(expired_result["admitted"]) == 1

    future = _marker(inputs_fp, epoch=_NOW_EPOCH + 3600)
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [future]}))
    future_result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert future_result is manifest
    assert len(future_result["admitted"]) == 1


def test_operator_clearing_the_record_readmits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Removing the marker comment (operator clear) re-admits the composition."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    _composition(repo, base_sha, [[4434, "a" * 40]])
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: [{"body": "ordinary comment", "created_at": None}]}))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest([record])

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert result is manifest
    assert len(result["admitted"]) == 1
    assert not posted


def test_single_pr_repeated_failure_parks_instead_of_looping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A single-PR composition that failed reproducibly parks rather than re-selecting unchanged."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    composition = _composition(repo, base_sha, [[4434, "a" * 40]])
    inputs_fp = composition["inputs_fingerprint"]
    manifest = _manifest([record])
    comments: list[dict[str, Any]] = []
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: comments}))
    posted = _capture_comments(monkeypatch)

    # No record yet: admission admits the single PR (the validation will run).
    first = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert len(first["admitted"]) == 1

    # The validation failed reproducibly and the triage recorded the marker and
    # the retry:1 marker in the same pass.
    comments.append(_marker(inputs_fp))
    comments.append(_bot_marker(admit.RETRY_ONE_MARKER))
    second = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not second["admitted"]
    assert second["parked_known_failing"][0]["number"] == 4434
    second_bodies = _posted_bodies(posted)
    assert len(second_bodies) == 2
    assert any(te.format_park_marker(inputs_fp, _FRESH_EPOCH) in body for body in second_bodies)
    assert any(admit.RETRY_TWO_MARKER in body for body in second_bodies)
    for body in second_bodies:
        comments.append(_bot_marker(body))

    # The next pass parks again without re-validating or re-posting notices.
    third = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not third["admitted"]
    assert len(_posted_bodies(posted)) == 2

    # A new push changes the head SHA and re-admits the PR immediately.
    new_manifest = _manifest([_record(4434, "e" * 40)])
    fourth = admit.park_known_failing_composition(
        "owner/name",
        new_manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert fourth is new_manifest
    assert len(fourth["admitted"]) == 1
    assert len(_posted_bodies(posted)) == 2


def test_park_notice_is_reposted_for_a_new_failure_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A park notice is idempotent within one failure cycle but renewed for a new one."""
    repo, base_sha = _temp_repo(tmp_path)
    record = _record(4434, "a" * 40)
    inputs_fp = _composition(repo, base_sha, [[4434, "a" * 40]])["inputs_fingerprint"]
    comments: list[dict[str, Any]] = [_marker(inputs_fp, epoch=_FRESH_EPOCH)]
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: comments}))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest([record])

    first = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not first["admitted"]
    first_bodies = _posted_bodies(posted)
    assert any(te.format_park_marker(inputs_fp, _FRESH_EPOCH) in body for body in first_bodies)
    for body in first_bodies:
        comments.append({"body": body, "created_at": _stamp(_NOW_EPOCH)})

    posted_before_repeat = len(posted)
    repeat = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not repeat["admitted"]
    repeat_bodies = _posted_bodies(posted[posted_before_repeat:])
    assert not any(te.format_park_marker(inputs_fp, _FRESH_EPOCH) in body for body in repeat_bodies)
    for body in repeat_bodies:
        comments.append({"body": body, "created_at": _stamp(_NOW_EPOCH)})

    # A new failure cycle records a fresh failure marker with a new epoch; the
    # old park comment from the previous cycle must not suppress the new notice.
    new_epoch = _FRESH_EPOCH + 30
    comments.append(_marker(inputs_fp, epoch=new_epoch))
    posted_before_cycle = len(posted)
    renewed = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not renewed["admitted"]
    new_bodies = _posted_bodies(posted[posted_before_cycle:])
    assert any(te.format_park_marker(inputs_fp, new_epoch) in body for body in new_bodies)
    assert not any(te.format_park_marker(inputs_fp, _FRESH_EPOCH) in body for body in new_bodies)


def test_parked_multi_pr_batch_preserves_the_retry_halve_progression(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Parking a multi-PR composition keeps halving: newer half deferred, older half proceeds."""
    repo, base_sha = _temp_repo(tmp_path)
    records = [
        _record(10, "a" * 40),
        _record(11, "b" * 40),
        _record(12, "c" * 40),
        _record(13, "d" * 40),
    ]
    heads = [[record["number"], record["head_sha"]] for record in records]
    inputs_fp = _composition(repo, base_sha, heads)["inputs_fingerprint"]
    comments_by_pr = {int(record["number"]): [_marker(inputs_fp), _bot_marker(admit.RETRY_ONE_MARKER)] for record in records}
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments(comments_by_pr))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest(records)

    result = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )

    assert not result["admitted"]
    halved_numbers = [int(argv[3]) for argv, body in zip(posted, _posted_bodies(posted), strict=True) if admit.HALVE_MARKER in body]
    assert halved_numbers == [12, 13]
    park_marker = te.format_park_marker(inputs_fp, _FRESH_EPOCH)
    park_numbers = [int(argv[3]) for argv, body in zip(posted, _posted_bodies(posted), strict=True) if park_marker in body]
    assert park_numbers == [10, 11, 12, 13]
    retry_two_numbers = [int(argv[3]) for argv, body in zip(posted, _posted_bodies(posted), strict=True) if admit.RETRY_TWO_MARKER in body]
    assert retry_two_numbers == [10, 11, 12, 13]


def test_stale_halve_marker_does_not_suppress_a_fresh_deferral_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A >1h halve marker must be refreshed so the newer half is deferred again."""
    repo, base_sha = _temp_repo(tmp_path)
    records = [_record(10, "a" * 40), _record(11, "b" * 40)]
    inputs_fp = _composition(repo, base_sha, [[10, "a" * 40], [11, "b" * 40]])["inputs_fingerprint"]
    stale_halve = {"body": f"{admit.HALVE_MARKER}\nstale deferral", "created_at": _stamp(_NOW_EPOCH - 2 * admit.DROP_WINDOW_SECONDS)}
    unparseable_halve = {"body": f"{admit.HALVE_MARKER}\nno timestamp", "created_at": None}
    comments_by_pr: dict[int, list[dict[str, Any]]] = {
        10: [_marker(inputs_fp), _bot_marker(admit.RETRY_ONE_MARKER)],
        11: [_marker(inputs_fp), _bot_marker(admit.RETRY_ONE_MARKER), {"body": "ordinary note", "created_at": _stamp(_NOW_EPOCH)}, stale_halve, unparseable_halve],
    }
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments(comments_by_pr))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest(records)

    first = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not first["admitted"]
    first_bodies = _posted_bodies(posted)
    halved_numbers = [int(argv[3]) for argv, body in zip(posted, first_bodies, strict=True) if admit.HALVE_MARKER in body]
    assert halved_numbers == [11]
    for argv, body in zip(posted, first_bodies, strict=True):
        comments_by_pr[int(argv[3])].append({"body": body, "created_at": _stamp(_NOW_EPOCH)})

    # With a fresh marker now present, another park pass posts no new halve marker.
    posted_before = len(posted)
    second = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert not second["admitted"]
    assert len(posted) == posted_before


def test_park_advances_a_crashed_failed_pass_one_step_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Crash recovery: marker recorded without retry markers -> retry:1, then next pass halves."""
    repo, base_sha = _temp_repo(tmp_path)
    records = [_record(10, "a" * 40), _record(11, "b" * 40)]
    heads = [[record["number"], record["head_sha"]] for record in records]
    inputs_fp = _composition(repo, base_sha, heads)["inputs_fingerprint"]
    comments_by_pr: dict[int, list[dict[str, Any]]] = {10: [_marker(inputs_fp)], 11: [_marker(inputs_fp)]}
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments(comments_by_pr))
    posted = _capture_comments(monkeypatch)
    manifest = _manifest(records)

    first = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    first_bodies = _posted_bodies(posted)
    assert not first["admitted"]
    assert not any(admit.HALVE_MARKER in body for body in first_bodies)
    retry_one_numbers = [int(argv[3]) for argv, body in zip(posted, first_bodies, strict=True) if admit.RETRY_ONE_MARKER in body]
    assert retry_one_numbers == [10, 11]
    for argv, body in zip(posted, first_bodies, strict=True):
        comments_by_pr[int(argv[3])].append(_bot_marker(body))

    posted_before_second = len(_posted_bodies(posted))
    second = admit.park_known_failing_composition(
        "owner/name",
        manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    second_bodies = _posted_bodies(posted)[posted_before_second:]
    assert not second["admitted"]
    halve_numbers = [int(argv[3]) for argv, body in zip(posted[posted_before_second:], second_bodies, strict=True) if admit.HALVE_MARKER in body]
    assert halve_numbers == [11]
    retry_two_numbers = [int(argv[3]) for argv, body in zip(posted[posted_before_second:], second_bodies, strict=True) if admit.RETRY_TWO_MARKER in body]
    assert retry_two_numbers == [10, 11]


def test_unreadable_state_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing head SHA or an unreadable comment state never invents a block or skip."""
    repo, _base_sha = _temp_repo(tmp_path)
    posted = _capture_comments(monkeypatch)

    def explode(_repo: str, _number: int) -> list[dict[str, Any]]:
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(admit, "_pr_bot_comments", explode)
    unreadable_manifest = _manifest([_record(4434, "a" * 40)])
    unreadable = admit.park_known_failing_composition(
        "owner/name",
        unreadable_manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert unreadable is unreadable_manifest
    assert len(unreadable["admitted"]) == 1
    assert not posted

    no_head = _record(4434, "")
    no_head_manifest = _manifest([no_head])
    missing_head = admit.park_known_failing_composition(
        "owner/name",
        no_head_manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("asset.yml",),
        environment=_ENV,
    )
    assert missing_head is no_head_manifest
    assert len(missing_head["admitted"]) == 1
    assert not posted

    missing_asset_manifest = _manifest([_record(4434, "a" * 40)])
    missing_asset = admit.park_known_failing_composition(
        "owner/name",
        missing_asset_manifest,
        now=_NOW,
        repo_root=repo,
        ttl_minutes=120,
        assets=("missing-asset.yml",),
        environment=_ENV,
    )
    assert missing_asset is missing_asset_manifest
    assert len(missing_asset["admitted"]) == 1
    assert not posted


def test_only_workflow_bot_comments_count_as_recorded_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """A human comment cannot plant a recorded failure; malformed reads raise."""
    payload = [
        [
            "not-a-comment",
            {"body": "no user"},
            {"user": {"login": "github-actions[bot]"}, "body": "bot marker", "created_at": "2026-01-01T00:00:00Z"},
            {"user": {"login": "human"}, "body": "merge-train-failure-fingerprint: planted", "created_at": "2026-01-01T00:00:00Z"},
        ]
    ]
    monkeypatch.setattr(admit, "_run", lambda _argv, **_kwargs: json.dumps(payload))
    comments = admit._pr_bot_comments("owner/name", 4434)
    assert comments == [{"body": "bot marker", "created_at": "2026-01-01T00:00:00Z"}]

    monkeypatch.setattr(admit, "_run", lambda _argv, **_kwargs: "   ")
    with pytest.raises(RuntimeError, match="empty response"):
        admit._pr_bot_comments("owner/name", 4434)

    monkeypatch.setattr(admit, "_run", lambda _argv, **_kwargs: json.dumps({"not": "pages"}))
    with pytest.raises(RuntimeError, match="no comment pages"):
        admit._pr_bot_comments("owner/name", 4434)


def test_build_fingerprint_guard_revalidates_on_changed_revision_or_base() -> None:
    """The build-time guard (which matches both fingerprints) allows changed inputs."""
    current = {
        "inputs_fingerprint": "1" * 64,
        "train_fingerprint": "2" * 64,
    }
    matching = [{"body": te.format_marker("1" * 64, "2" * 64, _NOW_EPOCH - 60), "created_at": None}]
    blocked = te.check_fingerprint_guard(current, matching, ttl_minutes=120, now_epoch=_NOW_EPOCH)
    assert blocked["blocked"] is True

    changed_head = [{"body": te.format_marker("3" * 64, "2" * 64, _NOW_EPOCH - 60), "created_at": None}]
    revalidated = te.check_fingerprint_guard(current, changed_head, ttl_minutes=120, now_epoch=_NOW_EPOCH)
    assert revalidated["blocked"] is False

    changed_tree = [{"body": te.format_marker("1" * 64, "4" * 64, _NOW_EPOCH - 60), "created_at": None}]
    tree_revalidated = te.check_fingerprint_guard(current, changed_tree, ttl_minutes=120, now_epoch=_NOW_EPOCH)
    assert tree_revalidated["blocked"] is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 120),
        ("", 120),
        ("   ", 120),
        ("45", 45),
        ("0", 120),
        ("-5", 120),
        ("soon", 120),
    ],
)
def test_known_failing_ttl_resolution(raw: str | None, expected: int) -> None:
    """The TTL is configurable, defaults to no worse than 120m, and rejects invalid values."""
    assert admit.resolve_known_failing_ttl_minutes(raw) == expected


def test_production_admission_and_build_observe_the_same_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Admission's default env and build compute with no --env observe the same runner environment.

    Exercises the actual observe_environment/workflow env contract instead of
    injecting the same _ENV dict on both sides: the runner variables and Python
    version both jobs observe feed the composition key identically, so the
    marker failure triage records matches what admission computes.
    """
    import platform

    monkeypatch.setenv("RUNNER_OS", "Linux")
    monkeypatch.setenv("RUNNER_ARCH", "X64")
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20261201")
    monkeypatch.setattr(platform, "python_version", lambda: "3.12.9")

    observed = fingerprint.observe_environment()
    assert observed == _ENV

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel in fingerprint.FINGERPRINT_ASSETS:
        asset = repo / rel
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text("v1\n", encoding="utf-8")
    _git(repo, "add", *fingerprint.FINGERPRINT_ASSETS)
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    branch = "merge-train-1"
    _git(repo, "branch", branch)

    state_path = tmp_path / "train_state.json"
    state_path.write_text(
        json.dumps({"base_sha": base_sha, "merged_prs": [4434], "validated_heads": {"4434": "a" * 40}}),
        encoding="utf-8",
    )
    out_path = tmp_path / "train_fingerprint.json"
    argv = ["compute", "--state", str(state_path), "--branch", branch, "--repo-root", str(repo), "--out", str(out_path)]
    for rel in fingerprint.FINGERPRINT_ASSETS:
        argv.extend(["--asset", rel])
    assert fingerprint.main(argv) == 0
    build_payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert build_payload["components"]["environment"] == observed

    inputs_fingerprint = build_payload["inputs_fingerprint"]
    record = _record(4434, "a" * 40)
    comments = [_marker(inputs_fingerprint), _bot_marker(admit.RETRY_ONE_MARKER)]
    monkeypatch.setattr(admit, "_pr_bot_comments", _comments({4434: comments}))
    _capture_comments(monkeypatch)

    result = admit.park_known_failing_composition("owner/name", _manifest([record]), now=_NOW, repo_root=repo, ttl_minutes=120)

    assert not result["admitted"]
    assert result["parked_known_failing"][0]["inputs_fingerprint"] == inputs_fingerprint
