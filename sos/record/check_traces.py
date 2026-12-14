"""Converter invariant checks on one converted session trace (read-only; reported in runs.csv, never used to score).

1. summaries: per test call, the pytest summary lines in its own output vs the invocations that run tests in it
   (a --collect-only invocation prints none). More summaries than invocations is a converter error; fewer is expected
   when the output was cut (| head, | grep) or the run was killed, reported apart.
2. executed <= selected, per invocation with a summary (selection from the standard table's test lists).
3. times: every event ends at or after it starts; a subagent's events start no earlier than its spawn and, when the
   parent waited for it, end no later than the spawn's end (1 s tolerance: separate log clocks).
4. links: every tool event's issued_by names a model event of the same agent.
"""
from collections import Counter

from . import testdur

COND = {"A": "Solo", "B": "Free", "BN": "Free", "P": "Spawn"}
TOL_S = 1.0
LOOP = __import__("re").compile(r"\b(for|while|until)\b[^;]*;\s*do\b|\bxargs\b|\bparallel\b")
TOKEN_TOL = 0.005


def check_trace(tr, bundle, std, ex):
    """Violations of checks 1-4 in one session trace: Counter of check -> count; examples appended to ex."""
    v = Counter()
    by_id = {a["id"]: a for a in tr["agents"]}
    for a in tr["agents"]:
        models = {e["id"] for e in a["events"] if e["kind"] == "model"}
        for e in a["events"]:
            if e["t1"] < e["t0"] - 1e-9:
                v["3 end before start"] += 1
                ex["3 end before start"].append((a["id"], e["id"], e["t0"], e["t1"]))
            if e["kind"] == "tool" and e.get("issued_by") not in models:
                v["4 tool without its model call"] += 1
                ex["4 tool without its model call"].append((a["id"], e["id"], e.get("issued_by")))
            if e.get("class") != "test":
                continue
            cmd = e.get("command") or ""
            segs = [s for s in testdur.segments(cmd) if testdur.scope(s) is not None and testdur.is_pytest_run(s)]
            runs = [s for s in segs if not ({"--collect-only", "--co"} & set(s.split()))]
            own = (e.get("out_tests") or {}) if not e.get("out_tests_from") else {}
            n_sum = len(own.get("summaries") or [])
            if n_sum > len(runs) and LOOP.search(cmd):
                v["1 more summaries: shell loop (expected)"] += 1  # one invocation in the text, run many times
            elif n_sum > len(runs):
                v["1 more summaries than invocations"] += 1
                ex["1 more summaries than invocations"].append((e["id"], n_sum, len(runs), cmd[-100:]))
            elif n_sum < len(runs):
                v["1 fewer summaries (cut or killed output)"] += 1
            if std is not None and n_sum and len(runs) == 1:
                name, table = std._repo(bundle, runs[0], {"repo": None, "cwd": "/work"})
                if table is not None:
                    _, n_sel, _ = std.selection(table, runs[0], "")
                    n_run = testdur.testout.executed(own["summaries"][-1])
                    if n_sel is not None and n_run > n_sel:
                        v["2 executed > selected"] += 1
                        ex["2 executed > selected"].append((e["id"], n_run, n_sel, cmd[-100:]))
        if a.get("spawned_by"):
            parent = by_id.get(a.get("parent"))
            spawn = next((x for x in (parent or {}).get("events", []) if x["id"] == a["spawned_by"]), None)
            if spawn is None:
                v["3 subagent without its spawn"] += 1
                continue
            first = min((x["t0"] for x in a["events"]), default=spawn["t0"])
            last = max((x["t1"] for x in a["events"]), default=spawn["t0"])
            if first < spawn["t0"] - TOL_S:
                v["3 subagent starts before its spawn"] += 1
                ex["3 subagent starts before its spawn"].append((a["id"], first, spawn["t0"]))
            if not spawn.get("background") and last > spawn["t1"] + TOL_S:
                v["3 waited subagent ends after its return"] += 1
                ex["3 waited subagent ends after its return"].append((a["id"], last, spawn["t1"]))
    return v
