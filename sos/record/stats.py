"""Small helpers shared by the session-log converters."""
import datetime as dt
import json
import re

# the tool-use id in a Claude Code background completion notice
NOTICE_RE = re.compile(r"<tool-use-id>([^<\s]+)</tool-use-id>")
# the first message of a Codex subagent thread, after its replay of the parent's history
CODEX_CHILD_START = "You are now a newly spawned child agent"


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def blocks(row):
    """Content blocks of one transcript row (a list of dicts; [] for plain-text messages)."""
    msg = row.get("message")
    c = msg.get("content") if isinstance(msg, dict) else None
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


def codex_own_rows(rows: list) -> list:
    """The rows of a Codex rollout that belong to its own thread: after CODEX_CHILD_START in a child, all of them in a
    main thread or in a child from a client that does not replay the parent's history."""
    for i, r in enumerate(rows):
        p = r.get("payload") or {}
        if r.get("type") == "response_item" and p.get("type") == "message" and CODEX_CHILD_START in json.dumps(
                p.get("content"), ensure_ascii=False):
            return rows[i + 1:]
    return rows
