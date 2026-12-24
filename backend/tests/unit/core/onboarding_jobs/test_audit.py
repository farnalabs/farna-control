"""Immutable audit contract tests."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta, timezone

import pytest

from farna.core.onboarding_jobs import (
    ALLOWED_DETAIL_FIELDS,
    AuditContractError,
    AuditEvent,
    AuditEventType,
    JobKind,
    build_audit_event,
)

_AWARE = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def _details_for(event_type: AuditEventType) -> dict[str, object]:
    mapping: dict[AuditEventType, dict[str, object]] = {
        AuditEventType.AUTHENTICATED: {"credential_identity": "bot-user"},
        AuditEventType.CREDENTIAL_SCOPE: {"credential_identity": "bot-user", "credential_scopes": ["pr.review"]},
        AuditEventType.WORKSPACE_DECISION: {"workspace_decision": "fresh-branch"},
        AuditEventType.INPUT_HASHED: {"input_sha256": "abc123"},
        AuditEventType.TOOL_CALL: {"tool": "git"},
        AuditEventType.CHANGED_PATHS: {"changed_paths": ["src/app.py"]},
        AuditEventType.COMMIT_RECORDED: {"commit_sha": "deadbeef"},
        AuditEventType.PR_RECORDED: {"pr_id": "42", "pr_url": "https://forge.test/pr/42"},
        AuditEventType.REVIEW_RECORDED: {"review_id": "7", "review_url": "https://forge.test/pr/1#r7"},
        AuditEventType.REFUSAL: {"refusal_reason": "scope exceeded"},
        AuditEventType.RECOVERY: {"recovery_action": "stop_and_preserve"},
    }
    return mapping[event_type]


@pytest.mark.parametrize("event_type", list(AuditEventType))
def test_every_audit_event_builds_with_required_fields(event_type: AuditEventType) -> None:
    event = build_audit_event(event_type, job=JobKind.DELIVER_A_TICKET, details=_details_for(event_type), occurred_at=_AWARE)
    assert event.event_type is event_type
    assert event.job is JobKind.DELIVER_A_TICKET
    assert event.occurred_at == _AWARE
    for key in _details_for(event_type):
        assert key in dict(event.details)


def test_audit_event_is_immutable() -> None:
    event = build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": "git"}, occurred_at=_AWARE)
    assert isinstance(event, AuditEvent)
    assert isinstance(event.details, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.job = JobKind.REVIEW_A_PR  # type: ignore[misc]  # asserting the frozen dataclass rejects assignment
    copied = dict(event.details)
    copied["tool"] = "changed"
    assert dict(event.details)["tool"] == "git"


def test_audit_event_rejects_missing_required_and_unknown_fields() -> None:
    with pytest.raises(AuditContractError) as missing:
        build_audit_event(AuditEventType.PR_RECORDED, job=JobKind.DELIVER_A_TICKET, details={"pr_id": "1"}, occurred_at=_AWARE)
    assert "pr_url" in str(missing.value)
    with pytest.raises(AuditContractError) as unknown:
        build_audit_event(
            AuditEventType.TOOL_CALL,
            job=JobKind.FIND_AND_FIX,
            details={"tool": "git", "authorization": "Bearer secret"},
            occurred_at=_AWARE,
        )
    assert "authorization" in str(unknown.value)
    assert "authorization" not in ALLOWED_DETAIL_FIELDS


def test_audit_event_rejects_unknown_type_and_job() -> None:
    with pytest.raises(ValueError, match="not-an-event"):
        build_audit_event("not-an-event", job=JobKind.FIND_AND_FIX, details={}, occurred_at=_AWARE)
    with pytest.raises(ValueError, match="nope"):
        build_audit_event(AuditEventType.TOOL_CALL, job="nope", details={"tool": "git"}, occurred_at=_AWARE)


def test_audit_scrubs_secrets_and_host_paths() -> None:
    event = build_audit_event(
        AuditEventType.AUTHENTICATED,
        job=JobKind.FIND_AND_FIX,
        details={
            "credential_identity": "token=topsecret",
            "target": "/home/dev/repo/file.py",
            "credential_scopes": ("C:\\Users\\dev\\repo", "C:/Users/dev/repo", "\\\\server\\share\\repo", "https://u:p@forge.test"),
        },
        occurred_at=_AWARE,
    )
    details = dict(event.details)
    assert details["credential_identity"] == "token=[REDACTED]"
    assert "topsecret" not in str(details)
    assert details["target"] == "<host-path>"
    assert details["credential_scopes"] == ("<host-path>", "<host-path>", "<host-path>", "https://u:[REDACTED]@forge.test")


def test_audit_host_path_scrubbing_respects_path_boundaries_and_roots() -> None:
    event = build_audit_event(
        AuditEventType.AUTHENTICATED,
        job=JobKind.FIND_AND_FIX,
        details={
            "credential_identity": "bot",
            "target": "src/home/app.py",
            "credential_scopes": (
                "feature/Users/x",
                "docs/root/guide.md",
                "/etc/passwd",
                "/var/log/app.log",
                "/opt/tool/bin",
                "/tmp/scratch",
                "file:///home/dev/repo/a.py",
                "(/mnt/data/x)",
                "/srv/app",
                "/private/var/db",
                "/usr/local/bin/tool",
                "/media/usb/disk",
                "/Volumes/External/backup",
                "/home/dev/my repo/file.py",
                "C:/Users/dev/My Documents/secret.txt",
                "/proc/self/environ",
                "/run/secrets/x",
                "/dev/null",
                "/bin/bash",
                "/Library/Application Support/x",
                "/Applications/Tool.app",
            ),
        },
        occurred_at=_AWARE,
    )
    details = dict(event.details)
    assert details["target"] == "src/home/app.py"
    assert (
        details["credential_scopes"]
        == (
            "feature/Users/x",
            "docs/root/guide.md",
            "<host-path>",
            "<host-path>",
            "<host-path>",
            "<host-path>",
            "<host-path>",
            "(<host-path>)",
        )
        + ("<host-path>",) * 13
    )


def test_audit_scrubs_relative_environment_and_bare_host_roots() -> None:
    event = build_audit_event(
        AuditEventType.AUTHENTICATED,
        job=JobKind.FIND_AND_FIX,
        details={
            "credential_identity": "Basic Zm9vOmJhcg==",
            "target": "~/.ssh/id_rsa",
            "credential_scopes": (
                "$HOME/.aws/credentials",
                "${HOME}/.config",
                "%USERPROFILE%\\secret.txt",
                "/etc",
                "/home",
                "../home/user",
                "./home/user",
            ),
        },
        occurred_at=_AWARE,
    )
    details = dict(event.details)
    assert "Zm9vOmJhcg==" not in details["credential_identity"]
    assert details["target"] == "<host-path>"
    assert details["credential_scopes"] == (
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "..<host-path>",
        ".<host-path>",
    )


def test_audit_scrubs_windows_powershell_and_container_roots() -> None:
    event = build_audit_event(
        AuditEventType.AUTHENTICATED,
        job=JobKind.FIND_AND_FIX,
        details={
            "credential_identity": "bot",
            "target": "See /etc/passwd for details",
            "credential_scopes": (
                "..\\Users\\dev\\secret.txt",
                "\\Users\\dev\\secret.txt",
                "\\Program Files\\App\\data.txt",
                "C:\\Program Files (x86)\\App\\data.txt",
                "$env:USERPROFILE\\secret.txt",
                "/app/main.py",
                "/workspace/repo/x",
                "/c/Users/dev/secret.txt",
                "C:Users\\dev\\secret.txt",
                "/cygdrive/c/Users/dev/x",
                "\\\\wsl$\\Ubuntu\\home\\dev\\secret.txt",
                "\\users\\alice\\secret.txt",
                "c:users\\alice\\secret.txt",
                "C:/program files (x86)/App/data.txt",
                "//wsl$/Ubuntu/home/dev/x",
                "\\\\?\\UNC\\server\\share\\x",
                "C:Users",
                "${env:USERPROFILE}\\x",
                "FILE://localhost/home/x",
                "/data/secret",
                "/src/app/main.py",
            ),
        },
        occurred_at=_AWARE,
    )
    details = dict(event.details)
    assert details["target"] == "See <host-path>"
    assert details["credential_scopes"] == (
        "..<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
        "<host-path>",
    )


def test_audit_scrubs_terminal_space_paths_and_url_windows_forms() -> None:
    event = build_audit_event(
        AuditEventType.AUTHENTICATED,
        job=JobKind.FIND_AND_FIX,
        details={
            "credential_identity": "bot",
            "target": "/home/dev/my repo",
            "credential_scopes": (
                "/Users/Alice Smith",
                "/mnt/data/my file.txt",
                "C:\\Program Files",
                "C:\\Program Files (x86)\\App\\x",
                "C:Users/dev/secret.txt",
                "C:Windows/System32",
                "file://localhost/Users/dev/x",
                "file://localhost/home/dev/x",
                "$Env:USERPROFILE\\x",
                "\\Program Files (x86)\\App\\x",
            ),
        },
        occurred_at=_AWARE,
    )
    details = dict(event.details)
    assert details["target"] == "<host-path>"
    assert details["credential_scopes"] == ("<host-path>",) * 10


def test_audit_accepts_frozenset_scopes_from_validator() -> None:
    from farna.core.onboarding_jobs import JobKind as ScopeJobKind
    from farna.core.onboarding_jobs import validate_credential_scopes

    scopes = validate_credential_scopes(ScopeJobKind.REVIEW_A_PR, {"pr.review"})
    event = build_audit_event(
        AuditEventType.CREDENTIAL_SCOPE,
        job=JobKind.REVIEW_A_PR,
        details={"credential_identity": "bot", "credential_scopes": scopes},
        occurred_at=_AWARE,
    )
    assert dict(event.details)["credential_scopes"] == ("pr.review",)
    unsorted_event = build_audit_event(
        AuditEventType.CREDENTIAL_SCOPE,
        job=JobKind.REVIEW_A_PR,
        details={"credential_identity": "bot", "credential_scopes": {"push", "pr.create"}},
        occurred_at=_AWARE,
    )
    assert dict(unsorted_event.details)["credential_scopes"] == ("pr.create", "push")


def test_audit_changed_paths_must_be_repository_relative_sequences() -> None:
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": "src/a.py"}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": [""]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["/abs/a.py"]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["a/../b"]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["a\\..\\b"]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["\\abs\\a.py"]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["C:/a.py"]}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": [1]}, occurred_at=_AWARE)
    accepted = build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": ["src\\app.py"]}, occurred_at=_AWARE)
    assert dict(accepted.details)["changed_paths"] == ("src\\app.py",)


def test_audit_detail_values_must_be_simple_and_timestamps_aware() -> None:
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": {"nested": "x"}}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": 1.5}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": b"bytes"}, occurred_at=_AWARE)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.CHANGED_PATHS, job=JobKind.FIND_AND_FIX, details={"changed_paths": 1}, occurred_at=_AWARE)
    naive = datetime(2026, 12, 23, 12, 0)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": "git"}, occurred_at=naive)
    with pytest.raises(AuditContractError):
        build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": "git"}, occurred_at="not-a-datetime")  # type: ignore[arg-type]  # asserts runtime type guard
    offset = build_audit_event(
        AuditEventType.TOOL_CALL,
        job=JobKind.FIND_AND_FIX,
        details={"tool": "git", "target": ("a", 1, True)},
        occurred_at=datetime(2026, 12, 23, 12, 0, tzinfo=timezone(timedelta(hours=1))),
    )
    assert dict(offset.details)["target"] == ("a", 1, True)


def test_audit_default_timestamp_is_utc_aware() -> None:
    event = build_audit_event(AuditEventType.TOOL_CALL, job=JobKind.FIND_AND_FIX, details={"tool": "git"})
    assert event.occurred_at.tzinfo is not None
    assert event.occurred_at.utcoffset() == timedelta(0)
