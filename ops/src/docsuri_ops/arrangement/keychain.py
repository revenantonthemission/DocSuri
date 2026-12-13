"""The arrangement's secrets (U8 plan Step 37; D5, D8, security-design § 5.4, § 6.1).

Every production password and secret is generated at installation by root from 32
random bytes (`generate`, hexadecimal) and written straight into its holder: a file of the
holder's account at 0600 (`write_secret_file`). The operator tool's three logins are
root's own files in `control/` (`store_login`, 0600, read only by root's credential
release); the backup volume's passphrase is a generic-password item in the System
keychain, which the boot-time unlock reads. Nothing here returns a secret to a caller
that would log it, and the installation log records only that a step ran.

The logins were System keychain items until v2.0.4. An item `security` added without an
access list trusts `/usr/bin/security`, so any account could read it with that tool,
your login included (the Mac mini's installation verification of 2026-12-13,
`login-cannot-read-operator-login`); a root-only file has no such way around it.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from . import safe_fs

# The operator tool's logins, released in person (`docsuri-credential-release`, D5): each
# a root-owned 0600 file of this name in `control/`, and, before v2.0.4, the name of its
# System keychain item (`legacy_items`, removed once the file holds a new password).
LOGIN_ITEMS = {"operator": "docsuri-v2-operator", "restore": "docsuri-v2-restore",
               "platform": "docsuri-v2-platform"}
MAX_LOGIN = 257
VOLUME_ITEM = "DocSuri_Backup"
KEYCHAIN_ACCOUNT = "root"
SECRET_BYTES = 32


def generate() -> bytes:
    """A fresh secret: 32 random bytes, hexadecimal (no quoting, no shell meaning)."""
    return secrets.token_bytes(SECRET_BYTES).hex().encode()


def login_path(paths, login: str) -> Path:
    """Where one of the operator tool's logins is kept: `control/<item>`, root's."""
    return paths.control / LOGIN_ITEMS[login]


def store_login(paths, login: str, secret: bytes, *, root_uid: int, tools=None) -> str:
    """One of the operator tool's logins, into a new root-owned 0600 file in `control/`;
    returns its name, which is all the installation log records. An existing file is
    never replaced here (`docsuri-installer change-password` rewrites it)."""
    write_secret_bytes(login_path(paths, login), secret, uid=root_uid, gid=0,
                       base=paths.prefix, tools=tools)
    return LOGIN_ITEMS[login]


def read_login(paths, login: str, *, owner_uid: int) -> bytearray:
    """One login read back as root: the file reached by the no-link walk from the prefix,
    a regular file with one name, owned by `owner_uid` (root) and readable by its owner
    only, at most `MAX_LOGIN` bytes, without a final newline, as a buffer the caller
    clears. Anything else raises `OSError` (`FileNotFoundError` when it is absent)."""
    import stat

    with safe_fs.folder_at(paths.prefix, paths.control) as folder:
        descriptor = safe_fs.open_existing(folder, LOGIN_ITEMS[login], owners=(owner_uid,))
        try:
            if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
                raise safe_fs.PathRefused(safe_fs.NOT_ITS_OWN_FILE)
            value = bytearray(safe_fs.read_all(descriptor, MAX_LOGIN + 1))
        finally:
            os.close(descriptor)
    if value.endswith(b"\n"):
        del value[-1]
    if not value or len(value) > MAX_LOGIN - 1:
        value[:] = b"\0" * len(value)
        raise safe_fs.PathRefused(safe_fs.NOT_ITS_OWN_FILE)
    return value


def legacy(tools, login: str) -> bool:
    """Whether one login is still a System keychain item (an install before v2.0.4)."""
    return bool(tools.keychain_has(LOGIN_ITEMS[login]))


def legacy_items(tools) -> list[str]:
    """The logins' System keychain items an install before v2.0.4 left behind."""
    return [item for item in LOGIN_ITEMS.values() if tools.keychain_has(item)]


def store_volume_passphrase(tools, secret: bytes) -> str:
    tools.keychain_add(VOLUME_ITEM, KEYCHAIN_ACCOUNT, secret)
    return VOLUME_ITEM


def present(paths, login: str) -> bool:
    path = login_path(paths, login)
    return path.exists() or path.is_symlink()


def write_secret_file(path: Path, value: dict, *, uid: int, gid: int, base: Path,
                      tools=None) -> None:
    """A holder's secret file: created new at 0600 (never through a link), then given to
    its account. An existing file is never replaced here; a changed password goes through
    the in-person `docsuri-installer change-password`, which rewrites it together with the
    role's new verifier (`password_change.py`; § 6.1)."""
    write_secret_bytes(path, json.dumps(value, sort_keys=True).encode(), uid=uid, gid=gid,
                       base=base, tools=tools)


def write_secret_bytes(path: Path, data: bytes, *, uid: int, gid: int, base: Path,
                       tools=None) -> None:
    """A holder's secret file of raw bytes. Its folder (the holder's own, which the holder
    could change) is reached only through folder descriptors from `base`, the root-owned
    prefix, with no default so no caller can lose the walk (your answer of 2026-11-10,
    "Fix both and sweep the rest"); the file is created relative to that folder's
    descriptor with `O_EXCL | O_NOFOLLOW` at 0600 and given to its account through its
    own descriptor before it is closed: `os.fchown` as root, the tools' `fchown`
    otherwise (the tests' recorded owner)."""

    def give(descriptor: int) -> None:
        if os.geteuid() == 0:
            os.fchown(descriptor, uid, gid)
        elif tools is not None:
            tools.fchown(descriptor, uid, gid)

    safe_fs.create_new(base, path, data, mode=0o600, give=give)
