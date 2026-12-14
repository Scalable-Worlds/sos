"""Record time: a run's time computed only from what its logs record.

Model call: L + output_tokens / v (parameter set a: per system; b: shared = median of the per-system values).
Test command: its idle-VM standard duration (testdur.Standard), not capped by the measured duration (which is what
varies with the environment); no replay -> its measured duration, flagged. A test that stopped early (-x, collection
error) is charged its full standard time, in every environment alike. Other tool classes: the median measured duration of the class over all traces.
Full format: events keep their measured predecessors (within an agent, the events that ended before they started; a
subagent starts at its spawn's start); a foreground spawn ends with its child; a wait ends no earlier than what ended
before it in the measured log. Compact format: per agent N*(L+h) + O/v + sum of standard test times, with the
parent's time spread evenly over its turns and blocked from start_turn to return_turn by the child.
Spawn: the slowest worker + measured merge + one standard full-suite pass.
"""
import bisect
import statistics as st
from collections import defaultdict

import numpy as np

NON_TEST = ("shell", "read", "edit", "other")
FG_TOL = 1.0  # s: a spawn whose measured end is within this of its child's last event waited for the child


def _overlapped(model, tools):
    return any(t["t0"] < model["t1"] and t["t1"] > model["t0"] for t in tools)


def model_points(trace):
    """(measured duration, output tokens) of model calls not overlapped by a tool of the same agent."""
    out = []
    for a in trace["agents"]:
        tools = [e for e in a["events"] if e["kind"] == "tool"]
        for e in a["events"]:
            if e["kind"] == "model" and e.get("output_tokens") is not None and e["t1"] > e["t0"] \
                    and not _overlapped(e, tools):
                out.append((e["t1"] - e["t0"], e["output_tokens"]))
    return out


def fit_latency_speed(points, seed=0, max_pairs=400_000):
    """Theil-Sen: slope = median pairwise dt/dtokens (seconds per output token) -> v = 1/slope; L = median
    residual. Pairs are sampled when there are many points (deterministic seed)."""
    if len(points) < 20:
        raise ValueError(f"too few model calls to fit latency and speed: {len(points)}")
    d = np.array([p[0] for p in points], float)
    o = np.array([p[1] for p in points], float)
    rng = np.random.default_rng(seed)
    n = len(d)
    i = rng.integers(n, size=max_pairs)
    j = rng.integers(n, size=max_pairs)
    keep = o[i] != o[j]
    slopes = (d[i][keep] - d[j][keep]) / (o[i][keep] - o[j][keep])
    slope = float(np.median(slopes))
    if slope <= 0:
        raise ValueError(f"non-positive Theil-Sen slope {slope}: output tokens do not explain call time")
    lat = float(np.median(d - slope * o))
    return {"L": max(lat, 0.0), "v": 1.0 / slope, "n_calls": n}


def class_medians(traces):
    by = defaultdict(list)
    for tr in traces:
        for a in tr["agents"]:
            for e in a["events"]:
                if e["kind"] == "tool" and e["class"] in NON_TEST and e["t1"] >= e["t0"]:
                    by[e["class"]].append(e["t1"] - e["t0"])
    return {c: st.median(v) for c, v in by.items()}


def h_per_call(traces, med):
    """Median over agents of (non-test tool time at the class medians) / model calls: the compact format's h."""
    vals = []
    for tr in traces:
        for a in tr["agents"]:
            n = sum(e["kind"] == "model" for e in a["events"])
            if n:
                vals.append(sum(med.get(e["class"], 0.0) for e in a["events"]
                                if e["kind"] == "tool" and e["class"] in NON_TEST) / n)
    return st.median(vals) if vals else 0.0


class Params:
    """One parameter set: model L and v (per system), class medians and h."""

    def __init__(self, lv, med, h):
        self.lv, self.med, self.h = lv, med, h

    @classmethod
    def fit(cls, traces_by_system, shared=False):
        fits = {s: fit_latency_speed([p for tr in trs for p in model_points(tr)])
                for s, trs in traces_by_system.items()}
        all_traces = [tr for trs in traces_by_system.values() for tr in trs]
        med = class_medians(all_traces)
        med_c = {s: class_medians(trs) for s, trs in traces_by_system.items()}  # noqa: F841 (reported, not used)
        hs = {s: h_per_call(trs, med) for s, trs in traces_by_system.items()}
        if shared:
            L = st.median(f["L"] for f in fits.values())
            v = st.median(f["v"] for f in fits.values())
            h = st.median(hs.values())
            return cls({s: {"L": L, "v": v} for s in fits}, med, {s: h for s in fits})
        return cls({s: {"L": f["L"], "v": f["v"]} for s, f in fits.items()}, med, hs)

    def as_dict(self):
        return {"model": self.lv, "class_medians": self.med, "h": self.h}


def _duration(e, sysp, params, std, bundle, flags, use_measured=frozenset()):
    measured = max(e["t1"] - e["t0"], 0.0)
    if callable(use_measured):  # diagnostics: a per-event choice
        if use_measured(e):
            return measured
        use_measured = frozenset()
    if e["kind"] == "model":
        return measured if "model" in use_measured else sysp["L"] + (e.get("output_tokens") or 0) / sysp["v"]
    c = e["class"]
    if (c == "test" and "test" in use_measured) or (c in NON_TEST and "other" in use_measured):
        return measured
    if c == "test":
        # no cap at the measured duration: the measured time is exactly what varies with machine and load, and a
        # Codex background call's interval is only its time to yield; the compact format has no measured times either
        if getattr(std, "uses_counts", False):  # executed-count rule, needs the event's parsed output
            v, hows = std.command(bundle, e.get("command") or "", event=e)
            for h in hows:
                flags[h] += 1
        else:
            v, hows = std.command(bundle, e.get("command") or "")
        if v is None:
            flags["test_no_replay"] += 1
            return measured
        flags["test_std"] += 1
        return v
    if c in NON_TEST:
        return params.med.get(c, measured)
    return 0.0  # spawn and wait: set by what they start or wait for


def record_full(trace, params, std, bundle, use_measured=frozenset()):
    """Record time of one session in the full format; also the per-reason flag counts.

    use_measured (diagnostics only): event kinds ("model", "test", "other") that keep their measured durations; with
    all three the schedule replays the measured log, which checks the scheduler against the measured session time."""
    system = trace["run"]["system"]
    sysp = params.lv[system]
    agents = {a["id"]: a for a in trace["agents"]}
    children = defaultdict(list)
    for a in trace["agents"]:
        if a.get("spawned_by"):
            children[a["spawned_by"]].append(a["id"])
    flags = defaultdict(int)
    ends = {}  # event id -> (measured end, new end) of every finished event, for waits and the run end

    def schedule(aid, start):
        evs = sorted(agents[aid]["events"], key=lambda e: (e["t0"], e["t1"]))
        done_t1, done_end = [], []  # measured ends (sorted) and the running max of new ends
        prefix = []
        new_end_of = {}
        last_end = start
        for e in evs:
            k = bisect.bisect_right(done_t1, e["t0"] + 1e-6)
            ns = max(start, prefix[k - 1]) if k else start
            dur = _duration(e, sysp, params, std, bundle, flags, use_measured)
            ne = ns + dur
            if e["kind"] == "tool" and e["class"] == "spawn":
                kids = children.get(e["id"], [])
                kid_ends = []
                for c in kids:
                    c_meas_end = max((x["t1"] for x in agents[c]["events"]), default=e["t0"])
                    c_end = schedule(c, ns)
                    ends[f"agent:{c}"] = (c_meas_end, c_end)
                    if e["t1"] >= c_meas_end - FG_TOL and not e.get("background"):
                        kid_ends.append(c_end)
                ne = max([ne] + kid_ends)
            if e["kind"] == "tool" and e["class"] == "wait":
                waited = [x[1] for x in ends.values() if x[0] <= e["t1"] + FG_TOL]
                ne = max([ne] + waited)
            new_end_of[e["id"]] = ne
            ends[e["id"]] = (e["t1"], ne)
            pos = bisect.bisect_right(done_t1, e["t1"])
            done_t1.insert(pos, e["t1"])
            done_end.insert(pos, ne)
            prefix = list(np.maximum.accumulate(done_end)) if done_end else []
            last_end = max(last_end, ne)
        return last_end

    total = schedule("main", 0.0)
    total = max([total] + [x[1] for x in ends.values()])
    return total, dict(flags)


def compact_from_full(trace):
    """The compact format of a full-format trace."""
    out = {"schema": "sos-trace/compact-1", "harness": trace.get("harness"), "run": trace["run"], "agents": []}
    by_id = {a["id"]: a for a in trace["agents"]}
    for a in trace["agents"]:
        ev = a["events"]
        models = [e for e in ev if e["kind"] == "model"]
        rec = {"id": a["id"], "parent": a.get("parent"), "model_calls": len(models),
               "output_tokens": sum(e.get("output_tokens") or 0 for e in models),
               "test_commands": []}
        pm_own = sorted(models, key=lambda e: e["t0"])
        for e in ev:
            if not (e["kind"] == "tool" and e["class"] == "test"):
                continue
            if not e.get("background"):
                # a test's executed count travels with it (an object only when the output showed one)
                rec["test_commands"].append({"command": e.get("command") or "", "out_tests": e["out_tests"]}
                                            if e.get("out_tests") else e.get("command") or "")
                continue
            # a background test is like a subagent: it starts after one turn and the agent sees its result at a
            # later turn (the first model call that starts after the process ended); null if never waited on
            later = [k for k, m in enumerate(pm_own, 1) if m["t0"] >= e["t1"] - FG_TOL]
            bg = {"command": e.get("command") or "", "start_turn": sum(m["t1"] <= e["t0"] + 1e-6 for m in pm_own),
                  "return_turn": later[0] if later else None}
            if e.get("out_tests"):
                bg["out_tests"] = e["out_tests"]
            rec["test_commands"].append(bg)
        if a.get("parent"):
            parent = by_id[a["parent"]]
            pm = sorted((e for e in parent["events"] if e["kind"] == "model"), key=lambda e: e["t0"])
            sp = next(e for e in parent["events"] if e["id"] == a["spawned_by"])
            c_end = max((e["t1"] for e in ev), default=sp["t0"])
            rec["start_turn"] = sum(m["t1"] <= sp["t0"] + 1e-6 for m in pm)
            later = [k for k, m in enumerate(pm, 1) if m["t0"] >= c_end - FG_TOL]
            waited = sp["t1"] >= c_end - FG_TOL and not sp.get("background")
            rec["return_turn"] = (later[0] if later else len(pm) + 1) if waited else None
        out["agents"].append(rec)
    return out


def record_compact(comp, params, std, bundle):
    system = comp["run"]["system"]
    sysp, h = params.lv[system], params.h[system]
    flags = defaultdict(int)
    by_parent = defaultdict(list)
    for a in comp["agents"]:
        if a.get("parent"):
            by_parent[a["parent"]].append(a)

    def test_std(c):
        if isinstance(c, dict):  # a test with its executed count or a background test
            v, _ = (std.command(bundle, c["command"], event=c) if getattr(std, "uses_counts", False)
                    else std.command(bundle, c["command"]))
            if v is None:
                flags["test_no_replay"] += 1
            return v or 0.0
        v, _ = std.command(bundle, c)
        if v is None:
            flags["test_no_replay"] += 1
        return v or 0.0

    for a in comp["agents"]:  # background tests take part like subagents (start_turn .. return_turn)
        for i, c in enumerate(a["test_commands"]):
            if isinstance(c, dict) and "start_turn" in c:
                by_parent[a["id"]].append({"id": f"{a['id']}:bgtest{i}", "bg_test": c,
                                           "start_turn": c["start_turn"], "return_turn": c["return_turn"]})

    def own(a):
        tests = 0.0
        for c in a["test_commands"]:
            if isinstance(c, dict) and "start_turn" in c:  # background: runs beside the turns (total())
                continue
            tests += test_std(c)
        return a["model_calls"] * (sysp["L"] + h) + a["output_tokens"] / sysp["v"] + tests

    def total(a):
        if "bg_test" in a:
            return test_std(a["bg_test"])
        kids = by_parent.get(a["id"], [])
        n = max(a["model_calls"], 1)
        p = own(a) / n
        t = 0.0
        kid_end = {}
        for k in range(1, n + 1):
            blockers = [kid_end[c["id"]] for c in kids if c.get("return_turn") == k and c["id"] in kid_end]
            t = max([t] + blockers) + p
            for c in kids:
                if c.get("start_turn") == k or (k == 1 and (c.get("start_turn") or 0) < 1):
                    kid_end[c["id"]] = t + total(c)
        late = [kid_end[c["id"]] for c in kids if c["id"] in kid_end and (c.get("return_turn") is None
                                                                          or c["return_turn"] > n)]
        return max([t] + late)

    main = next(a for a in comp["agents"] if a["id"] == "main")
    return total(main), dict(flags)


def record_spawn(worker_times, merge_s, full_suite_std):
    return max(worker_times) + (merge_s or 0.0) + full_suite_std
