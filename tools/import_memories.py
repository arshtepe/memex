import sys, json, server
items = json.load(sys.stdin)
ok, dup = 0, 0
for m in items:
    r = server.do_record(m["kind"], m["trigger"], m["rule"], m["evidence"], m["scope"], m.get("tags", []),
                         m.get("verify", ""), False, provenance=m.get("provenance", "observed"),
                         wrong_prior=m.get("wrong_prior", ""), status=m.get("status", "active"),
                         category=m.get("category") or None, ages=m.get("ages") or None,
                         breaks_when=m.get("breaks_when", ""), said=m.get("said", ""))
    if isinstance(r, list):
        dup += 1
        print("DUP   %-10s %-58s ~ %s (%.2f)" % (m["kind"], m["trigger"][:58], r[0]["trigger"][:45], r[0]["score"] or 0))
    else:
        ok += 1
        flag = "W" if m.get("wrong_prior") else " "
        print("OK  %s %-10s %-14s %s  %s" % (flag, r["kind"], r["scope"], r["id"][:8], m["trigger"][:66]))
print("stored %d, refused as duplicate %d" % (ok, dup))
