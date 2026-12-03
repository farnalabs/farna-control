"""FAR-2939 — the bug hunter can never emit a pull request.

Proves the entry output contract structurally: the artefact kind comes from the
entry, a caller that asks the bug hunter for a pull request is refused, a bug
issue must carry a reproduction, a failing test and a branch, and the emitted
descriptor has no pull-request field at all.
"""

from __future__ import annotations

import pytest

from farna.core.continuous_improvement.dedupe import CandidateFinding
from farna.core.continuous_improvement.output import (
    ARTEFACT_ISSUE,
    ARTEFACT_PULL_REQUEST,
    ENTRY_BUG_HUNTER,
    ENTRY_IMPROVE_CODEBASE,
    build_entry_output,
    entry_artefact_kind,
)


def _finding() -> CandidateFinding:
    return CandidateFinding(path="src/app.py", title="Crash on empty input")


def _bug_output(**overrides: str):
    kwargs: dict[str, str] = {
        "finding": _finding(),
        "title": "Crash on empty input",
        "body": "Reproduction and candidate fix attached.",
        "reproduction": "run parse('') -> IndexError",
        "failing_test": "tests/unit/test_parse.py::test_empty_input",
        "candidate_branch": "bugfix/empty-input",
        "candidate_fix": "guard the empty list before indexing",
    }
    kwargs.update(overrides)
    return build_entry_output(ENTRY_BUG_HUNTER, **kwargs)  # type: ignore[arg-type]


def test_entry_artefact_kind_is_fixed() -> None:
    assert entry_artefact_kind(ENTRY_BUG_HUNTER) == ARTEFACT_ISSUE
    assert entry_artefact_kind(ENTRY_IMPROVE_CODEBASE) == ARTEFACT_PULL_REQUEST


def test_bug_hunter_output_is_an_issue_and_has_no_pull_request_field() -> None:
    output = _bug_output()
    assert output.artefact_kind == ARTEFACT_ISSUE
    payload = output.to_dict()
    assert payload["output_kind"] == ARTEFACT_ISSUE
    assert "pull_request" not in payload
    assert "pull_request_url" not in payload
    assert payload["candidate_branch"] == "bugfix/empty-input"


def test_bug_hunter_refuses_a_requested_pull_request() -> None:
    with pytest.raises(ValueError, match="may only produce 'issue'"):
        build_entry_output(
            ENTRY_BUG_HUNTER,
            finding=_finding(),
            title="Crash",
            body="body",
            reproduction="repro",
            failing_test="test",
            candidate_branch="branch",
            candidate_fix="fix",
            requested_kind=ARTEFACT_PULL_REQUEST,
        )


def test_bug_hunter_requires_its_evidence() -> None:
    with pytest.raises(ValueError, match="reproduction"):
        _bug_output(reproduction="")


def test_improve_codebase_emits_a_pull_request() -> None:
    output = build_entry_output(
        ENTRY_IMPROVE_CODEBASE,
        finding=_finding(),
        title="Remove the duplicate handler",
        body="Identical handlers; keep the tested one.",
        candidate_branch="chore/duplicate-handler",
        requested_kind=ARTEFACT_PULL_REQUEST,
    )
    assert output.artefact_kind == ARTEFACT_PULL_REQUEST
    assert output.to_dict()["output_kind"] == ARTEFACT_PULL_REQUEST


def test_unknown_entry_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown continuous-improvement entry"):
        entry_artefact_kind("not-an-entry")


def test_title_and_body_are_required() -> None:
    with pytest.raises(ValueError, match="non-empty title"):
        build_entry_output(ENTRY_IMPROVE_CODEBASE, finding=_finding(), title="  ", body="body")
    with pytest.raises(ValueError, match="non-empty body"):
        build_entry_output(ENTRY_IMPROVE_CODEBASE, finding=_finding(), title="title", body="  ")
