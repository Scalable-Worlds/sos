"""check_traces.py (converter invariants) on hand-built traces."""
from sos.record import check_traces as ct
testout = ct.testdur.testout


def m(i, t0, t1):
    return {"id": f"m{i}", "kind": "model", "t0": t0, "t1": t1, "output_tokens": 10}


def tcall(i, t0, t1, by, cmd, out=None, **kw):
    e = {"id": f"t{i}", "kind": "tool", "class": "test", "t0": t0, "t1": t1, "issued_by": by, "command": cmd,
         "background": False, **kw}
    if out is not None:
        e["out_tests"] = testout.parse(out)
    return e


def run(agents):
    return {"agents": agents}


def check(tr):
    from collections import defaultdict
    ex = defaultdict(list)
    return ct.check_trace(tr, "black-5", None, ex)


def test_clean_trace_has_no_violations():
    tr = run([{"id": "main", "events": [m(0, 0, 1), tcall(0, 1, 5, "m0", "pytest tests -q", "3 passed in 1s")]}])
    assert check(tr) == {}


def test_duplicated_summary_is_caught():
    tr = run([{"id": "main", "events": [m(0, 0, 1),
                                        tcall(0, 1, 5, "m0", "pytest tests -q", "3 passed in 1s\n3 passed in 1s")]}])
    assert check(tr)["1 more summaries than invocations"] == 1


def test_collect_only_expects_no_summary():
    tr = run([{"id": "main", "events": [m(0, 0, 1), tcall(0, 1, 5, "m0", "pytest tests --collect-only -q && pytest tests",
                                                         "3 passed in 1s")]}])
    assert check(tr) == {}


def test_time_and_link_violations():
    tr = run([{"id": "main", "events": [m(0, 0, 1), tcall(0, 5, 4, "m9", "pytest tests", "1 passed in 1s"),
                                        {"id": "s", "kind": "tool", "class": "spawn", "t0": 10, "t1": 20,
                                         "issued_by": "m0", "background": False, "child": "c"}]},
              {"id": "c", "parent": "main", "spawned_by": "s", "events": [m(1, 8, 9), m(2, 9, 25)]}])
    v = check(tr)
    assert v["3 end before start"] == 1 and v["4 tool without its model call"] == 1
    assert v["3 subagent starts before its spawn"] == 1 and v["3 waited subagent ends after its return"] == 1


def test_shell_loop_is_reported_apart():
    tr = run([{"id": "main", "events": [m(0, 0, 1), tcall(0, 1, 5, "m0", "for t in a b; do pytest tests/$t.py -q; done",
                                                          "1 passed in 1s\n2 passed in 1s")]}])
    v = check(tr)
    assert v["1 more summaries: shell loop (expected)"] == 1 and "1 more summaries than invocations" not in v
