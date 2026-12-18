"""Windows owner-only DACL hardening for the launcher's credential files; see FAR-3123.

POSIX ``0o600`` mode bits are a no-op on Windows: a file created under the
per-user data dir still inherits whatever discretionary ACL (DACL) its parent
carries. On a shared box another local principal that can read
``%LOCALAPPDATA%`` could therefore read ``secrets.json``, ``config.env`` or the
Ed25519 evidence signing key - and, with the signing key, forge evidence packs.

This module replaces "0600" with the real Windows primitive:

* :func:`harden_owner_only` REPLACES the file's DACL with a single
  ACCESS_ALLOWED ACE for the current user's SID and marks the DACL PROTECTED
  (``SE_DACL_PROTECTED``) so nothing is inherited again. There is no way to
  "inherit back" after the fact, so a later parent-ACL change cannot re-widen
  the file. It requests an owner change only when the file's current owner
  differs from the current user, because setting the owner needs WRITE_OWNER
  even when the SID is unchanged.
* :func:`verify_owner_only` reads the DACL back and fails CLOSED unless the
  owner is the current user, the DACL is protected, it is not NULL, and every
  ACE grants full control to that owner and nobody else. A widened or
  inherited DACL is refused rather than silently re-tightened, exactly as the
  ticket requires.

The OS calls live behind the :class:`WindowsAclApi` seam. Production uses
:class:`_Win32AclApi` (ctypes over ``advapi32``/``kernel32``); unit tests inject
a fake so the DECISION logic - owner-only shape, inherited-ACL refusal, widened
DACL refusal, fail-closed on a bad owner - is exercised on every host, exactly
as the FAR-2346 named-mutex seam injects ``kernel32``. The real Win32 calls are
covered only by ``skipif not is_windows()`` tests; end-to-end enforcement on a
live Windows host is validated under FAR-3124.
"""

from __future__ import annotations

# ``ctypes`` is a stdlib module on every platform; importing it never loads a
# Win32 library (that only happens in ``ctypes.WinDLL``), so this module stays
# import-safe on Linux while the ctypes structures below are always defined.
import ctypes as _ctypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ACCESS_ALLOWED_ACE_TYPE",
    "ACCESS_DENIED_ACE_TYPE",
    "DaclEntry",
    "SecurityInfo",
    "WindowsAclApi",
    "WindowsAclError",
    "default_api",
    "harden_owner_only",
    "verify_owner_only",
]

#: Windows ACE types (``winnt.h``). ``ACCESS_ALLOWED_ACE_TYPE`` grants access;
#: ``ACCESS_DENIED_ACE_TYPE`` denies it. Any other type (object ACEs and the
#: like) makes a DACL "not our owner-only shape" and is refused.
ACCESS_ALLOWED_ACE_TYPE = 0x00
ACCESS_DENIED_ACE_TYPE = 0x01

#: ``FILE_ALL_ACCESS`` - the access mask the owner ACE must grant so the owner
#: can always read/write/delete its own credential file.
_FILE_ALL_ACCESS = 0x001F01FF

# ---- Win32 constants (WinNT.h / AccCtrl.h / Security.h / WinBase.h) --------
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_TOKEN_QUERY = 0x00000008
_TOKEN_USER = 1
_SE_DACL_PROTECTED = 0x1000
_SE_DACL_PRESENT = 0x0004
_ACL_REVISION = 2
_ACL_SIZE_INFORMATION_CLASS = 2

#: ``sizeof(ACL)`` (revision + size + ace count + reserved) in bytes.
_ACL_HEADER_BYTES = 8
#: ``ACCESS_ALLOWED_ACE`` up to (but excluding) ``SidStart``: ACE_HEADER + Mask.
_ACCESS_ACE_BASE_BYTES = 8


class WindowsAclError(RuntimeError):
    """Raised when a DACL cannot be applied or does not meet the owner-only contract."""


@dataclass(frozen=True)
class DaclEntry:
    """One ACE, reduced to the facts the owner-only decision needs."""

    #: The trustee SID in string form (``S-1-5-21-...``); ``""`` for an ACE
    #: type this module does not model (always treated as "not owner-only").
    sid: str
    access_mask: int
    ace_type: int


@dataclass(frozen=True)
class SecurityInfo:
    """The security facts read back from one file.

    ``dacl`` is ``None`` for a NULL DACL (which grants everyone full control)
    or a file with no DACL present - both unsafe, so both are refused.
    """

    owner_sid: str
    dacl_protected: bool
    dacl: tuple[DaclEntry, ...] | None


#: Structural type of the OS-call seam. Production is
#: :class:`_Win32AclApi`; tests inject a fake implementing ``current_user_sid``,
#: ``set_owner_only_dacl`` and ``read_security``. Kept as ``Any`` so the seam
#: adds no coverage-bearing protocol stub lines; the contract is documented on
#: :func:`default_api`.
WindowsAclApi = Any


def default_api() -> WindowsAclApi:
    """Return the production :class:`WindowsAclApi` (Windows only).

    The seam is three methods: ``current_user_sid() -> str``,
    ``set_owner_only_dacl(path, owner_sid)`` and ``read_security(path) ->
    SecurityInfo``. Tests monkeypatch this seam rather than monkeypatching
    ctypes, so the decision logic below runs unchanged against a fake on Linux.
    """
    return _Win32AclApi()


def _dacl_is_owner_only(info: SecurityInfo, owner_sid: str) -> bool:
    """Whether *info* is exactly "owner gets full control, nobody else, no inheritance"."""
    if not info.dacl_protected:
        # Inheritance enabled: ACEs from the parent could reappear at any time.
        return False
    if not info.dacl:
        # None = NULL/no DACL (everyone full control); () = empty DACL (deny all).
        return False
    for entry in info.dacl:
        if entry.ace_type != ACCESS_ALLOWED_ACE_TYPE:
            return False
        if entry.sid != owner_sid:
            # Any grant to another principal is a widened DACL.
            return False
        if (entry.access_mask & _FILE_ALL_ACCESS) != _FILE_ALL_ACCESS:
            # The owner must retain full control of its own credential file.
            return False
    return True


def _describe_violation(info: SecurityInfo, owner_sid: str) -> str:
    """A human-readable reason *info* is not owner-only (assumes it is not)."""
    if not info.dacl_protected:
        return "its DACL is not protected, so parent-folder ACL changes can widen it"
    if info.dacl is None:
        return "it has a NULL or absent DACL, which grants every principal full control"
    if not info.dacl:
        return "its DACL is empty, which denies even the owner access"
    for entry in info.dacl:
        if entry.ace_type != ACCESS_ALLOWED_ACE_TYPE:
            return f"it carries a non-allow ACE (type {entry.ace_type:#04x})"
        if entry.sid != owner_sid:
            return f"it grants access to another principal ({entry.sid or '<unknown>'})"
        if (entry.access_mask & _FILE_ALL_ACCESS) != _FILE_ALL_ACCESS:
            return "its owner ACE does not grant full control"
    raise AssertionError("unreachable: _dacl_is_owner_only rejected a DACL with no describable violation")


def verify_owner_only(path: Path, *, api: WindowsAclApi | None = None) -> None:
    """Fail closed unless *path* has an owner-only, non-inherited DACL.

    Raises :class:`WindowsAclError` when the file's owner is not the current
    user, when the DACL is inherited or NULL, or when any ACE grants access to
    a principal other than the owner.
    """
    acl = api if api is not None else default_api()
    owner_sid = acl.current_user_sid()
    info = acl.read_security(str(path))
    if info.owner_sid != owner_sid:
        raise WindowsAclError(f"the DACL owner of {path} is {info.owner_sid}, not the current user {owner_sid}")
    if not _dacl_is_owner_only(info, owner_sid):
        raise WindowsAclError(f"{path} does not have an owner-only DACL: {_describe_violation(info, owner_sid)}")


def harden_owner_only(path: Path, *, api: WindowsAclApi | None = None) -> None:
    """Apply an owner-only, non-inherited DACL to *path*, then verify it.

    Fails closed: if the applied DACL does not read back as owner-only, this
    raises so the caller can refuse to keep the credential file rather than
    leave it readable by another local principal.
    """
    acl = api if api is not None else default_api()
    owner_sid = acl.current_user_sid()
    acl.set_owner_only_dacl(str(path), owner_sid)
    verify_owner_only(path, api=acl)


# ---------------------------------------------------------------------------
# Production Win32 implementation (Windows only)
# ---------------------------------------------------------------------------


class _Win32AclApi:
    """ctypes binding over ``advapi32``/``kernel32`` for file DACLs.

    Importing this module never touches ctypes; the bindings are resolved in
    :meth:`__init__`, which runs only when the production seam is constructed
    (Windows), never on Linux.
    """

    def __init__(self) -> None:
        import ctypes

        if not hasattr(ctypes, "WinDLL"):
            raise WindowsAclError("Windows ACLs are only available on Windows")
        self._ctypes = ctypes
        self._advapi32: Any = ctypes.WinDLL("advapi32", use_last_error=True)
        self._kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        self._bind()

    def _bind(self) -> None:
        ct = self._ctypes
        a = self._advapi32
        a.GetNamedSecurityInfoW.restype = ct.c_uint32
        a.GetNamedSecurityInfoW.argtypes = [
            ct.c_wchar_p,
            ct.c_int,
            ct.c_uint32,
            ct.POINTER(ct.c_void_p),
            ct.c_void_p,
            ct.POINTER(ct.c_void_p),
            ct.c_void_p,
            ct.POINTER(ct.c_void_p),
        ]
        a.SetNamedSecurityInfoW.restype = ct.c_uint32
        a.SetNamedSecurityInfoW.argtypes = [ct.c_wchar_p, ct.c_int, ct.c_uint32, ct.c_void_p, ct.c_void_p, ct.c_void_p, ct.c_void_p]
        a.GetSecurityDescriptorControl.restype = ct.c_int
        a.GetSecurityDescriptorControl.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint16), ct.POINTER(ct.c_uint32)]
        a.GetAclInformation.restype = ct.c_int
        a.GetAclInformation.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint32, ct.c_int]
        a.GetAce.restype = ct.c_int
        a.GetAce.argtypes = [ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_void_p)]
        a.InitializeAcl.restype = ct.c_int
        a.InitializeAcl.argtypes = [ct.c_void_p, ct.c_uint32, ct.c_uint32]
        a.AddAccessAllowedAce.restype = ct.c_int
        a.AddAccessAllowedAce.argtypes = [ct.c_void_p, ct.c_uint32, ct.c_uint32, ct.c_void_p]
        a.GetLengthSid.restype = ct.c_uint32
        a.GetLengthSid.argtypes = [ct.c_void_p]
        a.ConvertSidToStringSidW.restype = ct.c_int
        a.ConvertSidToStringSidW.argtypes = [ct.c_void_p, ct.POINTER(ct.c_wchar_p)]
        a.ConvertStringSidToSidW.restype = ct.c_int
        a.ConvertStringSidToSidW.argtypes = [ct.c_wchar_p, ct.POINTER(ct.c_void_p)]
        a.OpenProcessToken.restype = ct.c_int
        a.OpenProcessToken.argtypes = [ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_void_p)]
        a.GetTokenInformation.restype = ct.c_int
        a.GetTokenInformation.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p, ct.c_uint32, ct.POINTER(ct.c_uint32)]
        self._kernel32.GetCurrentProcess.restype = ct.c_void_p
        self._kernel32.GetCurrentProcess.argtypes = []
        self._kernel32.LocalFree.restype = ct.c_void_p
        self._kernel32.LocalFree.argtypes = [ct.c_void_p]
        self._kernel32.CloseHandle.restype = ct.c_int
        self._kernel32.CloseHandle.argtypes = [ct.c_void_p]

    def _last_error(self) -> int:
        getter = getattr(self._ctypes, "get_last_error", None)
        return int(getter()) if getter is not None else 0

    def _sid_to_string(self, sid_pointer: int) -> str:
        ct = self._ctypes
        out = ct.c_wchar_p()
        if not self._advapi32.ConvertSidToStringSidW(ct.c_void_p(sid_pointer), ct.byref(out)):
            raise WindowsAclError(f"ConvertSidToStringSidW failed (winerror {self._last_error()})")
        try:
            return str(out.value)
        finally:
            self._kernel32.LocalFree(out)

    def _string_to_sid(self, sid_string: str) -> Any:
        ct = self._ctypes
        out = ct.c_void_p()
        if not self._advapi32.ConvertStringSidToSidW(sid_string, ct.byref(out)):
            raise WindowsAclError(f"ConvertStringSidToSidW({sid_string!r}) failed (winerror {self._last_error()})")
        return out

    def current_user_sid(self) -> str:
        ct = self._ctypes
        token = ct.c_void_p()
        if not self._advapi32.OpenProcessToken(self._kernel32.GetCurrentProcess(), _TOKEN_QUERY, ct.byref(token)):
            raise WindowsAclError(f"OpenProcessToken failed (winerror {self._last_error()})")
        try:
            size = ct.c_uint32(0)
            # First call sizes the buffer; ERROR_INSUFFICIENT_BUFFER (122) is expected.
            self._advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ct.byref(size))
            if not size.value:
                raise WindowsAclError("GetTokenInformation(TokenUser) returned no size")
            buffer = ct.create_string_buffer(size.value)
            if not self._advapi32.GetTokenInformation(token, _TOKEN_USER, buffer, size, ct.byref(size)):
                raise WindowsAclError(f"GetTokenInformation(TokenUser) failed (winerror {self._last_error()})")
            # TOKEN_USER begins with SID_AND_ATTRIBUTES, whose first member is PSID.
            sid_pointer = ct.cast(buffer, ct.POINTER(ct.c_void_p))[0]
            return self._sid_to_string(sid_pointer)
        finally:
            self._kernel32.CloseHandle(token)

    def read_security(self, path: str) -> SecurityInfo:
        ct = self._ctypes
        owner = ct.c_void_p()
        dacl = ct.c_void_p()
        sd = ct.c_void_p()
        rc = self._advapi32.GetNamedSecurityInfoW(
            path,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ct.byref(owner),
            None,
            ct.byref(dacl),
            None,
            ct.byref(sd),
        )
        if rc != 0:
            raise WindowsAclError(f"GetNamedSecurityInfoW({path!r}) failed (winerror {rc})")
        try:
            owner_sid = self._sid_to_string(owner.value)
            control = ct.c_uint16(0)
            revision = ct.c_uint32(0)
            if not self._advapi32.GetSecurityDescriptorControl(sd, ct.byref(control), ct.byref(revision)):
                raise WindowsAclError(f"GetSecurityDescriptorControl({path!r}) failed (winerror {self._last_error()})")
            protected = bool(control.value & _SE_DACL_PROTECTED)
            present = bool(control.value & _SE_DACL_PRESENT)
            entries = self._read_dacl(dacl.value) if (present and dacl.value) else None
            return SecurityInfo(owner_sid=owner_sid, dacl_protected=protected, dacl=entries)
        finally:
            self._kernel32.LocalFree(sd)

    def _read_dacl(self, dacl_pointer: int) -> tuple[DaclEntry, ...]:
        ct = self._ctypes
        info = _AclSizeInformation()
        if not self._advapi32.GetAclInformation(ct.c_void_p(dacl_pointer), ct.byref(info), ct.sizeof(info), _ACL_SIZE_INFORMATION_CLASS):
            raise WindowsAclError(f"GetAclInformation failed (winerror {self._last_error()})")
        entries: list[DaclEntry] = []
        for index in range(info.AceCount):
            ace = ct.c_void_p()
            if not self._advapi32.GetAce(ct.c_void_p(dacl_pointer), index, ct.byref(ace)):
                raise WindowsAclError(f"GetAce({index}) failed (winerror {self._last_error()})")
            header = ct.cast(ace, ct.POINTER(_AceHeader)).contents
            ace_address = int(ace.value)
            if header.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                mask = ct.cast(ace, ct.POINTER(_AccessAce)).contents.Mask
                sid = self._sid_to_string(ace_address + _AccessAce.SidStart.offset)
                entries.append(DaclEntry(sid=sid, access_mask=mask, ace_type=header.AceType))
            else:
                # An object/audit/compound ACE - not our owner-only shape.
                entries.append(DaclEntry(sid="", access_mask=0, ace_type=header.AceType))
        return tuple(entries)

    def _read_owner_sid(self, path: str) -> str:
        """Read just *path*'s owner SID (no DACL) so an owner change is only requested when needed."""
        ct = self._ctypes
        owner = ct.c_void_p()
        sd = ct.c_void_p()
        rc = self._advapi32.GetNamedSecurityInfoW(
            path,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION,
            ct.byref(owner),
            None,
            None,
            None,
            ct.byref(sd),
        )
        if rc != 0:
            raise WindowsAclError(f"GetNamedSecurityInfoW({path!r}) failed (winerror {rc})")
        try:
            return self._sid_to_string(owner.value)
        finally:
            self._kernel32.LocalFree(sd)

    def set_owner_only_dacl(self, path: str, owner_sid: str) -> None:
        ct = self._ctypes
        current_owner_sid = self._read_owner_sid(path)
        sid = self._string_to_sid(owner_sid)
        try:
            sid_length = int(self._advapi32.GetLengthSid(sid))
            # sizeof(ACL) + (sizeof(ACCESS_ALLOWED_ACE) - sizeof(DWORD)) + GetLengthSid.
            acl_size = _ACL_HEADER_BYTES + _ACCESS_ACE_BASE_BYTES + sid_length
            acl_buffer = ct.create_string_buffer(acl_size)
            acl = ct.cast(acl_buffer, ct.c_void_p)
            if not self._advapi32.InitializeAcl(acl, acl_size, _ACL_REVISION):
                raise WindowsAclError(f"InitializeAcl failed (winerror {self._last_error()})")
            if not self._advapi32.AddAccessAllowedAce(acl, _ACL_REVISION, _FILE_ALL_ACCESS, sid):
                raise WindowsAclError(f"AddAccessAllowedAce failed (winerror {self._last_error()})")
            # Setting the owner requires WRITE_OWNER (or SeTakeOwnershipPrivilege)
            # even when the file is already owned by the target user, so only ask
            # for an owner change when the current owner actually differs.
            security_info = _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION
            owner_argument: Any = None
            if current_owner_sid != owner_sid:
                security_info |= _OWNER_SECURITY_INFORMATION
                owner_argument = sid
            rc = self._advapi32.SetNamedSecurityInfoW(
                path,
                _SE_FILE_OBJECT,
                security_info,
                owner_argument,
                None,
                acl,
                None,
            )
            if rc != 0:
                raise WindowsAclError(f"SetNamedSecurityInfoW({path!r}) failed (winerror {rc})")
        finally:
            self._kernel32.LocalFree(sid)


class _AceHeader(_ctypes.Structure):
    _fields_ = [("AceType", _ctypes.c_ubyte), ("AceFlags", _ctypes.c_ubyte), ("AceSize", _ctypes.c_ushort)]


class _AccessAce(_ctypes.Structure):
    # ACE_HEADER Header; ACCESS_MASK Mask; DWORD SidStart (the SID bytes follow).
    _fields_ = [("Header", _AceHeader), ("Mask", _ctypes.c_uint32), ("SidStart", _ctypes.c_uint32)]


class _AclSizeInformation(_ctypes.Structure):
    _fields_ = [("AceCount", _ctypes.c_uint32), ("AclBytesInUse", _ctypes.c_uint32), ("AclBytesFree", _ctypes.c_uint32)]
