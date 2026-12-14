"""What a test command's output says about how many tests ran (record-time test rule).

The converters call `parse(text)` on a tool call's output and keep the result on the event as "out_tests"; they also
note where output went (`redirects(command)`), so a test whose own output holds no summary can borrow it from a later
call that read its log file or polled its background job (`resolve`).
"""
import re

from .pytest_text import summaries

# test cases, as junit counts them; subtests (unittest subTest, sqlglot) are parts of one test case, not tests
EXECUTED = ("passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed")
INTERRUPTED = re.compile(r"Interrupted: \d+ errors? during collection|errors? during collection")
PROGRESS = re.compile(r"\[\s*(\d{1,3})%\]")
# per-test results the agent saw: progress lines (default "tests/x.py ..F. [ 40%]", -q "..F. [ 40%]") and -v lines
# ("tests/x.py::test_a PASSED [ 40%]")
PROGRESS_LINE = re.compile(r"^(?:\S+\.py\s+)?([.FEsxXp]+)\s*(?:\[\s*\d{1,3}%\])?\s*$")
VERBOSE_LINE = re.compile(r"^\S+\.py::\S.*?\s(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")
PRETTY_NONE = re.compile(r"Results \(\d+(?:\.\d+)?s\):[ \t]*\n[ \t]+no tests ran")
REDIRECT = re.compile(r"(?:&>>?|\d?>>?|\|\s*tee(?:\s+-a)?)\s*([\w./~${}-]+)")


def parse(text):
    """{"summaries": [{"executed", "counts", "interrupted"}], "progress": last percent or None} or None if the text
    shows neither a pytest summary nor progress."""
    if not text:
        return None
    text = text.replace("\\n", "\n")
    out = []
    prev = 0
    for s in summaries(text):
        # a collection error stops pytest before any test runs: its summary counts the errors (and module-level
        # skips), not tests; the "Interrupted" line can sit far above the summary after a long error list
        window = text[prev: s.pos]
        prev = s.pos
        interrupted = bool(INTERRUPTED.search(window))
        executed = 0 if interrupted else sum(v for k, v in s.counts.items() if k in EXECUTED)
        out.append({"executed": executed, "counts": s.counts, "interrupted": interrupted, "_pos": s.pos})
    for m in PRETTY_NONE.finditer(text):  # pytest-pretty's block when nothing ran (pytest_text skips it)
        out.append({"executed": 0, "counts": {}, "interrupted": False, "_pos": m.start()})
    out.sort(key=lambda s: s["_pos"])
    for s in out:
        del s["_pos"]
    prog = [int(m.group(1)) for m in PROGRESS.finditer(text)]
    visible = visible_results(text)
    if not out and not prog and not visible:
        return None
    return {"summaries": out, "progress": prog[-1] if prog else None, "visible": visible}


def visible_results(text):
    """Number of tests whose result the output shows: result characters on progress lines, or -v result lines
    (the executed count of a run cut by an early-exit reader, when no summary line is visible)."""
    n = 0
    for line in text.replace("\\n", "\n").splitlines():
        line = line.rstrip()
        m = PROGRESS_LINE.match(line)
        if m and (len(m.group(1)) > 1 or "%]" in line or ".py " in line):
            n += len(m.group(1))
        elif VERBOSE_LINE.match(line):
            n += 1
    return n


def executed(summary):
    """Tests a parsed summary says ran, recomputed from its counts (so a stored trace follows the current rule)."""
    if summary.get("interrupted"):
        return 0
    return sum(v for k, v in (summary.get("counts") or {}).items() if k in EXECUTED)


def merge(a, b):
    """Combine two parse() results of one call's output pieces (in order)."""
    if not a:
        return b
    if not b:
        return a
    return {"summaries": a["summaries"] + b["summaries"],
            "progress": b["progress"] if b["progress"] is not None else a["progress"],
            "visible": (a.get("visible") or 0) + (b.get("visible") or 0)}


def redirects(command):
    """Files a shell command writes its output to (`> f`, `>> f`, `&> f`, `| tee f`), not /dev/null or fd dups."""
    return [p for p in REDIRECT.findall(command or "") if p not in ("/dev/null",) and not p.startswith("&")]


def resolve(agent_events):
    """For each test event of one agent without a summary in its own output: the first later event of the agent
    that read its output file, polled its background job or read its task output, and whose output has a summary.
    A log file counts only when this call wrote it and no other call wrote the same path from this call's start up to
    the read: agents reuse log names, so a later read can show another run's summary. A reader that
    itself writes the path is such another call. A read that also shows a log another call of the agent wrote
    (`tail a.log; tail b.log`) does not count either: its summaries cannot be told apart (Sol 4x8 check, 2026-12-08).
    Sets event["out_tests"] and event["out_tests_from"] in place; returns the number resolved."""
    n = 0
    evs = sorted(agent_events, key=lambda e: e["t0"])
    for i, e in enumerate(evs):
        if e.get("kind") != "tool" or e.get("class") != "test":
            continue
        own = e.get("out_tests")
        if own and own["summaries"]:
            continue
        paths = set(e.get("writes", []))
        task = e.get("task_ref")
        if not paths and not task:
            continue
        others = {p for g in evs if g is not e for p in g.get("writes", [])} - paths
        for f in evs[i + 1:]:
            if f.get("kind") != "tool" or not (f.get("out_tests") or {}).get("summaries"):
                continue
            hay = " ".join(str(f.get(k) or "") for k in ("command", "reads", "reads_task"))
            via_task = bool(task) and task in hay
            via_file = [p for p in paths if p and p in hay]
            if not via_task and not via_file:
                continue
            if via_file and not via_task:
                # another call wrote the path after this call started and before (or at) the read: not this run's
                rewritten = [p for p in via_file if any(
                    g is not e and p in g.get("writes", []) and e["t0"] <= g["t0"] <= f["t0"] for g in evs)]
                if len(rewritten) == len(via_file):
                    continue
                if any(p and p in hay for p in others):
                    continue
            e["out_tests"] = merge(own, f["out_tests"]) if own else f["out_tests"]
            e["out_tests_from"] = f["id"]
            n += 1
            break
    return n
