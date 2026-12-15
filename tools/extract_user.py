import json, glob, os, re, time
root = os.path.expanduser("~/.claude/projects")
cutoff = time.time() - 7*86400
skip_sessions = [x.strip() for x in os.environ.get("LESSONS_EXCLUDE_SESSIONS", "").split(",") if x.strip()]
out = []
for f in sorted(glob.glob(f"{root}/*/*.jsonl")):
    if os.path.getmtime(f) < cutoff or any(s in f for s in skip_sessions): continue
    proj = re.sub(r"^-(?:Users|home)-[^-]+-(?:Projects-)?", "", os.path.basename(os.path.dirname(f)))
    sid = os.path.basename(f)[:8]
    msgs = []
    for line in open(f, errors="ignore"):
        try: m = json.loads(line)
        except Exception: continue
        if m.get("type") != "user" or m.get("isMeta"): continue
        c = (m.get("message") or {}).get("content")
        if isinstance(c, list):
            texts = [b.get("text","") for b in c if isinstance(b, dict) and b.get("type") == "text"]
            if not texts: continue
            c = "\n".join(texts)
        if not isinstance(c, str): continue
        c = re.sub(r"<system-reminder>.*?</system-reminder>", "", c, flags=re.S)
        c = re.sub(r"<local-command-caveat>.*?</local-command-caveat>", "", c, flags=re.S)
        c = re.sub(r"<local-command-stdout>.*?</local-command-stdout>", "", c, flags=re.S)
        c = re.sub(r"<command-(?:name|message|args)>.*?</command-(?:name|message|args)>", "", c, flags=re.S)
        c = re.sub(r"\[Request interrupted by user.*?\]", "", c)
        c = c.strip()
        if not c or c.startswith("<") : continue
        if len(c) > 1500: c = c[:1500] + " …[trunc]"
        ts = (m.get("timestamp") or "")[:16]
        msgs.append(f"[{ts}] {c}")
    if msgs:
        out.append(f"\n===== {proj} / {sid} ({len(msgs)} user msgs) =====\n" + "\n".join(msgs))
open("user_msgs.txt","w").write("\n".join(out))
print("sessions:", len(out), "bytes:", os.path.getsize("user_msgs.txt"))
