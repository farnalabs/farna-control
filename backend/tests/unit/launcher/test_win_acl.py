"""Unit tests for the Windows owner-only DACL seam (FAR-3123).

The real ``win_acl`` decision logic is driven on EVERY host through an injected
:class:`WindowsAclApi` stand-in (only the OS calls are replaced), so the
owner-only shape, inherited-ACL refusal, widened-DACL refusal and fail-closed
behaviour are covered by ordinary Linux CI. The ``windows_only`` tests at the
bottom exercise the REAL Win32 calls and skip cleanly everywhere else.

This module also exports :class:`FakeAclApi` and :func:`install_fake_win_acl`
for the secrets/config/evidence/doctor tests, so exactly one fake models the
OS across the launcher suite.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import farna.launcher.win_acl as win_acl
from farna.launcher.platform import is_windows
from farna.launcher.win_acl import (
    ACCESS_ALLOWED_ACE_TYPE,
    ACCESS_DENIED_ACE_TYPE,
    DaclEntry,
    SecurityInfo,
)


class FakeAclApi:
    """Deterministic ``WindowsAclApi`` stand-in: replaces ONLY the OS calls.

    The real :func:`win_acl.harden_owner_only` / :func:`win_acl.verify_owner_only`
    logic runs against it, so the state machine under test is production code,
    never a re-implementation.
    """

    def __init__(self, sid: str = "S-1-5-21-1000") -> None:
        self.sid = sid
        self.security: dict[str, SecurityInfo] = {}
        self.set_calls: list[tuple[str, str]] = []
        #: What the next ``set_owner_only_dacl`` leaves behind (defaults to the
        #: correct owner-only protected DACL).
        self.set_result: SecurityInfo | None = None
        self.set_raises: Exception | None = None
        self.current_user_sid_raises: Exception | None = None

    def current_user_sid(self) -> str:
        if self.current_user_sid_raises is not None:
            raise self.current_user_sid_raises
        return self.sid

    def set_owner_only_dacl(self, path: str, owner_sid: str) -> None:
        self.set_calls.append((path, owner_sid))
        if self.set_raises is not None:
            raise self.set_raises
        self.security[path] = self.set_result if self.set_result is not None else _owner_only(owner_sid)

    def read_security(self, path: str) -> SecurityInfo:
        return self.security[path]

    def seed(self, path: Path, info: SecurityInfo) -> None:
        self.security[str(path)] = info


def _owner_only(owner_sid: str) -> SecurityInfo:
    return SecurityInfo(
        owner_sid=owner_sid,
        dacl_protected=True,
        dacl=(DaclEntry(sid=owner_sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),),
    )


def install_fake_win_acl(monkeypatch: pytest.MonkeyPatch, sid: str = "S-1-5-21-1000") -> FakeAclApi:
    """Point ``win_acl``'s OS-call seam at a fresh :class:`FakeAclApi`."""
    fake = FakeAclApi(sid=sid)
    monkeypatch.setattr(win_acl, "default_api", lambda: fake)
    return fake


# ---------------------------------------------------------------------------
# verify_owner_only: the owner-only decision
# ---------------------------------------------------------------------------


def test_verify_accepts_owner_only_protected_dacl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(path, _owner_only(fake.sid))

    assert win_acl.verify_owner_only(path) is None


def test_verify_refuses_an_inherited_dacl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(path, SecurityInfo(owner_sid=fake.sid, dacl_protected=False, dacl=_owner_only(fake.sid).dacl))

    with pytest.raises(win_acl.WindowsAclError, match="not protected"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_a_null_dacl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(path, SecurityInfo(owner_sid=fake.sid, dacl_protected=True, dacl=None))

    with pytest.raises(win_acl.WindowsAclError, match="NULL or absent DACL"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_an_empty_dacl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(path, SecurityInfo(owner_sid=fake.sid, dacl_protected=True, dacl=()))

    with pytest.raises(win_acl.WindowsAclError, match="empty"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_a_grant_to_another_principal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(
        path,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(
                DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
                # S-1-1-0 is Everyone.
                DaclEntry(sid="S-1-1-0", access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
            ),
        ),
    )

    with pytest.raises(win_acl.WindowsAclError, match="another principal"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_a_deny_ace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(
        path,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_DENIED_ACE_TYPE),),
        ),
    )

    with pytest.raises(win_acl.WindowsAclError, match="non-allow ACE"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_an_owner_ace_without_full_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(
        path,
        SecurityInfo(
            owner_sid=fake.sid,
            dacl_protected=True,
            dacl=(DaclEntry(sid=fake.sid, access_mask=0x1, ace_type=ACCESS_ALLOWED_ACE_TYPE),),
        ),
    )

    with pytest.raises(win_acl.WindowsAclError, match="full control"):
        win_acl.verify_owner_only(path)


def test_verify_refuses_a_foreign_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    fake.seed(path, _owner_only("S-1-5-21-9999"))

    with pytest.raises(win_acl.WindowsAclError, match="not the current user"):
        win_acl.verify_owner_only(path)


def test_verify_propagates_a_current_sid_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    fake.current_user_sid_raises = win_acl.WindowsAclError("token unavailable")

    with pytest.raises(win_acl.WindowsAclError, match="token unavailable"):
        win_acl.verify_owner_only(tmp_path / "secrets.json")


def test_describe_violation_asserts_on_an_owner_only_dacl() -> None:
    # The description helper is only ever called after _dacl_is_owner_only has
    # rejected a DACL, so an owner-only DACL is an invariant violation, never a
    # silent "not owner-only" fallback.
    info = _owner_only("S-1-5-21-1000")

    with pytest.raises(AssertionError, match="unreachable"):
        win_acl._describe_violation(info, info.owner_sid)


# ---------------------------------------------------------------------------
# harden_owner_only: apply + verify, fail closed
# ---------------------------------------------------------------------------


def test_harden_applies_the_owner_dacl_then_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    path.write_text("x", encoding="utf-8")

    win_acl.harden_owner_only(path)

    assert fake.set_calls == [(str(path), fake.sid)]
    assert fake.security[str(path)].owner_sid == fake.sid


def test_harden_fails_closed_when_the_applied_dacl_is_widened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    path = tmp_path / "secrets.json"
    # Simulate a set that silently fails to replace the inherited grant.
    fake.set_result = SecurityInfo(
        owner_sid=fake.sid,
        dacl_protected=True,
        dacl=(
            DaclEntry(sid=fake.sid, access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
            DaclEntry(sid="S-1-1-0", access_mask=win_acl._FILE_ALL_ACCESS, ace_type=ACCESS_ALLOWED_ACE_TYPE),
        ),
    )

    with pytest.raises(win_acl.WindowsAclError, match="another principal"):
        win_acl.harden_owner_only(path)


def test_harden_propagates_a_set_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install_fake_win_acl(monkeypatch)
    fake.set_raises = win_acl.WindowsAclError("SetNamedSecurityInfoW failed (winerror 5)")

    with pytest.raises(win_acl.WindowsAclError, match="winerror 5"):
        win_acl.harden_owner_only(tmp_path / "secrets.json")


# ---------------------------------------------------------------------------
# Real Win32 calls — Windows only (skip cleanly on Linux CI)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not is_windows(), reason="real Win32 DACL calls are Windows-only (validated on a Windows host under FAR-3124)")
def test_real_harden_then_verify_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    path.write_text("{}", encoding="utf-8")

    win_acl.harden_owner_only(path)

    assert win_acl.verify_owner_only(path) is None


@pytest.mark.skipif(not is_windows(), reason="real Win32 DACL calls are Windows-only (validated on a Windows host under FAR-3124)")
def test_real_verify_refuses_after_granting_everyone(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    path.write_text("{}", encoding="utf-8")
    win_acl.harden_owner_only(path)
    # Widen the DACL in place: grant Everyone (S-1-1-0) read.
    subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True, timeout=30)  # noqa: S603,S607

    with pytest.raises(win_acl.WindowsAclError):
        win_acl.verify_owner_only(path)
