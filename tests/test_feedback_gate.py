#!/usr/bin/env python3
"""The Stop-hook feedback gate: when it asks, when it must not, and that it never asks twice."""
import hashlib, json, os, subprocess, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "hooks", "stop_feedback.py")
SESS = "TSTFEED-0001-aaaa"
KEY = hashlib.sha1(SESS.encode()).hexdigest()[:16]
SEEN = os.path.join(ROOT, "state", "seen", KEY)
ASKED = os.path.join(ROOT, "state", "feedback-asked", KEY + ".json")
A, B = "3a9565e7-0000", "d79a1666-0000"          # real active memories, so the brief lookup finds them
tmp = tempfile.mkdtemp()
TR = os.path.join(tmp, "t.jsonl")


def transcript(prompts, reported=(), last="Fixed it and committed as abc123; all tests pass."):
    with open(TR, "w") as fh:
        for i in range(prompts):
            fh.write(json.dumps({"type": "user", "message": {"content": f"human prompt {i}"}}) + "\n")
            fh.write(json.dumps({"type": "user", "message": {"content": "<task-notification>x</task-notification>"}}) + "\n")
        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": last}]}}) + "\n")
        for r in reported:
            fh.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "mcp__lessons__lesson_feedback", "input": {"id": r, "outcome": "helped"}}]}}) + "\n")


def seen(*ids):
    os.makedirs(os.path.dirname(SEEN), exist_ok=True)
    open(SEEN, "w").write("\n".join(ids) + "\n")


def run(active=False):
    p = subprocess.run(["/usr/bin/python3", HOOK], input=json.dumps(
        {"session_id": SESS, "transcript_path": TR, "stop_hook_active": active, "hook_event_name": "Stop"}),
        capture_output=True, text=True, timeout=10)
    out = json.loads(p.stdout) if p.stdout.strip() else {}
    return p.returncode, out.get("decision"), out.get("reason", "")


def clean():
    for f in (SEEN, ASKED):
        if os.path.exists(f):
            os.remove(f)


bad = 0
def check(name, got, want):
    global bad
    ok = got == want
    bad += not ok
    print(f"{'ok ' if ok else 'BAD'} {name:44} -> {got}")


clean()
transcript(3); check("nothing delivered: no ask", run()[1], None)
seen(A); transcript(1); check("1 prompt + 1 task notification: too early", run()[1], None)
transcript(2); rc, d, reason = run(); check("second prompt: asks", d, "block")
check("  names the memory and the session", ("[3a9565e7]" in reason, 'session="TSTFEED-0001' in reason), (True, True))
check("same memory again: never re-asked", run()[1], None)
seen(A, B); transcript(3); check("new memory one prompt later: rate limit", run()[1], None)
transcript(4); rc, d, reason = run(); check("two prompts later: asks about the new one only", (d, "[d79a1666]" in reason, "[3a9565e7]" in reason), ("block", True, False))
clean(); seen(A, B); transcript(4, reported=["3a9565e7"]); rc, d, reason = run()
check("already reported by the session: skipped", (d, "[3a9565e7]" in reason, "[d79a1666]" in reason), ("block", False, True))
clean(); seen(A); transcript(4); check("another Stop hook already blocked: no ask", run(active=True)[1], None)
clean(); seen(*[f"{m}-0000" for m in ("0e86a609", "07ee8a62", "f9af9bc0", "25f8d59e", "1ec6401b", "81e8ba33", "91c75513", "add242f2")])
transcript(2); rc, d, reason = run(); check("backlog of 8: asks about the newest 6", (d, "[add242f2]" in reason, "[0e86a609]" in reason), ("block", True, False))
transcript(4); check("older 2 of the backlog are never asked", run()[1], None)
clean(); seen(A); transcript(1)
with open(TR, "a") as fh:
    fh.write(json.dumps({"type": "user", "message": {"content": "Stop hook feedback:\nBefore finishing..."}}) + "\n")
check("a Stop hook's own message is not a prompt", run()[1], None)
clean(); seen(A); transcript(3, last="I changed the handler. Should I also update the tests?")
check("turn ends with a question: no ask", run()[1], None)
transcript(3, last="Build is running in the background; I will report when it finishes.")
check("work still running: no ask", run()[1], None)
transcript(3, last="Here is how the selector works: it reads the whole index.")
check("an explanation, no outcome: no ask", run()[1], None)
transcript(3, last="Deployed to dev and verified with a live call; PR #8548 is green.")
check("turn ends with the work finished: asks", run()[1], "block")
clean()
print("ALL OK" if not bad else f"{bad} FAILURES")
sys.exit(1 if bad else 0)
