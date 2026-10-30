#!/usr/bin/env python3
"""Watch pull requests for whatever needs an answer, and exit when something does, so the session wakes up.

Sessions used to write this loop themselves. On 2026-10-30 one wrote seven copies in a day, ran them as
`loop.sh | grep -m1 .`, and lost 14 review threads: grep left, the loop did not, so the background task never ended
and never woke the session, while the loop kept writing each new id to its seen file and dying on the print. Hence:

    python3 tools/prwatch.py watch 2231 2233          # waits, prints what is unhandled, exits. Run it in the background
    python3 tools/prwatch.py check 2231 2233          # the same list right now, never waits
    python3 tools/prwatch.py ack --last               # I handled everything in the last report
    python3 tools/prwatch.py ack 2231 T4423374031     # I handled these, leave the rest open

Rules it keeps:
- It ends by exiting. Run it as it is, with nothing after a pipe: the exit is what wakes the session.
- Nothing is pre-marked. The first run reports every open thing, whenever it was posted.
- Only `ack` marks something handled, never the watcher, so a report nobody read is simply printed again. An unresolved
  thread also stops being reported once its last comment is mine or it is resolved, without an ack.
- A failed pass is not silence: after --max-errors failures in a row it says so and exits 1, the PRs are then unwatched.
- A bot that rewrites a comment makes it new again: every key carries the comment's last update.
- It exits by itself when the session that started it is gone, so a dead session leaves no loop behind.

Exit codes: 0 something to report (or --max-wait passed with nothing, it says so), 1 the watcher failed, 2 bad usage.
State is one JSON file per repo in ~/.memex/prwatch (--state to move it), so a restart or another session resumes it.
Only `gh` is needed. Standard library only: the Mac's system Python is 3.9.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time

DEFAULT_IGNORE = ("linear", "github-actions")    # ticket links and Terraform plans; a failed job shows as a failed check
FAILED_CHECK = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"}
SNIPPET = 300

QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state url headRefOid
    commits(last: 1) { nodes { commit { oid author { user { login } }
      statusCheckRollup { contexts(first: 100) { nodes {
        __typename
        ... on CheckRun { name conclusion detailsUrl }
        ... on StatusContext { context state targetUrl } } } } } } }
    reviewThreads(first: 100) { nodes { id isResolved path line
      first: comments(first: 1) { nodes { databaseId updatedAt body url author { login } } }
      last: comments(last: 1) { nodes { databaseId createdAt updatedAt body url author { login } } } } }
    comments(last: 100) { nodes { databaseId updatedAt body url author { login } } }
    reviews(last: 100) { nodes { databaseId state updatedAt body url author { login } } }
  } } }"""


class GhError(Exception):
    pass


def gh(args: list[str]) -> str:
    r = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise GhError((r.stderr or r.stdout).strip()[:300])
    return r.stdout


def login(a: dict | None) -> str:
    """REST says devin-ai-integration[bot], GraphQL says devin-ai-integration."""
    return ((a or {}).get("login") or "").replace("[bot]", "")


def snippet(body: str | None) -> str:
    """One line of a comment: no hidden markers and no line breaks, so a comment cannot pass for a line of this report."""
    text = re.sub(r"<!--.*?-->", " ", body or "", flags=re.S)
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = " ".join(text.split())
    return text[:SNIPPET] + ("..." if len(text) > SNIPPET else "")


def fetch(repo: str, number: int) -> dict:
    owner, name = repo.split("/", 1)
    out = json.loads(gh(["api", "graphql", "-f", "query=" + QUERY, "-F", f"owner={owner}", "-F", f"name={name}",
                         "-F", f"number={number}"]))
    if out.get("errors"):
        raise GhError(str(out["errors"])[:300])
    pr = ((out.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        raise GhError(f"no PR {number} in {repo}")
    return pr


def thread_events(pr: dict, me: str, ignore: set) -> list[dict]:
    out = []
    for t in pr["reviewThreads"]["nodes"]:
        first, last = (t["first"]["nodes"] or [None])[0], (t["last"]["nodes"] or [None])[0]
        if t["isResolved"] or not first or not last:
            continue
        who = login(last["author"])
        # my reply closes the thread for now, unless the opening comment was rewritten after that reply
        rewritten = first["updatedAt"] > last["createdAt"] and first["databaseId"] != last["databaseId"]
        if (who == me or who in ignore) and not rewritten:
            continue
        where = f"{t.get('path') or ''}:{t.get('line') or ''}"
        out.append({"key": f"T{first['databaseId']}", "stamp": f"{last['databaseId']}@{last['updatedAt']}/{first['updatedAt']}",
                    "text": f"thread {where} by {login(first['author'])}: {snippet((first if rewritten else last)['body'])}",
                    "url": last.get("url") or ""})
    return out


def comment_events(pr: dict, me: str, ignore: set) -> list[dict]:
    out = []
    for c in pr["comments"]["nodes"]:
        who = login(c["author"])
        if who != me and who not in ignore:
            out.append({"key": f"C{c['databaseId']}", "stamp": c["updatedAt"], "text": f"comment by {who}: {snippet(c['body'])}",
                        "url": c.get("url") or ""})
    for r in pr["reviews"]["nodes"]:
        who = login(r["author"])
        body = snippet(r["body"])
        # a COMMENTED review with no text is only the wrapper of inline comments, which arrive as threads
        if who == me or who in ignore or r["state"] == "PENDING" or (r["state"] == "COMMENTED" and not body):
            continue
        out.append({"key": f"R{r['databaseId']}", "stamp": r["updatedAt"], "text": f"review {r['state']} by {who}: {body}",
                    "url": r.get("url") or ""})
    return out


def head_events(pr: dict, me: str, ignore: set, ignore_checks: set) -> list[dict]:
    nodes = pr["commits"]["nodes"]
    if not nodes:
        return []
    commit = nodes[0]["commit"]
    sha = commit["oid"]
    out = []
    author = login((commit.get("author") or {}).get("user"))
    if author and author != me and author not in ignore:
        out.append({"key": f"P{sha[:12]}", "stamp": sha, "text": f"push by {author}: {sha[:12]}", "url": ""})
    rollup = commit.get("statusCheckRollup") or {}
    for c in (rollup.get("contexts") or {}).get("nodes") or []:
        name = c.get("name") or c.get("context") or "?"
        if (c.get("conclusion") or c.get("state")) in FAILED_CHECK and name not in ignore_checks:
            out.append({"key": f"X{sha[:12]}:{name}", "stamp": sha, "text": f"check failed: {name}",
                        "url": c.get("detailsUrl") or c.get("targetUrl") or ""})
    return out


def unhandled(pr: dict, handled: dict, me: str, ignore: set, ignore_checks: set) -> list[dict]:
    """What this PR still needs from me: everything open that was not acked at its current version."""
    events = thread_events(pr, me, ignore) + comment_events(pr, me, ignore) + head_events(pr, me, ignore, ignore_checks)
    return [e for e in events if handled.get(e["key"]) != e["stamp"]]


def load_state(path: str) -> dict:
    try:
        with open(path) as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        st = {}
    st.setdefault("handled", {})
    st.setdefault("closed", {})
    st.setdefault("last", {})
    return st


def save_state(path: str, st: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(st, fh, indent=1)
    os.replace(tmp, path)


def scan(repo: str, numbers: list[int], st: dict, me: str, ignore: set, ignore_checks: set) -> tuple[list[str], dict, list[int]]:
    """(report lines, {pr: {key: stamp}} of those lines, PRs that closed). Raises GhError if a PR cannot be read."""
    lines, reported, closed = [], {}, []
    for n in numbers:
        pr = fetch(repo, n)
        if pr["state"] != "OPEN":
            closed.append(n)
            lines.append(f"PR {n} {pr['state']}: no longer watched {pr['url']}")
            continue
        events = unhandled(pr, st["handled"].get(str(n), {}), me, ignore, ignore_checks)
        reported[str(n)] = {e["key"]: e["stamp"] for e in events}
        for e in events:
            lines.append(f"PR {n} [{e['key']}] {e['text']}" + (f" {e['url']}" if e["url"] else ""))
    return lines, reported, closed


def report(lines: list[str]) -> bool:
    """Print them. False if nobody is reading (a closed pipe): then nothing may count as delivered."""
    try:
        for line in lines:
            print(line, flush=True)
        return True
    except BrokenPipeError:
        try:
            sys.stdout = open(os.devnull, "w")      # or Python fails again flushing stdout on the way out
        except OSError:
            pass
        return False


def cmd_watch(a, repo: str, path: str, once: bool) -> int:
    me = gh(["api", "user", "--jq", ".login"]).strip()
    ignore = set(DEFAULT_IGNORE) | {login({"login": x}) for x in a.ignore}
    checks = set(a.ignore_check)
    started, parent, errors = time.time(), os.getppid(), 0
    while True:
        st = load_state(path)                   # re-read: an ack may land while this waits
        numbers = [n for n in a.prs if str(n) not in st["closed"]]
        if not numbers:
            return 0 if report(["all watched PRs are closed"]) else 1
        try:
            lines, reported, closed = scan(repo, numbers, st, me, ignore, checks)
            errors = 0
        except (GhError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
            errors += 1
            if errors >= a.max_errors or once:
                report([f"WATCHER FAILED, these PRs are NOT being watched: {type(e).__name__}: {e}"])
                return 1
            time.sleep(a.interval)
            continue
        if lines or once:
            if not lines:
                lines = ["nothing unhandled"]
            elif any(reported.values()):
                state = f" --state {a.state}" if a.state else ""
                lines.append(f"{sum(len(v) for v in reported.values())} unhandled. Handle each, then run "
                             f"`python3 {os.path.abspath(__file__)} ack --last --repo {repo}{state}` and watch again.")
            if not report(lines):
                return 1
            st = load_state(path)
            st["last"] = reported
            for n in closed:
                st["closed"][str(n)] = True
            save_state(path, st)
            return 0
        if a.max_wait and time.time() - started >= a.max_wait:
            return 0 if report([f"nothing new after {a.max_wait}s: still unwatched until you run this again"]) else 1
        if os.getppid() != parent:              # the session that started this is gone
            return 1
        time.sleep(a.interval)


def cmd_ack(a, path: str) -> int:
    st = load_state(path)
    if a.last:
        n = 0
        for pr, keys in st["last"].items():
            st["handled"].setdefault(pr, {}).update(keys)
            n += len(keys)
        st["last"] = {}
        save_state(path, st)
        print(f"acked {n}")
        return 0
    if len(a.keys) < 2:
        print("ack needs --last, or a PR number and keys")
        return 2
    pr, keys = a.keys[0], a.keys[1:]
    last = st["last"].get(pr, {})
    missing = [k for k in keys if k not in last]
    if missing:
        print(f"not in the last report for PR {pr}: {' '.join(missing)}")
        return 2
    for k in keys:
        st["handled"].setdefault(pr, {})[k] = last.pop(k)
    save_state(path, st)
    print(f"acked {len(keys)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", help="owner/name; default: the repo of the current folder")
    common.add_argument("--state", help="state file; default ~/.memex/prwatch/<owner>-<name>.json")
    for name in ("watch", "check"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("prs", nargs="+", type=int)
        p.add_argument("--interval", type=float, default=90, help="seconds between looks")
        p.add_argument("--max-wait", type=float, default=0, help="give up after this many seconds; 0 waits on")
        p.add_argument("--max-errors", type=int, default=10, help="failed looks in a row before it reports and exits")
        p.add_argument("--ignore", action="append", default=[], help="another login whose comments do not count")
        p.add_argument("--ignore-check", action="append", default=[], help="a check whose failure does not count")
    p = sub.add_parser("ack", parents=[common])
    p.add_argument("--last", action="store_true", help="everything in the last report")
    p.add_argument("keys", nargs="*", help="PR number, then keys from the report")
    a = ap.parse_args()
    try:
        repo = a.repo or gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()
    except GhError as e:
        print(f"cannot tell the repo, pass --repo: {e}")
        return 2
    path = a.state or os.path.expanduser(f"~/.memex/prwatch/{repo.replace('/', '-')}.json")
    if a.cmd == "ack":
        return cmd_ack(a, path)
    try:
        return cmd_watch(a, repo, path, once=a.cmd == "check")
    except GhError as e:
        report([f"WATCHER FAILED, these PRs are NOT being watched: {e}"])
        return 1


if __name__ == "__main__":
    sys.exit(main())
