"""While the memory selector is down, the session is asked to spawn the memory-picker agent once per task
(server.py prompt_outage_block, agents/memory-picker.md). A printed instruction alone is not followed: told to read
the index file, 0 of 4 real sessions did (2026-09-21). So the prompt hook records that a spawn is due, and the path
guard stops the session's next acting tool call until the transcript shows the spawn, the way skill_block does.

It fails open: at most MAX_STOPS stops per request, then everything goes through. Two, not one, because the guard
also runs inside subagents with the same session id and one of them may take the first stop; the message tells a
subagent to simply retry. Any error here must never block a tool.
"""
from __future__ import annotations  # hooks may run under macOS system python 3.9

import hashlib
import json
import os
import re
import time

STATE = os.environ.get("LESSONS_HOOK_STATE_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
HEADING = "## Memory selector is down: spawn the memory picker"
INDEX_NAME = "memory-index"            # memory-index.md, or memory-index-<domain>.md in a domain session
MAX_STOPS = 2
STALE_S = 30 * 60                      # a request nobody acted on stops mattering: the task has moved on


def _path(session: str) -> str:
    return os.path.join(STATE, "picker", hashlib.sha1((session or "nosession").encode()).hexdigest()[:16] + ".json")


def _load(session: str) -> dict:
    try:
        with open(_path(session)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save(session: str, state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_path(session)), exist_ok=True)
        with open(_path(session), "w") as fh:
            json.dump(state, fh)
    except OSError:
        pass


def require(session: str, block: str) -> bool:
    """Called by the prompt hook with what the server returned; records a due spawn when the block asks for one."""
    if HEADING not in (block or ""):
        return False
    _save(session, {"since": time.time(), "stops": 0})
    return True


# The only agent types allowed to pick memories: both have Read and lessons_get and nothing else. A general-purpose
# picker has every tool and treats a SITUATION that describes the next step as its task: 204 of 976 ran commands or
# edited files, one opened a duplicate PR, one dispatched a workflow apply (finding be3eba90, 2026-11-21).
PICKER_TYPES = ("memory-picker", "memory-picker-index")


def agent_guard(tool: str, inp: dict) -> str | None:
    """A stop message when an Agent call is a memory picker (its prompt has the INDEX and SITUATION lines) of any
    other type; None for every other call. Never raises."""
    try:
        if tool not in ("Agent", "Task"):
            return None
        prompt = str((inp or {}).get("prompt") or "")
        # A picker prompt has the block's own INDEX and SITUATION lines; a prompt that only mentions the words in a
        # sentence (an agent analysing picker runs, 2026-12-09) is not one.
        if not (re.search(r"(?m)^\s*INDEX:\s*\S", prompt) and re.search(r"(?m)^\s*SITUATION:", prompt)):
            return None
        kind = str((inp or {}).get("subagent_type") or "general-purpose")
        if kind in PICKER_TYPES:
            return None
        return (f"STOP: a memory picker must be subagent_type \"memory-picker\" or \"memory-picker-index\", not "
                f"\"{kind}\". Those two can only read the index and fetch memories; any other agent has every tool and "
                "may act on the SITUATION. Spawn one of them with the same prompt. If neither type exists in this "
                "session, do not spawn a picker: use lessons_recall(situation) instead.")
    except Exception:  # noqa: BLE001  a guard error must never block a tool
        return None


def spawned(transcript_path: str, since: float) -> bool:
    """True when the transcript holds an Agent (or Task) call naming the index file, made after `since`."""
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 600_000))
            tail = fh.read().decode("utf-8", "ignore").splitlines()
    except (OSError, TypeError):
        return False
    for ln in reversed(tail):
        if INDEX_NAME not in ln or '"tool_use"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        content = (d.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in ("Agent", "Task")
                    and INDEX_NAME in json.dumps(b.get("input") or {})):
                ts = d.get("timestamp") or ""
                try:
                    import datetime
                    when = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    when = since           # no usable timestamp: the call is there, accept it
                if when >= since - 5:
                    return True
    return False


def block(session: str, transcript_path: str, agent_id: str = "") -> tuple[str | None, str | None]:
    """(stop message or None, decision for the log or None).

    A call made inside a subagent is never held: Claude Code puts `agent_id` in the hook input for those, and a
    subagent cannot spawn agents anyway. Without this, a session's worker agents (same session id) took the stops
    and used up both: on 2026-09-23 session e87a0c36 ran 7 workers and that caused most of the day's 7 give-ups."""
    if agent_id:
        return None, None
    state = _load(session)
    if not state or state.get("done"):
        return None, None
    if time.time() - state.get("since", 0) > STALE_S:
        state["done"] = "stale"
        _save(session, state)
        return None, "picker_stale"
    if spawned(transcript_path, state.get("since", 0)):
        state["done"] = "spawned"
        _save(session, state)
        return None, "picker_spawned"
    if state.get("stops", 0) >= MAX_STOPS:
        state["done"] = "gave_up"
        _save(session, state)
        return None, "picker_gave_up"
    state["stops"] = state.get("stops", 0) + 1
    _save(session, state)
    return ("STOP: the memory selector is down and this task has not had its memories picked yet. Spawn the "
            "memory-picker agent first, exactly as the \"Memory selector is down: spawn the memory picker\" block "
            "in your last prompt says (Agent tool, the subagent_type it names, the INDEX, SITUATION and ONLY lines), read "
            "what it returns, then make this call again. If you are a subagent, you cannot spawn agents: just make "
            f"the call again. (Stopped {state['stops']} of {MAX_STOPS} times; after that calls go through.)"), "picker_stop"
