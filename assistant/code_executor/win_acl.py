"""win_acl.py — Giving a sandbox capability access to a file or folder.

A capability is a name Windows turns into a security identifier. A folder grants
that identifier once; a sandboxed run can use it only if it carries the
capability.
"""

import ctypes
import ctypes.wintypes as wintypes
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

CAP_RUNTIME = "tenka.script.runtime"
CAP_FILES = "tenka.script.files"

Access = Literal["read", "modify"]
Inherit = Literal["all", "folders", "none"]

_MASKS = {"read": 0x1200A9, "modify": 0x1301BF}
# all = files and folders below; folders = folders below only.
_INHERIT_FLAGS = {"all": 0x3, "folders": 0x2, "none": 0x0}

_SE_FILE_OBJECT = 1
_DACL = 0x4
_GRANT_ACCESS = 1
_REVOKE_ACCESS = 4
_ALLOW_ACE = 0
_INHERIT_ONLY_ACE = 0x8


class _TRUSTEE(ctypes.Structure):
    _fields_ = [("pMultipleTrustee", ctypes.c_void_p),
                ("MultipleTrusteeOperation", ctypes.c_int),
                ("TrusteeForm", ctypes.c_int),
                ("TrusteeType", ctypes.c_int),
                ("ptstrName", ctypes.c_void_p)]


class _EXPLICIT_ACCESS(ctypes.Structure):
    _fields_ = [("grfAccessPermissions", wintypes.DWORD),
                ("grfAccessMode", ctypes.c_int),
                ("grfInheritance", wintypes.DWORD),
                ("Trustee", _TRUSTEE)]


_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernelbase = ctypes.WinDLL("kernelbase", use_last_error=True)

_advapi32.GetNamedSecurityInfoW.argtypes = [
    wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_advapi32.SetNamedSecurityInfoW.argtypes = [
    wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_void_p, ctypes.c_void_p]
_advapi32.SetEntriesInAclW.argtypes = [
    wintypes.ULONG, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
_advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
_advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]
_kernelbase.DeriveCapabilitySidsFromName.argtypes = [
    wintypes.LPCWSTR,
    ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)), ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)), ctypes.POINTER(wintypes.DWORD)]


def capability_sid(name: str) -> str:
    """The security identifier Windows derives from a capability name."""
    groups = ctypes.POINTER(ctypes.c_void_p)()
    sids = ctypes.POINTER(ctypes.c_void_p)()
    group_count, sid_count = wintypes.DWORD(), wintypes.DWORD()
    if not _kernelbase.DeriveCapabilitySidsFromName(
            name, ctypes.byref(groups), ctypes.byref(group_count),
            ctypes.byref(sids), ctypes.byref(sid_count)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        text = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sids[0], ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        value = text.value
        _kernel32.LocalFree(text)
        return value
    finally:
        for array, count in ((groups, group_count.value), (sids, sid_count.value)):
            for index in range(count):
                _kernel32.LocalFree(array[index])
            _kernel32.LocalFree(array)


@contextmanager
def _binary_sid(sid: str):
    pointer = ctypes.c_void_p()
    if not _advapi32.ConvertStringSidToSidW(sid, ctypes.byref(pointer)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield pointer
    finally:
        _kernel32.LocalFree(pointer)


@contextmanager
def _dacl_of(path: Path):
    dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    error = _advapi32.GetNamedSecurityInfoW(
        str(path), _SE_FILE_OBJECT, _DACL, None, None,
        ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        yield dacl
    finally:
        _kernel32.LocalFree(descriptor)


def _has_ace(dacl, sid_pointer, mask: int, inherit_flags: int) -> bool:
    if not dacl:
        return False
    count = ctypes.cast(dacl, ctypes.POINTER(ctypes.c_ushort))[2]
    for index in range(count):
        ace = ctypes.c_void_p()
        if not _advapi32.GetAce(dacl, index, ctypes.byref(ace)):
            continue
        header = ctypes.cast(ace, ctypes.POINTER(ctypes.c_ubyte))
        kind, flags = header[0], header[1]
        if kind != _ALLOW_ACE or flags & _INHERIT_ONLY_ACE:
            continue
        granted = ctypes.cast(ace.value + 4, ctypes.POINTER(wintypes.DWORD))[0]
        if (granted & mask == mask and flags & inherit_flags == inherit_flags
                and _advapi32.EqualSid(ace.value + 8, sid_pointer)):
            return True
    return False


def has_access(path: Path, sid: str, access: Access) -> bool:
    """True if `sid` is allowed `access` on `path` itself."""
    with _binary_sid(sid) as pointer, _dacl_of(path) as dacl:
        return _has_ace(dacl, pointer, _MASKS[access], 0)


def _apply(path: Path, dacl, sid_pointer, mask: int, mode: int, inherit_flags: int) -> None:
    entry = _EXPLICIT_ACCESS(mask, mode, inherit_flags,
                             _TRUSTEE(None, 0, 0, 0, sid_pointer.value))
    merged = ctypes.c_void_p()
    error = _advapi32.SetEntriesInAclW(1, ctypes.byref(entry), dacl, ctypes.byref(merged))
    if error:
        raise ctypes.WinError(error)
    try:
        error = _advapi32.SetNamedSecurityInfoW(
            str(path), _SE_FILE_OBJECT, _DACL, None, None, merged, None)
        if error:
            raise ctypes.WinError(error)
    finally:
        _kernel32.LocalFree(merged)


def grant(path: Path, sid: str, access: Access, inherit: Inherit) -> None:
    """Allow `sid` to `access` `path`. Does nothing if it already can."""
    # Only a folder can pass a permission down.
    flags = _INHERIT_FLAGS[inherit] if Path(path).is_dir() else 0
    with _binary_sid(sid) as pointer, _dacl_of(path) as dacl:
        if not _has_ace(dacl, pointer, _MASKS[access], flags):
            _apply(path, dacl, pointer, _MASKS[access], _GRANT_ACCESS, flags)


def revoke(path: Path, sid: str) -> None:
    """Remove every permission `sid` was given on `path` itself."""
    with _binary_sid(sid) as pointer, _dacl_of(path) as dacl:
        _apply(path, dacl, pointer, 0, _REVOKE_ACCESS, 0)
