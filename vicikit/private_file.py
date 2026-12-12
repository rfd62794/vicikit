"""Create a file that only the current OS user can read.

POSIX: mode 0600. Windows ignores that mode, so there the file is *created* with a protected DACL (nothing
inherited from the folder) holding one entry, full control for the current user; there is no moment when anyone
else can open it. The DACL is then read back, because filesystems without ACLs (FAT, exFAT) drop it silently.
If the file cannot be made private, ``PrivateFileError`` is raised and no file is left behind.
"""
from __future__ import annotations

import os

from .errors import PrivateFileError


def write_private(path, text: str) -> None:
    """Write ``text`` to a new owner-only file at ``path``; never overwrites (``FileExistsError``)."""
    fd = _create(os.fspath(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


if os.name != "nt":
    def _create(path: str) -> int:
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

else:
    import ctypes
    import msvcrt
    from ctypes import wintypes as w

    _TOKEN_QUERY, _TOKEN_USER, _SDDL_REVISION_1, _SE_FILE_OBJECT, _DACL_INFO = 0x8, 1, 1, 1, 0x4
    _GENERIC_WRITE, _CREATE_NEW, _ATTRIBUTE_NORMAL = 0x40000000, 1, 0x80
    _INVALID_HANDLE = w.HANDLE(-1).value

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", w.LPVOID), ("bInheritHandle", w.BOOL)]

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _out = ctypes.POINTER(ctypes.c_void_p)

    def _bind(dll, name, restype, *argtypes):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = restype, argtypes
        return fn

    _GetCurrentProcess = _bind(_kernel32, "GetCurrentProcess", w.HANDLE)
    _CloseHandle = _bind(_kernel32, "CloseHandle", w.BOOL, w.HANDLE)
    _LocalFree = _bind(_kernel32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
    _CreateFile = _bind(_kernel32, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                        ctypes.POINTER(_SecurityAttributes), w.DWORD, w.DWORD, w.HANDLE)
    _OpenProcessToken = _bind(_advapi32, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE))
    _GetTokenInformation = _bind(_advapi32, "GetTokenInformation", w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID,
                                 w.DWORD, ctypes.POINTER(w.DWORD))
    _SidToString = _bind(_advapi32, "ConvertSidToStringSidW", w.BOOL, ctypes.c_void_p, _out)
    _StringToSd = _bind(_advapi32, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL, w.LPCWSTR,
                        w.DWORD, _out, ctypes.c_void_p)
    _SdToString = _bind(_advapi32, "ConvertSecurityDescriptorToStringSecurityDescriptorW", w.BOOL, ctypes.c_void_p,
                        w.DWORD, w.DWORD, _out, ctypes.c_void_p)
    _GetSecurityInfo = _bind(_advapi32, "GetSecurityInfo", w.DWORD, w.HANDLE, ctypes.c_int, w.DWORD,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, _out)

    def _check(ok) -> None:
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def _take_string(ptr) -> str:
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _LocalFree(ptr)

    def _current_sid() -> str:
        token = w.HANDLE()
        _check(_OpenProcessToken(_GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)))
        try:
            size = w.DWORD()
            _GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))      # asks for the size
            buf = ctypes.create_string_buffer(size.value)
            _check(_GetTokenInformation(token, _TOKEN_USER, buf, size, ctypes.byref(size)))
            sid = ctypes.c_void_p.from_buffer(buf)                                     # TOKEN_USER.User.Sid
            text = ctypes.c_void_p()
            _check(_SidToString(sid, ctypes.byref(text)))
            return _take_string(text)
        finally:
            _CloseHandle(token)

    def _sddl(sd) -> str:
        text = ctypes.c_void_p()
        _check(_SdToString(sd, _SDDL_REVISION_1, _DACL_INFO, ctypes.byref(text), None))
        return _take_string(text)

    def _dacl_of(handle) -> str:
        """The open file's DACL as SDDL, as the filesystem actually stored it."""
        sd = ctypes.c_void_p()
        err = _GetSecurityInfo(handle, _SE_FILE_OBJECT, _DACL_INFO, None, None, None, None, ctypes.byref(sd))
        if err:
            raise ctypes.WinError(err)
        try:
            return _sddl(sd)
        finally:
            _LocalFree(sd)

    def _create(path: str) -> int:
        sd = ctypes.c_void_p()
        try:
            _check(_StringToSd(f"D:P(A;;FA;;;{_current_sid()})", _SDDL_REVISION_1, ctypes.byref(sd), None))
            wanted = _sddl(sd)
        except OSError as e:
            _LocalFree(sd)
            raise PrivateFileError(f"cannot make {path} private: {e}") from e
        try:
            sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd, False)
            handle = _CreateFile(path, _GENERIC_WRITE, 0, ctypes.byref(sa), _CREATE_NEW, _ATTRIBUTE_NORMAL, None)
            _check(handle != _INVALID_HANDLE)          # ERROR_FILE_EXISTS surfaces as FileExistsError
        finally:
            _LocalFree(sd)
        try:
            got = _dacl_of(handle)
            if got.replace("D:PAI", "D:P") != wanted:
                raise PrivateFileError(f"cannot make {path} private: the filesystem did not keep the "
                                       f"owner-only ACL (got {got}); use an NTFS state directory")
            return msvcrt.open_osfhandle(handle, os.O_WRONLY)
        except BaseException:
            _CloseHandle(handle)
            os.unlink(path)
            raise
