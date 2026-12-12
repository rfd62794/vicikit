"""write_private: owner-only on every platform, never overwrites, fails closed."""
from __future__ import annotations

import os
import subprocess

import pytest

from owner_only import assert_owner_only, system32
from vicikit import private_file
from vicikit.errors import PrivateFileError


def _share_with_everyone(d):
    """Make ``d`` as permissive as it can be for the files created in it."""
    if os.name == "nt":
        subprocess.run([system32("icacls.exe"), str(d), "/grant", "*S-1-1-0:(OI)(CI)R"],
                       capture_output=True, check=True)
    else:
        os.chmod(d, 0o755)


def test_private_even_in_a_shared_folder(tmp_path):
    _share_with_everyone(tmp_path)
    p = tmp_path / "secret.txt"
    private_file.write_private(p, "u1\tpw-é\n")
    assert_owner_only(p)
    assert p.read_text(encoding="utf-8") == "u1\tpw-é\n"


def test_never_overwrites(tmp_path):
    p = tmp_path / "secret.txt"
    p.write_text("keep")
    with pytest.raises(FileExistsError):
        private_file.write_private(p, "new")
    assert p.read_text() == "keep"


@pytest.mark.skipif(os.name != "nt", reason="Windows-only: the ACL read-back check")
def test_fails_closed_when_the_acl_does_not_stick(tmp_path, monkeypatch):
    monkeypatch.setattr(private_file, "_dacl_of", lambda handle: "D:NO_ACCESS_CONTROL")   # e.g. FAT/exFAT
    p = tmp_path / "secret.txt"
    with pytest.raises(PrivateFileError, match="private"):
        private_file.write_private(p, "secret")
    assert not p.exists()
