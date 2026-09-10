"""Path -> memory scopes. Shared by every hook so the mapping lives in one place."""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import os
import re
import subprocess

ORGS = [
    (re.compile(r"/Projects/speechify(/|$)"), "org:speechify"),
    (re.compile(r"/Projects/wywallet-full(/|$)"), "org:wywallet"),
]


HOME = os.path.expanduser("~")
# Encoded project-dir prefixes (~/.claude/projects/<path with / replaced by ->) per org.
ORG_ROOTS = {
    "org:speechify": os.path.join(HOME, "Projects", "speechify"),
    "org:wywallet": os.path.join(HOME, "Projects", "wywallet-full"),
}


def encoded_prefix(org: str) -> str | None:
    root = ORG_ROOTS.get(org)
    return root.replace("/", "-") if root else None


def org_for(path: str) -> str:
    for rx, org in ORGS:
        if rx.search(path or ""):
            return org
    return "org:personal"


def repo_for(path: str) -> str:
    path = os.path.abspath(path or os.getcwd())
    try:
        top = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=3)
        if top.returncode == 0 and top.stdout.strip():
            return "repo:" + os.path.basename(top.stdout.strip())
    except Exception:
        pass
    d = path
    while d != "/":
        if os.path.isdir(os.path.join(d, ".git")):
            return "repo:" + os.path.basename(d)
        d = os.path.dirname(d)
    return "dir:" + os.path.basename(path)


def scopes_for(path: str) -> str:
    return f"{repo_for(path)},{org_for(path)}"


# Paths and repo names a prompt can mention, mapping to a scope the session may not be in.
MENTIONS = [
    (re.compile(r"/Projects/speechify(?:/agents/platform/\d)?/platform\b|SpeechifyInc/platform|\bplatform repo\b"),
     "repo:platform,org:speechify"),
    (re.compile(r"/Projects/wywallet-full/backend\b"), "repo:backend,org:wywallet"),
    (re.compile(r"/Projects/wywallet-full/mobile-app\b"), "repo:mobile-app,org:wywallet"),
    (re.compile(r"/Projects/wywallet-full/wynwallet-landing\b"), "repo:wynwallet-landing,org:wywallet"),
    (re.compile(r"lastmile-macd|arshtepe/persona\b"), "repo:persona,org:personal"),
    (re.compile(r"mutuals\.life"), "org:personal"),
]


def mentioned_scopes(text: str) -> list[str]:
    found = []
    for rx, scope in MENTIONS:
        if rx.search(text or ""):
            for s in scope.split(","):
                if s not in found:
                    found.append(s)
    return found
