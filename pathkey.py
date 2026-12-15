"""One spelling for a filesystem path, whatever OS wrote it.

Locks compare paths from two places that disagree about what a path looks like: hooks on the host (macOS today,
Windows possibly), and the server inside a Linux container whose os.path only understands "/". A lock written
as C:\\Users\\a\\repo must still contain c:/users/a/repo/src/x.ts, and on macOS /c/foo is just a folder.

    canon(p)  display form: forward slashes, "." and ".." resolved, drive letter upper-case
    key(p)    comparison form: canon, and case-folded for Windows paths (NTFS is case-insensitive)
    contains(parent, child) / overlaps(a, b) / is_abs(p) / join(base, p)

Git Bash spells C:\\x as /c/x. That is only rewritten when the caller says the host is Windows: the same string
is an ordinary folder on macOS or Linux.
"""
from __future__ import annotations

import os
import posixpath
import re

DRIVE = re.compile(r"^([A-Za-z]):(?:[\\/]|$)")
GITBASH = re.compile(r"^/([A-Za-z])(?=/|$)")
HOST_IS_WINDOWS = os.name == "nt"


def is_windows_path(p: str) -> bool:
    return bool(DRIVE.match(p or "")) or (p or "").startswith(("\\\\", "//"))


def is_abs(p: str) -> bool:
    return bool(p) and (p.startswith(("/", "\\\\")) or bool(DRIVE.match(p)))


def canon(p: str, host_windows: bool | None = None) -> str:
    if not p:
        return ""
    host_windows = HOST_IS_WINDOWS if host_windows is None else host_windows
    s = p.strip().strip("'\"").replace("\\", "/")
    if host_windows and not DRIVE.match(s):
        m = GITBASH.match(s)
        if m:                                   # Git Bash /c/Users/a -> C:/Users/a
            s = f"{m.group(1).upper()}:" + (s[m.end():] or "/")
    unc = s.startswith("//")
    m = DRIVE.match(s)
    if m:
        root, rest = f"{m.group(1).upper()}:/", s[2:]
    elif unc:
        parts = s[2:].split("/")
        root, rest = "//" + "/".join(parts[:2]) + "/", "/".join(parts[2:])
    else:
        root, rest = "/", s
    rest = posixpath.normpath("/" + rest.lstrip("/"))   # resolves . and .. without escaping the root
    out = root.rstrip("/") + rest if rest != "/" else root
    return out if out != "" else "/"


def key(p: str, host_windows: bool | None = None) -> str:
    c = canon(p, host_windows)
    return c.casefold() if is_windows_path(c) else c


def contains(parent: str, child: str) -> bool:
    a, b = key(parent), key(child)
    return b == a or b.startswith(a.rstrip("/") + "/")


def overlaps(a: str, b: str) -> bool:
    return contains(a, b) or contains(b, a)


def join(base: str, p: str, host_windows: bool | None = None) -> str:
    """Resolve p against base the way the shell would, for either flavour."""
    p = os.path.expandvars(os.path.expanduser((p or "").strip("'\"")))
    if is_abs(p) or (HOST_IS_WINDOWS if host_windows is None else host_windows) and GITBASH.match(p):
        return canon(p, host_windows)
    return canon((base or "").rstrip("/\\") + "/" + p, host_windows)


def basename(p: str) -> str:
    return canon(p).rstrip("/").rsplit("/", 1)[-1] or canon(p)
