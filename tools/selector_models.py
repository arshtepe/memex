#!/usr/bin/env python3
"""Configure the models that pick memories (config/selector/models.json), the domains (scopes.json "domains") and
the API keys they use (secrets/<key_file>), without editing JSON by hand.

A domain is a set of sessions that see only their own memories plus global ones: sessions signed in with an account
whose email ends in one of `accounts`, or working in a project of one of `orgs`. A model given `--domain` serves only
that domain's sessions, only when the shared models cannot answer, and from that domain's memories only: e.g. a key
billed to a company account that should pay for its own sessions and nothing else.

Keys stay on this device: secrets/ and models.json are git-ignored, sync carries memories and never files, and a
selection a paired server asks for never uses a domain model. The key is read without echo and never printed.

  selector_models.py list
  selector_models.py domain NAME [--org org:x]... [--account @example.com]...
  selector_models.py add NAME --provider anthropic|openai --model ID [--url URL] [--domain NAME]... [--key-file F]
                         [--effort low|medium|high]       # anthropic: brief thinking, recommended (low)
  selector_models.py key NAME                  # prompts for the key of model NAME (or pipe it on stdin)
  selector_models.py remove NAME

After a change: models.json is read when the server starts (docker compose restart lessons); config/scopes.json is mounted (tools/deploy.sh). A key file is read on every call, so a new key needs neither.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODELS = os.path.join(ROOT, "config", "selector", "models.json")
SCOPES = os.path.join(ROOT, "config", "scopes.json")      # this machine's own; started from scopes.example.json
SCOPES_EXAMPLE = os.path.join(ROOT, "config", "scopes.example.json")
SECRETS = os.path.join(ROOT, "secrets")
PROVIDERS = ("openai", "anthropic")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _load(path: str, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def _save(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _compose_model() -> str:
    """The single model docker-compose.yml names today, so a first models.json keeps serving it."""
    try:
        for line in open(os.path.join(ROOT, "docker-compose.yml")):
            m = re.match(r"\s*-\s*LESSONS_SELECTOR_MODEL=(\S+)", line)
            if m:
                return m.group(1)
    except OSError:
        pass
    return "swift-qwen3.8-27b"


def models_doc() -> dict:
    doc = _load(MODELS, None)
    if doc is None:     # start from what the server uses without a list: the local model at LESSONS_SELECTOR_URL
        doc = {"models": [{"name": "local", "provider": "openai", "url": "${LESSONS_SELECTOR_URL}",
                           "model": _compose_model()}]}
    if isinstance(doc, list):
        doc = {"models": doc}
    return doc


def key_path(entry: dict) -> str:
    f = entry.get("key_file") or ""
    if not f:
        return os.path.join(ROOT, ".llm_key")
    return f if os.path.isabs(f) else os.path.join(SECRETS, f)


def domains() -> dict:
    return (_load(SCOPES, None) or _load(SCOPES_EXAMPLE, {}) or {}).get("domains") or {}


def cmd_list(_a) -> int:
    doms = domains()
    print("domains (scopes.json):" if doms else "domains: none (every session sees every memory)")
    for name, d in doms.items():
        print(f"  {name}: orgs {', '.join(d.get('orgs', [])) or '-'}; accounts {', '.join(d.get('accounts', [])) or '-'}")
    doc = _load(MODELS, None)
    print("models (config/selector/models.json):" if doc else
          "models: no models.json, the server uses the single model in docker-compose.yml / .env")
    for m in (doc or {}).get("models", []) if isinstance(doc, dict) else doc or []:
        kp = key_path(m)
        has = os.path.isfile(kp) and os.path.getsize(kp) > 0
        where = f"only for {', '.join(m['domains'])}" if m.get("domains") else "shared"
        print(f"  {m.get('name')}: {m.get('provider', 'openai')} {m.get('model')} {m.get('url') or ''} [{where}] "
              f"key {'present' if has else 'missing'} ({os.path.relpath(kp, ROOT)})")
    return 0


def cmd_domain(a) -> int:
    if not NAME.match(a.name):
        print("domain name: letters, digits, - _ . only", file=sys.stderr)
        return 2
    bad = [o for o in a.org if not o.startswith("org:")]
    if bad:
        print(f"orgs are scopes like org:acme, not {bad}", file=sys.stderr)
        return 2
    if not (a.org or a.account):
        print("give at least one --org or --account", file=sys.stderr)
        return 2
    cfg = _load(SCOPES, None) or _load(SCOPES_EXAMPLE, {})
    d = cfg.setdefault("domains", {}).setdefault(a.name, {})
    if a.org:
        d["orgs"] = sorted(set(d.get("orgs", [])) | set(a.org))
    if a.account:
        d["accounts"] = sorted(set(d.get("accounts", [])) | {x.lower() for x in a.account})
    _save(SCOPES, cfg)
    print(f"domain {a.name}: {d}. Takes effect after a server restart (docker compose restart lessons).")
    return 0


def cmd_add(a) -> int:
    if not NAME.match(a.name):
        print("model name: letters, digits, - _ . only", file=sys.stderr)
        return 2
    entry = {"name": a.name, "provider": a.provider, "model": a.model}
    if a.url:
        entry["url"] = a.url
    elif a.provider == "openai":
        print("an openai-compatible model needs --url (its base URL, e.g. https://openrouter.ai/api/v1)", file=sys.stderr)
        return 2
    if a.provider == "openai" and a.url and a.url.startswith("https://"):
        entry["extra_body"] = {}            # hosted APIs reject the local Qwen settings that are the default
    entry["key_file"] = a.key_file or f"{a.name}.key"
    known = domains()
    unknown = [d for d in a.domain if d not in known]
    if unknown:
        print(f"unknown domain(s) {unknown}: define them first with `selector_models.py domain NAME --org ... "
              f"--account ...` (known: {', '.join(known) or 'none'})", file=sys.stderr)
        return 2
    if a.domain:
        entry["domains"] = sorted(set(a.domain))
    if a.effort:
        if a.provider != "anthropic":
            print("--effort is for anthropic models", file=sys.stderr)
            return 2
        entry["effort"] = a.effort
    sys.path.insert(0, ROOT)
    try:
        from selector import model_entry        # the server's own check, so a bad entry fails here, not at startup
        model_entry({**entry, "url": entry.get("url", "").replace("${LESSONS_SELECTOR_URL}", "http://x")})
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except ImportError:
        pass
    doc = models_doc()
    doc["models"] = [m for m in doc["models"] if m.get("name") != a.name]
    if a.position is None:
        doc["models"].append(entry)
    else:
        doc["models"].insert(a.position, entry)
    os.makedirs(os.path.dirname(MODELS), exist_ok=True)
    _save(MODELS, doc)
    kp = key_path(entry)
    print(f"model {a.name} saved to config/selector/models.json "
          f"({'only for ' + ', '.join(entry['domains']) if a.domain else 'shared'}).")
    if not (os.path.isfile(kp) and os.path.getsize(kp) > 0):
        print(f"no key yet: run `python3 tools/selector_models.py key {a.name}` (or skip it if the model needs none).")
    print("Takes effect after: docker compose restart lessons")
    return 0


def cmd_key(a) -> int:
    doc = _load(MODELS, None)
    entry = next((m for m in (doc or {}).get("models", []) if m.get("name") == a.name), None)
    if entry is None:
        print(f"no model named {a.name} in config/selector/models.json (selector_models.py list)", file=sys.stderr)
        return 2
    key = getpass.getpass(f"key for {a.name} (not shown): ") if sys.stdin.isatty() else sys.stdin.read()
    key = key.strip()
    if not key:
        print("empty key, nothing written", file=sys.stderr)
        return 2
    kp = key_path(entry)
    os.makedirs(os.path.dirname(kp), exist_ok=True)
    fd = os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    os.chmod(kp, 0o600)
    print(f"key written to {os.path.relpath(kp, ROOT)} (mode 600, git-ignored, never synced). Used from the next call.")
    return 0


def cmd_remove(a) -> int:
    doc = _load(MODELS, None)
    if not doc:
        print("no models.json", file=sys.stderr)
        return 2
    before = len(doc["models"])
    doc["models"] = [m for m in doc["models"] if m.get("name") != a.name]
    if len(doc["models"]) == before:
        print(f"no model named {a.name}", file=sys.stderr)
        return 2
    _save(MODELS, doc)
    print(f"removed {a.name} (its key file, if any, is left in secrets/). Takes effect after: docker compose restart lessons")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    d = sub.add_parser("domain")
    d.add_argument("name")
    d.add_argument("--org", action="append", default=[])
    d.add_argument("--account", action="append", default=[], help="email suffix, e.g. @example.com")
    d.set_defaults(fn=cmd_domain)
    ad = sub.add_parser("add")
    ad.add_argument("name")
    ad.add_argument("--provider", choices=PROVIDERS, required=True)
    ad.add_argument("--model", required=True)
    ad.add_argument("--url")
    ad.add_argument("--domain", action="append", default=[])
    ad.add_argument("--key-file")
    ad.add_argument("--effort", choices=("low", "medium", "high"),
                    help="anthropic: think briefly before picking (low is enough; off answered NONE far too often)")
    ad.add_argument("--position", type=int, help="place in the list (0 = first); default last")
    ad.set_defaults(fn=cmd_add)
    k = sub.add_parser("key")
    k.add_argument("name")
    k.set_defaults(fn=cmd_key)
    r = sub.add_parser("remove")
    r.add_argument("name")
    r.set_defaults(fn=cmd_remove)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
