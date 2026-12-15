"""Which Claude account this session runs under, and what MCP servers that account has here.

A user can run two accounts side by side: the desktop app and a plain `claude` use the default config
(~/.claude.json, personal), and a shell alias starts the CLI with CLAUDE_CONFIG_DIR set to a second config dir
(e.g. ~/.claude-<account>, work). MCP servers are defined per config file, so a tool present in one session can be missing in another.
On 2026-09-08 a work session could not find an MCP server, decided "this CLI build does not read
~/.claude.json", and recorded that as a finding: the entry had simply stayed in the personal config when the
work CLI moved to its own directory. Knowing the account up front turns that into a one-line answer.

Only names are read from the config files, never values: server entries can carry tokens.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import glob
import json
import os
import subprocess

HOME = os.path.expanduser("~")
CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "account-cache.json")


def _config_file(config_dir: str | None) -> str:
    # the default account keeps its global config beside the directory, not inside it
    return os.path.join(config_dir, ".claude.json") if config_dir else os.path.join(HOME, ".claude.json")


def _short(p: str) -> str:
    return "~" + p[len(HOME):] if p.startswith(HOME) else p


def _git_root(cwd: str) -> str | None:
    """Cached per folder in state/account-cache.json: git costs ~45ms, and a folder's repo root does not move."""
    cache = _load(CACHE)
    if cwd in cache:
        return cache[cwd] or None
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=1)
        root = r.stdout.strip()
    except Exception:  # noqa: BLE001
        return None                                   # not cached: a timeout says nothing about the folder
    try:
        cache[cwd] = root
        cache = dict(list(cache.items())[-200:])
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        tmp = CACHE + f".{os.getpid()}"
        with open(tmp, "w") as fh:
            json.dump(cache, fh)
        os.replace(tmp, CACHE)
    except Exception:  # noqa: BLE001
        pass
    return root or None


def _servers(cfg: dict, cwd: str | None, root: str | None) -> list[str]:
    names = set((cfg.get("mcpServers") or {}).keys())
    projects = cfg.get("projects") or {}
    for key in {k for k in (cwd, root) if k}:
        names |= set(((projects.get(key) or {}).get("mcpServers") or {}).keys())
    return sorted(names)


def _load(path: str) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def detect(cwd: str | None = None) -> dict:
    """{"email", "config_dir", "servers", "repo_servers", "others": [{"email", "config_dir", "only_there"}]}
    The config files are read fresh every time (about 2ms for both), so a server added a minute ago shows up."""
    return _detect(cwd)


def whoami(cwd: str | None = None) -> str | None:
    """Just the account label, for hooks that run on every tool call."""
    try:
        return label(detect(cwd))
    except Exception:  # noqa: BLE001
        return None


def _detect(cwd: str | None) -> dict:
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR") or None
    mine_file = _config_file(env_dir)
    cfg = _load(mine_file)
    root = _git_root(cwd) if cwd else None
    servers = _servers(cfg, cwd, root)
    mcp_json = _load(os.path.join(root, ".mcp.json")) if root else {}
    out = {"email": ((cfg.get("oauthAccount") or {}).get("emailAddress") or None),
           "config_dir": _short(env_dir or os.path.join(HOME, ".claude")),
           "servers": servers, "repo_servers": sorted((mcp_json.get("mcpServers") or {}).keys()), "others": []}
    # every other account on this machine, and what it has here that this one does not
    for f in sorted({os.path.join(HOME, ".claude.json"), *glob.glob(os.path.join(HOME, ".claude*", ".claude.json"))}):
        if os.path.realpath(f) == os.path.realpath(mine_file):
            continue
        other = _load(f)
        email = (other.get("oauthAccount") or {}).get("emailAddress")
        if not email:
            continue
        cdir = os.path.dirname(f) if os.path.basename(os.path.dirname(f)).startswith(".claude") else os.path.join(HOME, ".claude")
        out["others"].append({"email": email, "config_dir": _short(cdir),
                              "only_there": [s for s in _servers(other, cwd, root) if s not in servers]})
    return out


def label(a: dict) -> str:
    """Short form for logs and the session board."""
    return a.get("email") or a.get("config_dir") or "unknown"


def render(a: dict) -> str:
    lines = [f"**Account:** {a.get('email') or 'unknown'} (config {a['config_dir']}). "
             f"MCP servers configured for this account in this folder: {', '.join(a['servers']) or 'none'}"
             + (f"; the repo's .mcp.json adds {', '.join(a['repo_servers'])} if approved" if a["repo_servers"] else "")
             + ". claude.ai connectors, plugins and app built-ins are not in that list."]
    for o in a["others"]:
        if o["only_there"]:
            lines.append(f"Only in the other account ({o['email']}, config {o['config_dir']}) for this folder: "
                         f"{', '.join(o['only_there'])}.")
    lines.append("If a tool you expect is missing, check this list before diagnosing: a server configured for one "
                 "account is absent in the other. Say which account has it instead of guessing a cause.")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    print(render(detect(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())))
