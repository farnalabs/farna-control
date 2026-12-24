"""Drive the REAL ``_Win32AclApi`` ctypes marshalling on Linux (FAR-3123).

The production Win32 implementation cannot call the real OS from Linux, but its
ctypes plumbing - argument shapes, SID conversion, ACL/ACE walking and the
security-descriptor control flags - is ordinary code that must be covered and
correct. These tests replace ONLY ``ctypes.WinDLL`` with a deterministic fake so
``_Win32AclApi``'s methods run end-to-end on every host, exactly as the FAR-2346
mutex suite drives the real binding body through a stand-in ``kernel32``. The
actual Win32 calls against a live file are the ``skipif not is_windows()`` tests
in ``test_win_acl.py`` (deferred to a Windows host under FAR-3124).
"""

from __future__ import annotations

import ctypes
from pathlib import Path

import pytest

import farna.launcher.win_acl as win_acl

_CURRENT_SID_PTR = 0x1000
_CURRENT_SID = "S-1-5-21-1000"


class _Fn:
    """A Win32 function stand-in that also accepts restype/argtypes assignment."""

    def __init__(self, impl: object) -> None:
        self._impl = impl
        self.restype: object = None
        self.argtypes: object = None

    def __call__(self, *args: object, **kwargs: object) -> object:
        return self._impl(*args, **kwargs)  # type: ignore[operator]


def _set(arg: object, value: int) -> None:
    """Set the ``.value`` of a ctypes scalar reached through ``byref``."""
    arg._obj.value = value  # type: ignore[attr-defined]


class FakeWin32:
    """Deterministic ``advapi32``/``kernel32`` stand-in for the real ACL calls."""

    def __init__(self) -> None:
        self.fail: set[str] = set()
        self.dacl_present = True
        self.dacl_protected = True
        self.ace_structs: list[win_acl._AccessAce] = []
        #: The owner SID pointer/string returned by GetNamedSecurityInfoW and
        #: recognised by ConvertSidToStringSidW, so a test can model a foreign
        #: owner. Every other non-zero SID pointer maps to ``_CURRENT_SID``.
        self.owner_sid_ptr = _CURRENT_SID_PTR
        self.owner_sid_string = _CURRENT_SID
        #: Recorded SetNamedSecurityInfoW argument tuples: (path, object type,
        #: SecurityInformation flags, owner SID pointer, group, DACL, SACL).
        self.set_named_security_info_calls: list[tuple[object, object, int, object, object, object, object]] = []
        self.GetCurrentProcess = _Fn(lambda: 0xAA)
        self.CloseHandle = _Fn(lambda _handle: 1)
        self.LocalFree = _Fn(lambda _ptr: 0)
        self.OpenProcessToken = _Fn(self._open_token)
        self.GetTokenInformation = _Fn(self._get_token_information)
        self.ConvertSidToStringSidW = _Fn(self._convert_sid_to_string)
        self.ConvertStringSidToSidW = _Fn(self._convert_string_to_sid)
        self.GetNamedSecurityInfoW = _Fn(self._get_named_security_info)
        self.GetSecurityDescriptorControl = _Fn(self._get_security_descriptor_control)
        self.GetAclInformation = _Fn(self._get_acl_information)
        self.GetAce = _Fn(self._get_ace)
        self.GetLengthSid = _Fn(lambda _sid: 28)
        self.InitializeAcl = _Fn(self._initialize_acl)
        self.AddAccessAllowedAce = _Fn(self._add_access_allowed_ace)
        self.SetNamedSecurityInfoW = _Fn(self._set_named_security_info)

    def _ok(self, name: str) -> bool:
        return name not in self.fail

    def _open_token(self, _process: object, _access: object, token: object) -> int:
        if not self._ok("OpenProcessToken"):
            return 0
        _set(token, 0xBEEF)
        return 1

    def _get_token_information(self, _token: object, _cls: object, buffer: object, _size: object, size_ref: object) -> int:
        if buffer is None:
            _set(size_ref, 64)
            return 0
        if not self._ok("GetTokenInformation"):
            return 0
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = _CURRENT_SID_PTR
        return 1

    def _convert_sid_to_string(self, sid: object, out: object) -> int:
        if not self._ok("ConvertSidToStringSidW"):
            return 0
        pointer = sid.value if isinstance(sid, ctypes.c_void_p) else int(sid)  # type: ignore[arg-type]
        # The ACE's SID lives at an offset inside a real struct; map any address
        # to the current user's SID string, except the configured file owner
        # pointer, which maps to the test's chosen owner SID string.
        if pointer == self.owner_sid_ptr:
            out._obj.value = self.owner_sid_string  # type: ignore[attr-defined]
        elif pointer != 0:
            out._obj.value = _CURRENT_SID  # type: ignore[attr-defined]
        else:
            out._obj.value = ""  # type: ignore[attr-defined]
        return 1

    def _convert_string_to_sid(self, _sid_string: object, out: object) -> int:
        if not self._ok("ConvertStringSidToSidW"):
            return 0
        _set(out, _CURRENT_SID_PTR)
        return 1

    def _get_named_security_info(self, _path: object, _obj: object, _info: object, owner: object, _group: object, dacl: object, _sacl: object, sd: object) -> int:
        if not self._ok("GetNamedSecurityInfoW"):
            return 0x5
        _set(owner, self.owner_sid_ptr)
        if dacl is not None:
            _set(dacl, 0xDAC1 if self.dacl_present else 0)
        _set(sd, 0x5EC0)
        return 0

    def _get_security_descriptor_control(self, _sd: object, control: object, revision: object) -> int:
        if not self._ok("GetSecurityDescriptorControl"):
            return 0
        flags = 0
        if self.dacl_present:
            flags |= win_acl._SE_DACL_PRESENT
        if self.dacl_protected:
            flags |= win_acl._SE_DACL_PROTECTED
        _set(control, flags)
        _set(revision, 1)
        return 1

    def _get_acl_information(self, _dacl: object, info: object, _length: object, _cls: object) -> int:
        if not self._ok("GetAclInformation"):
            return 0
        info._obj.AceCount = len(self.ace_structs)  # type: ignore[attr-defined]
        return 1

    def _get_ace(self, _dacl: object, index: object, ace: object) -> int:
        if not self._ok("GetAce"):
            return 0
        _set(ace, ctypes.addressof(self.ace_structs[index]))  # type: ignore[index]
        return 1

    def _initialize_acl(self, _acl: object, _size: object, _revision: object) -> int:
        return 1 if self._ok("InitializeAcl") else 0

    def _add_access_allowed_ace(self, _acl: object, _revision: object, _mask: object, _sid: object) -> int:
        return 1 if self._ok("AddAccessAllowedAce") else 0

    def _set_named_security_info(
        self,
        path: object,
        object_type: object,
        security_info: int,
        owner: object,
        group: object,
        dacl: object,
        sacl: object,
    ) -> int:
        self.set_named_security_info_calls.append((path, object_type, security_info, owner, group, dacl, sacl))
        return 0 if self._ok("SetNamedSecurityInfoW") else 0x5


def _install(monkeypatch: pytest.MonkeyPatch) -> FakeWin32:
    fake = FakeWin32()
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name, use_last_error: fake, raising=False)
    return fake


def _ace(ace_type: int = win_acl.ACCESS_ALLOWED_ACE_TYPE) -> win_acl._AccessAce:
    ace = win_acl._AccessAce()
    ace.Header.AceType = ace_type
    ace.Mask = win_acl._FILE_ALL_ACCESS
    return ace


def test_default_api_returns_the_win32_implementation(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)

    api = win_acl.default_api()

    assert isinstance(api, win_acl._Win32AclApi)
    assert api.current_user_sid() == _CURRENT_SID


def test_init_requires_windll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(ctypes, "WinDLL", raising=False)

    with pytest.raises(win_acl.WindowsAclError, match="only available on Windows"):
        win_acl._Win32AclApi()


def test_current_user_sid_reads_the_token_user(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)

    assert win_acl._Win32AclApi().current_user_sid() == _CURRENT_SID


def test_current_user_sid_open_token_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.fail.add("OpenProcessToken")

    with pytest.raises(win_acl.WindowsAclError, match="OpenProcessToken"):
        win_acl._Win32AclApi().current_user_sid()


def test_current_user_sid_empty_size(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.GetTokenInformation = _Fn(lambda _t, _c, _b, _s, size_ref: (_set(size_ref, 0), 0)[1])

    with pytest.raises(win_acl.WindowsAclError, match="no size"):
        win_acl._Win32AclApi().current_user_sid()


def test_current_user_sid_token_information_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.fail.add("GetTokenInformation")

    with pytest.raises(win_acl.WindowsAclError, match="GetTokenInformation"):
        win_acl._Win32AclApi().current_user_sid()


def test_sid_to_string_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.fail.add("ConvertSidToStringSidW")

    with pytest.raises(win_acl.WindowsAclError, match="ConvertSidToStringSidW"):
        win_acl._Win32AclApi()._sid_to_string(_CURRENT_SID_PTR)


def test_read_security_owner_only(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.ace_structs = [_ace()]

    info = win_acl._Win32AclApi().read_security("/x")

    assert info.owner_sid == _CURRENT_SID
    assert info.dacl_protected is True
    assert info.dacl is not None
    assert len(info.dacl) == 1
    assert info.dacl[0].access_mask == win_acl._FILE_ALL_ACCESS


def test_read_security_null_dacl_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.dacl_present = False

    info = win_acl._Win32AclApi().read_security("/x")

    assert info.dacl is None


def test_read_security_unsupported_ace_type(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.ace_structs = [_ace(ace_type=0x05)]

    info = win_acl._Win32AclApi().read_security("/x")

    assert info.dacl is not None
    assert not info.dacl[0].sid
    assert info.dacl[0].ace_type == 0x05


def test_read_security_named_security_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.fail.add("GetNamedSecurityInfoW")

    with pytest.raises(win_acl.WindowsAclError, match="GetNamedSecurityInfoW"):
        win_acl._Win32AclApi().read_security("/x")


def test_read_security_descriptor_control_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.fail.add("GetSecurityDescriptorControl")

    with pytest.raises(win_acl.WindowsAclError, match="GetSecurityDescriptorControl"):
        win_acl._Win32AclApi().read_security("/x")


def test_read_security_acl_information_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.ace_structs = [_ace()]
    fake.fail.add("GetAclInformation")

    with pytest.raises(win_acl.WindowsAclError, match="GetAclInformation"):
        win_acl._Win32AclApi().read_security("/x")


def test_read_security_get_ace_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.ace_structs = [_ace()]
    fake.fail.add("GetAce")

    with pytest.raises(win_acl.WindowsAclError, match="GetAce"):
        win_acl._Win32AclApi().read_security("/x")


def test_set_owner_only_dacl_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)

    # No exception means the DACL build + SetNamedSecurityInfoW succeeded.
    assert win_acl._Win32AclApi().set_owner_only_dacl("/x", _CURRENT_SID) is None


def test_set_owner_only_dacl_leaves_an_already_current_owner_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)

    assert win_acl._Win32AclApi().set_owner_only_dacl("/x", _CURRENT_SID) is None

    assert len(fake.set_named_security_info_calls) == 1
    call = fake.set_named_security_info_calls[0]
    flags = call[2]
    assert (flags & win_acl._OWNER_SECURITY_INFORMATION) == 0
    assert (flags & win_acl._DACL_SECURITY_INFORMATION) != 0
    assert (flags & win_acl._PROTECTED_DACL_SECURITY_INFORMATION) != 0
    assert call[3] is None
    assert call[5] is not None


def test_set_owner_only_dacl_requests_owner_change_for_a_foreign_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    fake.owner_sid_ptr = 0x2000
    fake.owner_sid_string = "S-1-5-21-9999"

    assert win_acl._Win32AclApi().set_owner_only_dacl("/x", _CURRENT_SID) is None

    assert len(fake.set_named_security_info_calls) == 1
    call = fake.set_named_security_info_calls[0]
    flags = call[2]
    assert (flags & win_acl._OWNER_SECURITY_INFORMATION) != 0
    assert (flags & win_acl._DACL_SECURITY_INFORMATION) != 0
    assert (flags & win_acl._PROTECTED_DACL_SECURITY_INFORMATION) != 0
    assert call[3] is not None


@pytest.mark.parametrize("failing", ["GetNamedSecurityInfoW", "ConvertStringSidToSidW", "InitializeAcl", "AddAccessAllowedAce", "SetNamedSecurityInfoW"])
def test_set_owner_only_dacl_failures(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    fake = _install(monkeypatch)
    fake.fail.add(failing)

    with pytest.raises(win_acl.WindowsAclError):
        win_acl._Win32AclApi().set_owner_only_dacl("/x", _CURRENT_SID)


def test_last_error_reads_get_last_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 183, raising=False)

    assert win_acl._Win32AclApi()._last_error() == 183


def test_last_error_zero_without_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)
    monkeypatch.delattr(ctypes, "get_last_error", raising=False)

    assert win_acl._Win32AclApi()._last_error() == 0


def test_verify_owner_only_runs_against_the_win32_impl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake = _install(monkeypatch)
    fake.ace_structs = [_ace()]
    monkeypatch.setattr(win_acl, "default_api", win_acl._Win32AclApi)

    assert win_acl.verify_owner_only(tmp_path / "secrets.json") is None
