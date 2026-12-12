"""Assert a file is readable by its owner only, as the OS itself reports it (independent of vicikit's code)."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from pathlib import Path


def system32(exe: str) -> str:
    return os.path.join(os.environ["SystemRoot"], "System32", exe)


def _current_sid() -> str:
    out = subprocess.run([system32("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                         capture_output=True, text=True, check=True).stdout
    return out.strip().rsplit(",", 1)[1].strip('"')


def _windows_sddl(path) -> str:
    with tempfile.TemporaryDirectory() as d:
        saved = Path(d) / "acl.txt"
        subprocess.run([system32("icacls.exe"), str(path), "/save", str(saved)], capture_output=True, check=True)
        return saved.read_text(encoding="utf-16-le").splitlines()[1]


def assert_owner_only(path) -> None:
    if os.name == "nt":
        # protected DACL (nothing inherited) holding one ACE: full control for the current user
        ace = f"(A;;FA;;;{_current_sid()})"
        assert _windows_sddl(path) in (f"D:P{ace}", f"D:PAI{ace}")
    else:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
