#!/usr/bin/env python3
"""Watch pull requests for every change, and exit when there is one, so the session wakes up.

Sessions used to write this loop themselves. On 2026-10-30 one wrote seven copies in a day, ran them as
`loop.sh | grep -m1 .`, and lost 14 review threads: grep left, the loop did not, so the background task never ended
and never woke the session, while the loop kept writing each new id to its seen file and dying on the print. Hence:

    python3 tools/prwatch.py watch 2231 2233          # waits, prints what is unhandled, exits. Run it in the background
    python3 tools/prwatch.py check 2231 2233          # the same list right now, never waits
    python3 tools/prwatch.py ack --last               # I handled everything in the last report
    python3 tools/prwatch.py ack 2231 T4423374031     # I handled these, leave the rest open

Everything is reported unless the caller turns it off, because a session cannot act on what it never heard about:
comments and reviews from anyone including bots and my own login, thread replies and resolves, pushes, checks failing
and all passing, title, description, base, draft, labels, reviewers, assignees, review decision, merge conflicts and the
merge queue. Lines that want a reply say NEEDS ANSWER. To narrow it, repeat --skip with one of threads, comments,
reviews, pushes, checks (failed and passed), passing (only "all checks passed"), meta, mine, bots; --ignore <login> and
--ignore-check <name> drop one author or one check. Example: watch 2231 --skip bots --skip mine.

Rules it keeps:
- It ends by exiting. Run it as it is, with nothing after a pipe: the exit is what wakes the session.
- Nothing is pre-marked. The first run reports every open thing, whenever it was posted.
- Only `ack` marks something handled, never the watcher, so a report nobody read is simply printed again.
- A resolved thread is reported only if it was reported open before. Title, labels and the like have no history to
  report, so the first run only notes their values; a conflict, a queue entry or someone else's head commit is reported.
- A failed pass is not silence: after --max-errors failures in a row it says so and exits 1, the PRs are then unwatched.
- A bot that rewrites a comment makes it new again: every key carries the comment's last update.
- It exits by itself when the session that started it is gone, so a dead session leaves no loop behind.

Exit codes: 0 something to report (or --max-wait passed with nothing, it says so), 1 the watcher failed, 2 bad usage.
State is one JSON file per repo in ~/.memex/prwatch (--state to move it), so a restart or another session resumes it.
Only `gh` is needed. Standard library only: the Mac's system Python is 3.9.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

SKIPPABLE = ("threads", "comments", "reviews", "pushes", "checks", "passing", "meta", "mine", "bots")
FAILED_CHECK = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"}
SNIPPET = 300
OLD = "\0old\0"                                  # where a change report shows the previous value

QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state url headRefOid title body baseRefName isDraft mergeable reviewDecision mergeQueueEntry { state }
    labels(first: 50) { nodes { name } }
    assignees(first: 20) { nodes { login } }
    reviewRequests(first: 20) { nodes { requestedReviewer {
      ... on User { login } ... on Bot { login } ... on Team { name } } } }
    commits(last: 1) { nodes { commit { oid author { user { __typename login } }
      statusCheckRollup { state contexts(first: 100) { nodes {
        __typename
        ... on CheckRun { name conclusion detailsUrl }
        ... on StatusContext { context state targetUrl } } } } } } }
    reviewThreads(first: 100) { nodes { id isResolved path line resolvedBy { __typename login }
      first: comments(first: 1) { nodes { databaseId updatedAt body url author { __typename login } } }
      last: comments(last: 1) { nodes { databaseId createdAt updatedAt body url author { __typename login } } } } }
    comments(last: 100) { nodes { databaseId updatedAt body url author { __typename login } } }
    reviews(last: 100) { nodes { databaseId state updatedAt body url author { __typename login } } }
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


def is_bot(a: dict | None) -> bool:
    return (a or {}).get("__typename") == "Bot" or ((a or {}).get("login") or "").endswith("[bot]")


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


def event(cat: str, key: str, stamp: str, text: str, url: str = "", actor: dict | None = None, **extra) -> dict:
    return {"cat": cat, "key": key, "stamp": stamp, "text": text, "url": url or "", "who": login(actor), "bot": is_bot(actor),
            **extra}


def byline(a: dict | None, me: str) -> str:
    who = login(a) or "?"
    return f"{who} (my login)" if who == me else who


def thread_events(pr: dict, me: str) -> list[dict]:
    out = []
    for t in pr["reviewThreads"]["nodes"]:
        first, last = (t["first"]["nodes"] or [None])[0], (t["last"]["nodes"] or [None])[0]
        if not first or not last:
            continue
        key, where = f"T{first['databaseId']}", f"{t.get('path') or ''}:{t.get('line') or ''}"
        if t["isResolved"]:
            out.append(event("threads", key, f"resolved/{last['databaseId']}", f"thread {where} resolved by "
                             f"{byline(t.get('resolvedBy'), me)}", last.get("url"), t.get("resolvedBy"), reopened_only=True))
            continue
        # a rewritten opening comment outranks my reply: bots describe new problems in their old comments
        rewritten = first["updatedAt"] > last["createdAt"] and first["databaseId"] != last["databaseId"]
        src = first if rewritten else last
        ask = "" if login(src["author"]) == me else "NEEDS ANSWER "
        out.append(event("threads", key, f"{last['databaseId']}@{last['updatedAt']}/{first['updatedAt']}",
                         f"{ask}thread {where} by {byline(src['author'], me)}: {snippet(src['body'])}", last.get("url"),
                         src["author"]))
    return out


def comment_events(pr: dict, me: str) -> list[dict]:
    out = [event("comments", f"C{c['databaseId']}", c["updatedAt"], f"comment by {byline(c['author'], me)}: {snippet(c['body'])}",
                 c.get("url"), c["author"]) for c in pr["comments"]["nodes"]]
    for r in pr["reviews"]["nodes"]:
        body = snippet(r["body"])
        # a COMMENTED review with no text is only the wrapper of inline comments, which arrive as threads
        if r["state"] == "PENDING" or (r["state"] == "COMMENTED" and not body):
            continue
        out.append(event("reviews", f"R{r['databaseId']}", r["updatedAt"], f"review {r['state']} by {byline(r['author'], me)}: {body}",
                         r.get("url"), r["author"]))
    return out


def check_events(pr: dict, ignore_checks: set) -> list[dict]:
    nodes = pr["commits"]["nodes"]
    if not nodes:
        return []
    commit, out = nodes[0]["commit"], []
    sha = commit["oid"]
    rollup = commit.get("statusCheckRollup") or {}
    for c in (rollup.get("contexts") or {}).get("nodes") or []:
        name = c.get("name") or c.get("context") or "?"
        if (c.get("conclusion") or c.get("state")) in FAILED_CHECK and name not in ignore_checks:
            url = c.get("detailsUrl") or c.get("targetUrl") or ""
            # Keyed by the run's own URL too: a rerun of the same check on the same commit is a new job, and
            # its failure must not pass as one already seen (2026-12-01, PR 3045's console rerun went unreported).
            out.append(event("checks", f"X{sha[:12]}:{name}:{url.rsplit('/', 1)[-1]}", sha, f"check failed: {name}", url))
    if rollup.get("state") == "SUCCESS":
        out.append(event("passing", f"S{sha[:12]}", sha, f"all checks passed on {sha[:12]}"))
    return out


def names(pr: dict, field: str, read) -> str:
    return ", ".join(sorted(filter(None, (read(n) for n in ((pr.get(field) or {}).get("nodes") or [])))))


def meta_events(pr: dict, me: str) -> list[dict]:
    """Values with no history to report. `seed` is what the first look counts as already known."""
    out, url = [], pr.get("url")
    nodes = pr["commits"]["nodes"]
    if nodes:
        commit = nodes[0]["commit"]
        user = (commit.get("author") or {}).get("user")
        mine = login(user) in ("", me)
        out.append(event("pushes", "M:head", commit["oid"], f"new push by {byline(user, me)}: {commit['oid']} (was {OLD})", url, user,
                         seed=commit["oid"] if mine else ""))
    reviewer = lambda n: (lambda r: r.get("login") or r.get("name"))(n.get("requestedReviewer") or {})  # noqa: E731
    values = {"title": pr.get("title"), "base": pr.get("baseRefName"), "draft": str(pr.get("isDraft", "")),
              "review decision": pr.get("reviewDecision"), "labels": names(pr, "labels", lambda n: n.get("name")),
              "assignees": names(pr, "assignees", login), "requested reviewers": names(pr, "reviewRequests", reviewer)}
    for field, value in values.items():
        value = str(value or "")
        out.append(event("meta", f"M:{field}", value, f"{field} changed from {OLD} to {value or 'none'}", url, seed=value))
    body = pr.get("body") or ""
    digest = hashlib.sha1(body.encode()).hexdigest()[:12]
    out.append(event("meta", "M:description", digest, f"description changed: {snippet(body)}", url, seed=digest))
    if pr.get("mergeable") in ("MERGEABLE", "CONFLICTING"):
        out.append(event("meta", "M:mergeable", pr["mergeable"], f"merge state changed from {OLD} to {pr['mergeable']}", url,
                         seed="MERGEABLE"))
    queue = (pr.get("mergeQueueEntry") or {}).get("state") or "not queued"
    out.append(event("meta", "M:queue", queue, f"merge queue changed from {OLD} to {queue}", url, seed="not queued"))
    return out


def all_events(pr: dict, me: str, ignore_checks) -> list[dict]:
    return thread_events(pr, me) + comment_events(pr, me) + check_events(pr, set(ignore_checks)) + meta_events(pr, me)


def wanted(e: dict, me: str, skip, ignore) -> bool:
    return not (e["cat"] in skip or (e["cat"] == "passing" and "checks" in skip) or e["who"] in ignore
                or (e["who"] == me and "mine" in skip) or (e["bot"] and "bots" in skip))


def unhandled(pr: dict, handled: dict, me: str, skip=(), ignore=(), ignore_checks=()) -> list[dict]:
    """Every change this PR has that was not acked at its current version and the caller did not turn off."""
    out = []
    for e in all_events(pr, me, ignore_checks):
        if not wanted(e, me, skip, ignore) or (e.get("reopened_only") and e["key"] not in handled):
            continue
        old = handled.get(e["key"], e["seed"]) if "seed" in e else handled.get(e["key"])
        if old != e["stamp"]:
            out.append(dict(e, text=e["text"].replace(OLD, old or "none")))
    return out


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


def scan(repo: str, numbers: list[int], st: dict, me: str, skip: set, ignore: set, ignore_checks: set):
    """(report lines, {pr: {key: stamp}} of those lines, PRs that closed, first-look values to keep).
    Raises GhError if a PR cannot be read."""
    lines, reported, closed, seeds = [], {}, [], {}
    for n in numbers:
        pr = fetch(repo, n)
        if pr["state"] != "OPEN":
            closed.append(n)
            lines.append(f"PR {n} {pr['state']}: no longer watched {pr['url']}")
            continue
        handled = st["handled"].get(str(n), {})
        new = {e["key"]: e["seed"] for e in all_events(pr, me, ignore_checks) if "seed" in e and e["key"] not in handled}
        if new:
            seeds[str(n)] = new
        events = unhandled(pr, handled, me, skip, ignore, ignore_checks)
        reported[str(n)] = {e["key"]: e["stamp"] for e in events}
        for e in events:
            lines.append(f"PR {n} [{e['key']}] {e['text']}" + (f" {e['url']}" if e["url"] else ""))
    return lines, reported, closed, seeds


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
    skip, ignore, checks = set(a.skip), {login({"login": x}) for x in a.ignore}, set(a.ignore_check)
    started, parent, errors = time.time(), os.getppid(), 0
    while True:
        st = load_state(path)                   # re-read: an ack may land while this waits
        numbers = [n for n in a.prs if str(n) not in st["closed"]]
        if not numbers:
            return 0 if report(["all watched PRs are closed"]) else 1
        try:
            lines, reported, closed, seeds = scan(repo, numbers, st, me, skip, ignore, checks)
            errors = 0
        except (GhError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
            errors += 1
            if errors >= a.max_errors or once:
                report([f"WATCHER FAILED, these PRs are NOT being watched: {type(e).__name__}: {e}"])
                return 1
            time.sleep(a.interval)
            continue
        if seeds:
            st = load_state(path)
            for n, values in seeds.items():
                for k, v in values.items():
                    st["handled"].setdefault(n, {}).setdefault(k, v)
            save_state(path, st)
        if lines or once:
            if not lines:
                lines = ["nothing new"]
            elif any(reported.values()):
                state = f" --state {a.state}" if a.state else ""
                lines.append(f"{sum(len(v) for v in reported.values())} updates. Read them all, act on what needs it, then run "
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
        p.add_argument("--skip", action="append", default=[], choices=SKIPPABLE, help="turn one kind of update off; repeat")
        p.add_argument("--ignore", action="append", default=[], help="a login whose activity is not reported")
        p.add_argument("--ignore-check", action="append", default=[], help="a check whose failure is not reported")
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
