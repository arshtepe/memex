"""Keep a hook's output under the size Claude Code will actually show the model.

Claude Code persists hook stdout over its limit to a file and gives the model a ~2,000-byte preview instead. Measured
2026-09-18: the session-start block was 40,893 bytes on the Mac and ~62,000 on the PC, and in four PC sessions the
model saw 2,194 bytes of it, the header, with every standing rule in the part that was cut. A rule nobody reads is
worse than no rule, because the store reports it as delivered.

So a hook prints what fits and says what it dropped. Whole items are dropped from the tail, never truncated mid-item:
half a rule is how "never delete" becomes "delete".
"""
import os
import re

# The limit is not documented and was measured between 8.2k and 18.3k characters; 7,000 bytes leaves room for the
# rest of the turn's hook output, which shares the same budget.
DEFAULT = int(os.environ.get("LESSONS_HOOK_MAX_BYTES", "7000"))
ITEM = re.compile(r"\n(?=- \[)")
SECTION = re.compile(r"\n(?=## )")


def size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


ACTION = ("DO:", "FOUND:", "FACT:", "REF:")
META = re.compile(r"\s*\((?P<kind>[a-z]+), (?P<scope>[^,)]+)[^)]*\)")


def clip(text: str, limit: int) -> str:
    """Shorten to the last sentence that fits and SAY it was shortened. Half a rule can mean the opposite of the rule
    ("never use the key for anything but tests" -> "never use the key"), so the session has to see that there is more."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(". "), head.rfind("; "), head.rfind(": "))
    if cut > limit // 2:
        head = head[:cut + 1]
    return head.rstrip() + " …[shortened, lessons_get(id) for the rest]"


def condense(block: str) -> str:
    """Same memories, less of each: id, kind and scope, the WHEN line, and the instruction. What is dropped is the
    provenance tail (confidence, dates, WHY, CHECK, WRONG, and the user's quoted words, SAID: 1.1 KB of the session
    start block on 2026-12-22, room for two more rules) - readable any time with lessons_get(id), and not what a
    session needs in order to follow the rule. Twelve rules a session can see beat four it cannot."""
    out = []
    # Continuation lines (indented deeper) belong to the field above them: dropped with a dropped field or a clipped
    # instruction, kept everywhere else. Before 2026-09-24 every deeper-indented line after an indented one was
    # dropped, which took the "  - ..." items out of every note: session start showed "CONSTRAINTS IN FORCE:" and
    # "RECENT ASKS:" with nothing under them, so the constraints a note exists to carry past compaction never arrived.
    dropping = False
    for line in block.splitlines():
        stripped = line.strip()
        if line.startswith("- ["):
            out.append(META.sub(lambda m: f" ({m.group('kind')}, {m.group('scope')})", line, count=1))
            dropping = False
        elif stripped.startswith("WHEN:"):
            out.append("  WHEN:  " + stripped[5:].strip()[:200])
            dropping = True                   # the WHEN is cut at 200 chars; its wrapped tail goes with it
        elif any(stripped.startswith(p) for p in ACTION):
            head, _, rest = stripped.partition(":")
            out.append(f"  {head}: " + clip(rest.strip(), 260))
            dropping = True                   # clipped: its continuation lines are part of what was cut
        elif stripped.startswith(("WHY:", "CHECK:", "WRONG:", "SAID:")):
            dropping = True                   # provenance, readable any time with lessons_get(id)
        elif dropping and line.startswith("    "):
            continue
        else:
            out.append(line)
            dropping = False
    return "\n".join(out)


# The session's own handoff, which the server sends as the last section of /context (server.OWN_HANDOFF_TITLE). The
# session-start hook lifts it out, trims the rest, and prints it after: it is the one part written for this session
# alone, and on 2026-12-21 the trim dropped it whole. The server caps it at 1,200 bytes; OWN_MAX re-checks that here.
OWN_HANDOFF = "## Your own handoff from before this compaction"
OWN_MAX = 1300


def split_own(body: str) -> tuple[str, str]:
    """(body without the own-handoff section, that section capped at OWN_MAX bytes by whole lines, or "")."""
    at = (body or "").find("\n" + OWN_HANDOFF)
    if at < 0:
        return body or "", ""
    rest, own = body[:at], body[at + 1:]
    nxt = SECTION.search(own, len(OWN_HANDOFF))      # anything after it is not part of the handoff
    if nxt:
        rest, own = rest + own[nxt.start():], own[:nxt.start()]
    lines = []
    for line in own.rstrip().splitlines():
        if size("\n".join(lines + [line])) > OWN_MAX:
            break
        lines.append(line)
    return rest, "\n".join(lines)


def fit(block: str, budget: int = DEFAULT, note: str = "lessons_get(id) brings any of them") -> str:
    """`block` trimmed to `budget` bytes: first by condensing each memory, then by dropping whole items and whole
    sections from the end."""
    block = (block or "").rstrip()
    if not block or size(block) <= budget:
        return block
    if "\n- [" in block:
        smaller = condense(block)
        if size(smaller) <= budget:
            return smaller
        block = smaller
    dropped = 0
    sections = SECTION.split(block)
    while sections:
        body = "\n".join(sections).rstrip()
        plural = "memory" if dropped == 1 else "memories"
        tail = f"\n\n_{dropped} more {plural} did not fit; {note}._" if dropped else ""
        if size(body + tail) <= budget:
            return body + tail
        items = ITEM.split(sections[-1])
        if len(items) > 1:
            sections[-1] = "\n".join(items[:-1])
            dropped += 1
        elif len(sections) > 1:
            dropped += max(0, len(ITEM.split(sections.pop())) - 1)
        else:
            # one item bigger than the whole budget: keep its head, say so plainly
            head = sections[0].encode("utf-8", "replace")[: max(0, budget - 120)].decode("utf-8", "ignore")
            return head + f"\n\n_cut here: this memory is larger than the {budget}-byte hook budget._"
    return ""
