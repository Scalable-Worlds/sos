"""Executed-test counts from the task image's pytest session log (environment/recorder/_pytest_session_log.py in
each task), attached to a trace.

The verifier copies the agent's log into the trial as verifier/pytest_sessions.jsonl. sos reads it first: each
test event of the trace whose pytest invocations can be matched to recorded sessions gets its "out_tests" from the
record (source "record"), in the same shape the converters parse from command output (testout.parse), so the
timing formula (testdur.CountedStandard) is unchanged. Events that cannot be matched keep what the converters
parsed from the output (or nothing), and are counted in the flags.

Matching has no clock to go by (the recorder writes none). Test events are taken in start order; each pytest
invocation of an event takes the first unused session whose arguments match it: exactly, then after dropping
output-only options (-q, -v, --tb, -r, --color, ...), with shell globs in the command matched against the expanded
arguments. A `cd /work/repos/X` in the command must agree with the session's working directory.
"""
import fnmatch
import json
import re
import shlex
from pathlib import Path

RECORD_IN_TRIAL = Path("verifier") / "pytest_sessions.jsonl"
SCHEMA = "pytest-session-log/1"
# options that change only what pytest prints, never which tests run or when it stops
OUTPUT_ONLY = {"-q", "-qq", "-qqq", "-v", "-vv", "-vvv", "-s", "-l", "--no-header", "--no-summary", "-rA", "-ra",
               "-rf", "-rfE", "-rs", "--showlocals", "--disable-warnings", "--capture=no", "--color=no",
               "--color=yes", "--durations=0", "--quiet", "--verbose"}
OUTPUT_ONLY_VALUE = {"--tb", "-r", "--color", "--capture", "--durations", "-W", "--junitxml"}
OUTPUT_ONLY_PREFIX = ("--tb=", "--durations=", "--junitxml=", "--junit-xml=", "-W", "--color=", "--capture=")
CD = re.compile(r"\bcd\s+(/work/repos/[\w.-]+)")


def load(path: Path) -> list:
    """Sessions in start order: {sid, args, cwd, collected, selected, n_selected, ended, executed, counts,
    collect_errors, exitstatus, stopped_early, stop_reason}. A session without an end line was killed: ended False,
    executed and counts from its last progress line (0 if none); collected False if it was killed during collection."""
    sessions, by_sid = [], {}
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}:{n}: not JSON ({e}); a truncated last line means the trial was killed mid-write")
        if row.get("schema") != SCHEMA:
            raise ValueError(f"{path}:{n}: schema {row.get('schema')!r}, expected {SCHEMA}")
        sid, ev = row["sid"], row["ev"]
        if ev == "start":
            s = {"sid": sid, "args": row["args"], "cwd": row["cwd"], "collected": False, "selected": {},
                 "n_selected": None, "ended": False, "executed": 0, "counts": {}, "collect_errors": 0,
                 "collect_skipped": 0, "exitstatus": None, "stopped_early": None, "stop_reason": None}
            sessions.append(s)
            by_sid[sid] = s
            continue
        s = by_sid.get(sid)
        if s is None:
            raise ValueError(f"{path}:{n}: {ev} line of session {sid} before its start line")
        if ev == "collected":
            s.update(collected=True, selected=row["selected"], n_selected=row["n_selected"],
                     collect_errors=row["collect_errors"])
            continue
        s["executed"], s["counts"] = row["executed"], row["counts"]
        if ev == "end":
            s.update(ended=True, collect_errors=row["collect_errors"], collect_skipped=row.get("collect_skipped", 0),
                     exitstatus=row["exitstatus"],
                     stopped_early=row["stopped_early"], stop_reason=row["stop_reason"])
    return sessions


def _pytest_args(seg: str) -> list:
    toks = shlex.split(seg)
    i = next(k for k, t in enumerate(toks) if t.endswith("pytest") or t.endswith("py.test"))
    return toks[i + 1:]


def _norm(args: list) -> list:
    out, skip = [], False
    for k, t in enumerate(args):
        if skip:
            skip = False
            continue
        if t in OUTPUT_ONLY_VALUE:
            skip = True
            continue
        if t in OUTPUT_ONLY or t.startswith(OUTPUT_ONLY_PREFIX):
            continue
        if t == "-p" and k + 1 < len(args) and args[k + 1] == "no:cacheprovider":
            skip = True
            continue
        out.append(t)
    return out


def _glob_match(pat: list, args: list) -> bool:
    """pat may hold shell globs; each glob token takes one or more consecutive args."""
    if not pat:
        return not args
    p = pat[0]
    if not any(c in p for c in "*?["):
        return bool(args) and args[0] == p and _glob_match(pat[1:], args[1:])
    k = 0
    while k < len(args) and fnmatch.fnmatchcase(args[k], p):
        k += 1
        if _glob_match(pat[1:], args[k:]):
            return True
    return False


def _matches(seg_args: list, session: dict, cd) -> bool:
    if cd and not (session["cwd"] == cd or session["cwd"].startswith(cd + "/")):
        return False
    a = session["args"]
    return seg_args == a or _norm(seg_args) == _norm(a) or _glob_match(_norm(seg_args), _norm(a))


def as_out_tests(session: dict) -> dict:
    """A session as one testout.parse() summary. A collection error stops pytest before any test runs: the summary
    is "interrupted" (testout.executed counts 0), even if module-level skips were counted while collecting."""
    ran = session["executed"] - session.get("collect_skipped", 0)
    return {"executed": session["executed"], "counts": dict(session["counts"]),
            "interrupted": bool(session["collect_errors"]) and ran == 0}


def test_runs(trace: dict) -> list:
    """The trace's test events that run pytest, in start order."""
    from .record import testdur
    from .record.segments import scope, segments
    evs = sorted((e for a in trace["agents"] for e in a["events"]
                  if e.get("kind") == "tool" and e.get("class") == "test"), key=lambda e: e["t0"])
    return [e for e in evs if any(scope(s) is not None and testdur.is_pytest_run(s)
                                  for s in segments(e.get("command") or ""))]


def no_record(trace: dict) -> dict:
    """attach()'s counts for a trial without a record: every test command takes its count from the output."""
    return {"events_record": 0, "events_output": len(test_runs(trace)), "sessions_used": 0,
            "killed_sessions_used": 0, "sessions_unused": 0}


def attach(trace: dict, sessions: list) -> dict:
    """Set out_tests from the record on every test event whose invocations all match; returns counts
    {events_record, events_output, sessions_used, sessions_unused, killed_sessions_used}."""
    from .record import testdur
    from .record.segments import scope, segments
    events = sorted((e for a in trace["agents"] for e in a["events"]
                     if e.get("kind") == "tool" and e.get("class") == "test"), key=lambda e: e["t0"])
    used = set()
    stats = {"events_record": 0, "events_output": 0, "sessions_used": 0, "killed_sessions_used": 0}
    for e in events:
        cmd = e.get("command") or ""
        segs = [s for s in segments(cmd) if scope(s) is not None and testdur.is_pytest_run(s)]
        if not segs:
            continue
        m = CD.search(cmd)
        cd = m.group(1) if m else None
        picked = []
        for seg in segs:
            args = _pytest_args(seg)
            s = next((s for s in sessions if s["sid"] not in used and s["sid"] not in {p["sid"] for p in picked}
                      and _matches(args, s, cd)), None)
            if s is None:
                break
            picked.append(s)
        if len(picked) != len(segs):
            stats["events_output"] += 1
            continue
        used.update(s["sid"] for s in picked)
        e["out_tests"] = {"summaries": [as_out_tests(s) for s in picked], "progress": None, "source": "record"}
        e["record_sessions"] = [s["sid"] for s in picked]
        stats["events_record"] += 1
        stats["sessions_used"] += len(picked)
        stats["killed_sessions_used"] += sum(not s["ended"] for s in picked)
    stats["sessions_unused"] = len(sessions) - len(used)
    return stats
