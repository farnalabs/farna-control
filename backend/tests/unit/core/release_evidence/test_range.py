"""Unit tests: the release range and ticket extraction (FAR-2936)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from farna.core.release_evidence.range import (
    ReleaseCommit,
    ReleaseRange,
    ReleaseRangeError,
    build_release_range,
    collect_git_range,
    parse_far_ids,
)


class TestParseFarIds:
    def test_extracts_canonical_ids_and_sorts_numerically(self) -> None:
        assert parse_far_ids("feat(FAR-12): x then FAR-3 and far-12 again") == ("FAR-3", "FAR-12")

    def test_ignores_text_without_ticket_ids(self) -> None:
        assert not parse_far_ids("chore: no ticket here")

    def test_does_not_match_a_partial_prefix(self) -> None:
        assert not parse_far_ids("AFAR-9 and FAR- and FAR-x")


class TestBuildReleaseRange:
    def test_collects_the_union_of_tickets_across_the_range(self) -> None:
        range_ = build_release_range(
            "v1.0.0",
            "v1.1.0",
            [
                {"sha": "a" * 40, "subject": "feat(FAR-20): add", "author_email": "dev@example.com", "message": "body"},
                {"sha": "b" * 40, "subject": "fix(FAR-3): fix", "author_email": "other@example.com", "message": "FAR-20 again"},
            ],
        )

        assert range_.tickets() == ("FAR-3", "FAR-20")
        assert range_.to_json()["commit_count"] == 2

    def test_raises_on_an_empty_range(self) -> None:
        with pytest.raises(ReleaseRangeError):
            build_release_range("a", "b", [])

    def test_raises_when_a_commit_has_no_sha(self) -> None:
        with pytest.raises(ReleaseRangeError):
            build_release_range("a", "b", [{"subject": "feat(FAR-1): x", "author_email": "a@b.c", "message": "x"}])

    def test_commit_without_ticket_ids_is_kept(self) -> None:
        range_ = build_release_range("a", "b", [{"sha": "c" * 40, "subject": "chore: tidy", "author_email": "a@b.c", "message": "tidy"}])

        assert not range_.tickets()
        assert range_.commits[0].sha == "c" * 40


class TestCollectGitRange:
    def _repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        # The pre-commit hook runs git in an environment whose GIT_AUTHOR_* /
        # GIT_COMMITTER_* variables override repository config, so pin them
        # explicitly to keep the author deterministic.
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Author",
            "GIT_AUTHOR_EMAIL": "author@example.com",
            "GIT_COMMITTER_NAME": "Author",
            "GIT_COMMITTER_EMAIL": "author@example.com",
        }

        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=60, env=env)  # noqa: S603, S607 - fixed argv

        git("init")
        git("commit", "--allow-empty", "-m", "chore: baseline")
        git("tag", "v1.0.0")
        git("commit", "--allow-empty", "-m", "feat(FAR-101): add release evidence")
        git("commit", "--allow-empty", "-m", "fix(FAR-102): follow up")
        return repo

    def test_reads_commits_from_a_real_repository(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        raw = collect_git_range(repo, "v1.0.0", "HEAD")
        range_ = build_release_range("v1.0.0", "HEAD", raw)

        assert len(raw) == 2
        assert range_.tickets() == ("FAR-101", "FAR-102")
        assert {commit.author_email for commit in range_.commits} == {"author@example.com"}

    def test_a_bad_ref_fails_closed(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        with pytest.raises(ReleaseRangeError):
            collect_git_range(repo, "no-such-tag", "HEAD")

    def test_a_missing_repository_fails_closed(self, tmp_path: Path) -> None:
        with pytest.raises(ReleaseRangeError):
            collect_git_range(tmp_path / "missing", "a", "b")


class TestRangeJson:
    def test_release_range_json_is_canonical_friendly(self) -> None:
        range_ = ReleaseRange(
            from_ref="a",
            to_ref="b",
            commits=(ReleaseCommit(sha="a" * 40, subject="feat(FAR-1): x", author_email="a@b.c", far_ids=("FAR-1",)),),
        )
        payload = range_.to_json()

        assert payload["tickets"] == ["FAR-1"]
        assert payload["commits"][0]["far_ids"] == ["FAR-1"]


class TestCollectGitRangeErrors:
    def test_a_spawn_error_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(*_args: object, **_kwargs: object) -> None:
            raise OSError("git is not runnable")

        monkeypatch.setattr("farna.core.release_evidence.range.subprocess.run", _raise)
        with pytest.raises(ReleaseRangeError, match="could not read git range"):
            collect_git_range(Path(), "a", "b")

    def test_a_malformed_record_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"no-field-separators", stderr=b"")
        monkeypatch.setattr("farna.core.release_evidence.range.subprocess.run", lambda *_args, **_kwargs: completed)
        with pytest.raises(ReleaseRangeError, match="could not parse a git log record"):
            collect_git_range(Path(), "a", "b")

    def test_an_empty_stdout_yields_no_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
        monkeypatch.setattr("farna.core.release_evidence.range.subprocess.run", lambda *_args, **_kwargs: completed)

        assert not collect_git_range(Path(), "a", "b")


class TestRefParsing:
    def test_refs_of_handles_a_non_list_value(self) -> None:
        from farna.core.release_evidence.collect import _refs_of

        assert not _refs_of(None)

    def test_refs_of_keeps_only_non_empty_string_refs(self) -> None:
        from farna.core.release_evidence.collect import _refs_of

        assert _refs_of([{"ref": 5}, "not-a-mapping", {"ref": ""}, {"ref": "FAR-1"}]) == ["FAR-1"]


class TestContributors:
    def test_committer_and_co_authors_are_collected_case_insensitively(self) -> None:
        message = "x\n\nco-authored-by: Pair <Pair@Example.com>\nCo-Authored-By: bare@example.com\nSigned-off-by: <no@example.com>\n"
        range_ = build_release_range("a", "b", [{"sha": "1", "subject": "x", "author_email": "A@x.com", "committer_email": " C@x.com ", "message": message}])

        (commit,) = range_.commits
        assert commit.co_author_emails == ("bare@example.com", "pair@example.com")
        assert commit.contributor_emails() == {"a@x.com", "c@x.com", "bare@example.com", "pair@example.com"}
        assert commit.to_json()["committer_email"] == "C@x.com"

    def test_mixed_bracketed_and_bare_addresses_are_both_collected(self) -> None:
        message = "fix\n\nCo-authored-by: A <a@x.com>, b@x.com\n"
        range_ = build_release_range("a", "b", [{"sha": "1", "subject": "fix", "author_email": "dev@x.com", "message": message}])

        (commit,) = range_.commits
        assert commit.co_author_emails == ("a@x.com", "b@x.com")

    def test_bare_addresses_strip_surrounding_punctuation(self) -> None:
        message = "fix\n\nCo-authored-by: bob@example.com.\nCo-authored-by: (carol@example.com)\n"
        range_ = build_release_range("a", "b", [{"sha": "1", "subject": "fix", "author_email": "dev@x.com", "message": message}])

        (commit,) = range_.commits
        assert commit.co_author_emails == ("bob@example.com", "carol@example.com")

    @pytest.mark.parametrize("address", ["...@example.com", "bob@..."])
    def test_a_bare_token_with_an_empty_side_after_stripping_is_ignored(self, address: str) -> None:
        range_ = build_release_range("a", "b", [{"sha": "1", "subject": "fix", "author_email": "dev@x.com", "message": f"fix\n\nCo-authored-by: {address}\n"}])

        (commit,) = range_.commits
        assert not commit.co_author_emails

    @pytest.mark.parametrize(("from_ref", "to_ref"), [("--output=x", "b"), ("a", "-x")])
    def test_a_ref_that_looks_like_an_option_is_refused(self, tmp_path, from_ref: str, to_ref: str) -> None:
        with pytest.raises(ReleaseRangeError, match="must not start with"):
            collect_git_range(tmp_path, from_ref, to_ref)
