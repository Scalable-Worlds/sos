"""tests timed by the number of tests actually executed (testout.py, testdur.CountedStandard)."""
import importlib
from pathlib import Path as _P
import json

import pytest

def module(name):
    return importlib.import_module(f"sos.record.{name}")


testout = module("testout")
td = module("testdur")


def tables_of(d):
    """The tables a test wrote into d (one <task>.json each), as CountedStandard takes them."""
    return {f.stem: json.loads(f.read_text()) for f in _P(d).glob("*.json")}


@pytest.fixture
def counted(tmp_path):
    table = {"schema": "sos-std-tests/1", "bundle": "black-5", "version": 1, "repos": {"black": {
        "overhead_s": 2.0, "n_tests": 100, "total_s": 50.0, "mean_s": 0.5,
        "files": {"tests/test_a.py": {"n": 10, "total_s": 10.0, "mean_s": 1.0,
                                      "tests": [f"TestA::test_foo_{i}" for i in range(4)] +
                                               [f"test_bar[{i}]" for i in range(6)]},
                  "tests/test_b.py": {"n": 90, "total_s": 40.0, "mean_s": 40 / 90,
                                      "tests": [f"test_b{i}" for i in range(90)]},
                  "tests/sub/test_c.py": {"n": 1, "total_s": 0.1, "mean_s": 0.1, "tests": ["test_c"]}}}}}
    (tmp_path / "black-5.json").write_text(json.dumps(table))
    return td.CountedStandard(tables_of(tmp_path))


CMD = "cd /work/repos/black && /opt/venvs/black/bin/python -m pytest "


def test_parse_counts_executed_tests_only():
    p = testout.parse("..F [ 40%]\n=== 1 failed, 30 passed, 3 deselected, 2 xfailed, 1 warning in 2.1s ===")
    assert p["summaries"][0]["executed"] == 33 and p["progress"] == 40


def test_collection_error_counts_no_tests():
    p = testout.parse("ERROR collecting tests/test_a.py\n!!! Interrupted: 1 error during collection !!!\n"
                      "=== 1 error in 0.5s ===")
    assert p["summaries"][0] == {"executed": 0, "counts": {"error": 1}, "interrupted": True}


def test_pretty_block_and_no_tests_ran():
    assert testout.parse("Results (5.0s):\n     12 passed\n      2 failed\n")["summaries"][0]["executed"] == 14
    assert testout.parse("Results (0.03s):\n        no tests ran\n")["summaries"][0]["executed"] == 0


def test_redirect_targets():
    assert testout.redirects("pytest tests > /tmp/a.log 2>&1 | tee -a /tmp/b.log") == ["/tmp/a.log", "/tmp/b.log"]
    assert testout.redirects("pytest tests 2>/dev/null") == []


def test_resolve_borrows_summary_from_a_later_read_of_the_log():
    evs = [{"id": "t", "kind": "tool", "class": "test", "t0": 1, "command": "pytest tests > /tmp/x.log",
            "writes": ["/tmp/x.log"]},
           {"id": "s", "kind": "tool", "class": "shell", "t0": 5, "command": "tail -3 /tmp/x.log",
            "out_tests": testout.parse("=== 4 passed in 1s ===")}]
    assert testout.resolve(evs) == 1 and evs[0]["out_tests_from"] == "s"
    assert evs[0]["out_tests"]["summaries"][0]["executed"] == 4


def test_selection_parses_paths_node_ids_and_ignores():
    assert td._selection("python -m pytest tests/test_a.py::T::f 'tests/sub' -k x --ignore tests/sub/x -q") == (
        ["tests/test_a.py", "tests/sub"], ["tests/sub/x"])
    assert td._selection("python -m pytest tests --ignore=tests/test_b.py -x") == (["tests"], ["tests/test_b.py"])


def test_counted_overhead_plus_executed_times_selected_mean(counted):
    e = {"out_tests": testout.parse("=== 3 passed in 1s ===")}
    v, hows = counted.command("black-5", CMD + "tests/test_a.py -k foo", event=e)
    assert v == pytest.approx(2.0 + 3 * 1.0) and hows == ["test_counted"]
    # a whole-suite run, stopped by -x after 20 tests: the repo mean over the selected (all) files
    e = {"out_tests": testout.parse("!!! stopping after 1 failures !!!\n=== 1 failed, 19 passed in 3s ===")}
    v, _ = counted.command("black-5", CMD + "tests -x", event=e)
    assert v == pytest.approx(2.0 + 20 * (50.1 / 101))


def test_collection_error_is_overhead_only(counted):
    e = {"out_tests": testout.parse("Interrupted: 1 error during collection\n=== 1 error in 0.4s ===")}
    v, _ = counted.command("black-5", CMD + "tests/test_b.py", event=e)
    assert v == pytest.approx(2.0)


def test_without_a_summary_a_run_that_cannot_stop_early_ran_what_it_selected(counted):
    """Output cut by head/grep, no -x: the executed count is the selection: node ids, -k, --deselect."""
    v, hows = counted.command("black-5", CMD + "tests/test_b.py | grep FAIL", event={})
    assert v == pytest.approx(2.0 + 90 * (40 / 90)) and hows == ["selected"]
    v, _ = counted.command("black-5", CMD + "tests/test_a.py -k 'foo and not foo_3' | tail", event={})
    assert v == pytest.approx(2.0 + 3 * 1.0)
    v, _ = counted.command("black-5", CMD + "tests/test_a.py::test_bar tests/test_a.py::TestA::test_foo_0 | tail -2", event={})
    assert v == pytest.approx(2.0 + 7 * 1.0)
    v, _ = counted.command("black-5", CMD + "tests --deselect tests/test_b.py | tail", event={})
    assert v == pytest.approx(2.0 + 11 * (50.1 / 101))


def test_full_suite(counted):
    assert counted.full_suite("black-5", ["black"]) == pytest.approx(52.0)


def test_subtests_are_not_tests():
    p = testout.parse("=== 2 failed, 40 passed, 25000 subtests passed in 9s ===")
    assert p["summaries"][0]["executed"] == 42


def test_collect_only_is_overhead_only(counted):
    e = {"out_tests": testout.parse("=== 100 tests collected in 0.5s ===")}
    v, hows = counted.command("black-5", CMD + "tests --collect-only -q", event=e)
    assert v == pytest.approx(2.0) and hows == ["test_collect_only"]


def test_implausible_summary_is_ignored(counted):
    """A summary counting more tests than the invocation selects belongs to another run shown in the same output."""
    e = {"out_tests": testout.parse("=== 5000 passed in 9s ===")}
    v, hows = counted.command("black-5", "cat /tmp/other.log | tail -3; " + CMD + "tests/test_a.py -k bar", event=e)
    assert v == pytest.approx(2.0 + 6 * 1.0) and hows == ["summary_implausible", "selected"]


@pytest.mark.parametrize("seg,early", [("pytest t -x", True), ("pytest t -xvs", True), ("pytest t -rxs", False),
                                       ("pytest t --maxfail 2", True), ("pytest t --maxfail=1", True),
                                       ("pytest t --sw", True), ("pytest t -q -v", False)])
def test_early_stop_flags(seg, early):
    assert td.parse_invocation(seg)["early_stop"] is early


def test_keyword_expression():
    kw = ["tests", "test_a.py", "TestFoo", "test_x[1]"]
    assert td.keyword_match("foo and not bar", kw) and not td.keyword_match("(baz or x[1]) and not foo", kw)


@pytest.mark.parametrize("seg,ok", [
    ("rg pytest", False), ("pgrep -af pytest", False), ("timeout 600 /opt/venvs/black/bin/python -m pytest tests", True),
    ("SKIP_INTEGRATION=1 /opt/venvs/sqlglot/bin/python -m pytest tests", True), ("pytest -q", True),
    ("python3 -c 'import pytest'", False), ("$P -m pytest tests/test_a.py -q", True), ("${PY} -m pytest -x", True)])
def test_is_pytest_run(seg, ok):
    assert td.is_pytest_run(seg) is ok


def test_a_command_that_only_names_pytest_costs_nothing(counted):
    e = {"out_tests": testout.parse("=== 5000 passed in 9s ===")}
    assert counted.command("black-5", "ps -eo pid,cmd | rg pytest; tail -c 100 /tmp/x.log", event=e) == (0.0, ["not_a_test_run"])


def test_timeout_with_options_is_a_wrapper():
    assert td.is_pytest_run("timeout -s TERM 25 /opt/venvs/pydantic/bin/python -m pytest tests")
    assert td.is_pytest_run("timeout --signal=KILL -k 5 60 pytest tests -q")


def test_collection_error_far_above_the_summary_counts_no_tests():
    """Recorder check case 14: module-level skip + collection errors; a long error list sits between the
    "Interrupted" line and the summary. Truth: 0 tests ran."""
    text = ("ERROR collecting tests/test_x.py\n" + "E   ImportError: boom\n" * 60 +
            "!!!!!!!!!!!!!!!!!!! Interrupted: 2 errors during collection !!!!!!!!!!!!!!!!!!!\n" +
            "short test summary info\n" + "ERROR tests/test_x.py - ImportError: boom\n" * 30 +
            "1 skipped, 2 errors in 3.21s\n")
    p = testout.parse(text)
    assert p["summaries"][0]["interrupted"] and testout.executed(p["summaries"][0]) == 0


@pytest.mark.parametrize("cmd,early", [
    ("pytest tests/test_b.py | head -40", True), ("pytest tests/test_b.py 2>&1 | sed -n '1,40p;40q'", True),
    ("pytest tests/test_b.py | grep -m 3 FAIL", True), ("pytest tests/test_b.py | less", True),
    ("pytest tests/test_b.py | tail -5", False), ("pytest tests/test_b.py | grep FAIL", False),
    ("pytest tests/test_b.py > /tmp/x.log; head /tmp/x.log", False)])
def test_early_consumer(cmd, early):
    seg = "pytest tests/test_b.py"
    assert td.early_consumer(cmd, seg) is early


def test_visible_results_in_verbose_mode():
    text = ("tests/test_a.py::test_x PASSED [ 10%]\ntests/test_a.py::test_y FAILED [ 20%]\n"
            "tests/test_a.py::TestC::test_z[1] SKIPPED (why) [ 30%]\nsome other line\n")
    assert testout.visible_results(text) == 3


def test_collect_only_segment_takes_no_summary(counted):
    """A chained command: --collect-only prints no summary line, so the one summary belongs to the run that tests
    (consistency check, the full suite had been given a 6-test summary)."""
    e = {"out_tests": testout.parse("100 tests collected in 0.4s\n=== 1 failed, 100 passed in 9.0s ===")}
    v, hows = counted.command("black-5", CMD + "tests --collect-only -q && /opt/venvs/black/bin/python -m pytest tests -q",
                              event=e)
    assert hows == ["test_collect_only", "test_counted"]
    assert v == pytest.approx(2.0 + 2.0 + 101 * (50.1 / 101))


def _ev(i, t0, cmd, cls="shell", out=None, writes=None):
    e = {"id": f"e{i}", "kind": "tool", "class": cls, "t0": t0, "command": cmd}
    if writes:
        e["writes"] = writes
    if out:
        e["out_tests"] = testout.parse(out)
    return e


def test_borrow_only_from_a_read_of_this_calls_own_file():
    """a later run writing the same log name makes a later read not this call's (agents reuse names)."""
    evs = [_ev(0, 1, "pytest tests > /tmp/x.log", "test", writes=["/tmp/x.log"]),
           _ev(1, 5, "pytest tests/test_a.py -k foo > /tmp/x.log", "test", writes=["/tmp/x.log"]),
           _ev(2, 9, "tail -3 /tmp/x.log", out="=== 2 passed in 1s ===")]
    testout.resolve(evs)
    assert "out_tests_from" not in evs[0]  # the read shows the second run's summary
    assert evs[1]["out_tests_from"] == "e2"


def test_a_reader_that_writes_the_path_is_another_run():
    evs = [_ev(0, 1, "pytest tests > /tmp/x.log", "test", writes=["/tmp/x.log"]),
           _ev(1, 5, "pytest tests/test_a.py > /tmp/x.log; tail -3 /tmp/x.log", "test", out="=== 2 passed in 1s ===",
               writes=["/tmp/x.log"])]
    testout.resolve(evs)
    assert "out_tests_from" not in evs[0]


def test_borrow_still_works_without_a_rewrite():
    evs = [_ev(0, 1, "pytest tests > /tmp/x.log", "test", writes=["/tmp/x.log"]),
           _ev(1, 3, "grep -c . /tmp/other.log", writes=["/tmp/y"]),
           _ev(2, 9, "tail -3 /tmp/x.log", out="=== 40 passed in 1s ===")]
    testout.resolve(evs)
    assert evs[0]["out_tests_from"] == "e2"


def test_early_stop_without_a_summary_is_the_selected_count_marked_undetermined(counted):
    """The rule: no progress estimate; -x (or -m) without a summary is priced by the selection, flagged."""
    v, hows = counted.command("black-5", CMD + "tests/test_b.py -x", event={"out_tests": {"summaries": [], "progress": 50}})
    assert v == pytest.approx(2.0 + 90 * (40 / 90)) and hows == ["undetermined"]


def test_early_exit_reader_is_the_selected_count_with_its_own_source(counted):
    """| head straight after pytest, no summary: the selected count (visible_results is removed), source marked."""
    e = {"out_tests": testout.parse("tests/test_b.py ..F.....F. [ 11%]")}
    v, hows = counted.command("black-5", CMD + "tests/test_b.py | head -2", event=e)
    assert v == pytest.approx(2.0 + 90 * (40 / 90)) and hows == ["selected_early_reader"]
    e = {"out_tests": testout.parse("..... [100%]\n5 passed in 0.1s")}
    assert counted.command("black-5", CMD + "tests/test_b.py | head -50", event=e)[1] == ["test_counted"]


def test_xdist_uses_the_measured_factor_and_its_own_overhead(tmp_path):
    """xdist: parallel overhead + single-process test part x factor; no division by workers; no factor -> missing (None)."""
    table = {"schema": "sos-std-tests/1", "bundle": "black-5", "version": 1, "repos": {"black": {
        "overhead_s": 2.0, "n_tests": 10, "total_s": 10.0, "mean_s": 1.0,
        "xdist": {"8": {"overhead_s": 6.0, "factor": 1.5}},
        "files": {"tests/test_a.py": {"n": 10, "total_s": 10.0, "mean_s": 1.0, "tests": [f"t{i}" for i in range(10)]}}}}}
    (tmp_path / "black-5.json").write_text(json.dumps(table))
    std = td.CountedStandard(tables_of(tmp_path))
    e = {"out_tests": testout.parse("=== 8 passed in 1s ===")}
    v, hows = std.command("black-5", CMD + "tests/test_a.py -n 8", event=e)
    assert v == pytest.approx(6.0 + 8 * 1.0 * 1.5) and sorted(hows) == ["test_counted", "xdist_factor_measured"]
    v, hows = std.command("black-5", CMD + "tests/test_a.py -n auto", event=e)
    assert v is None and hows == ["xdist_factor_missing"]


def test_unmeasured_n_values_borrow_the_nearest_measured_factor(tmp_path):
    """-n 2 and 3 use the -n 4 factor, -n 6 and 16 the -n 8 factor, marked approximate; others stay missing."""
    table = {"schema": "sos-std-tests/1", "bundle": "black-5", "version": 1, "repos": {"black": {
        "overhead_s": 2.0, "n_tests": 10, "total_s": 10.0, "mean_s": 1.0,
        "xdist": {"4": {"overhead_s": 4.0, "factor": 1.2}, "8": {"overhead_s": 6.0, "factor": 1.5}},
        "files": {"tests/test_a.py": {"n": 10, "total_s": 10.0, "mean_s": 1.0, "tests": [f"t{i}" for i in range(10)]}}}}}
    (tmp_path / "black-5.json").write_text(json.dumps(table))
    std = td.CountedStandard(tables_of(tmp_path))
    e = {"out_tests": testout.parse("=== 10 passed in 1s ===")}
    for n, (ov, f, src) in {"2": (4.0, 1.2, "approx_from_4"), "3": (4.0, 1.2, "approx_from_4"),
                            "6": (6.0, 1.5, "approx_from_8"), "16": (6.0, 1.5, "approx_from_8"),
                            "4": (4.0, 1.2, "measured")}.items():
        v, hows = std.command("black-5", CMD + f"tests/test_a.py -n {n}", event=e)
        assert v == pytest.approx(ov + 10 * f) and f"xdist_factor_{src}" in hows
    assert std.command("black-5", CMD + "tests/test_a.py -n 5", event=e) == (None, ["xdist_factor_missing"])


def test_a_read_of_several_logs_lends_no_summary():
    """Sol 4x8 Free: `tail -8 sqlglot.log; tail -9 pydantic.log` showed pydantic's summary last; the sqlglot run must
    not take it (2026-12-08)."""
    evs = [_ev(0, 0.0, "pytest tests > /tmp/sq.log 2>&1", "test", writes=["/tmp/sq.log"]),
           _ev(1, 1.0, "pytest tests > /tmp/py.log 2>&1", "test", writes=["/tmp/py.log"]),
           _ev(2, 50.0, "tail -8 /tmp/sq.log; tail -9 /tmp/py.log",
               out="=== 1643 passed in 90s ===\n=== 11224 passed in 80s ==="),
           _ev(3, 60.0, "tail -3 /tmp/sq.log", out="=== 1643 passed in 90s ===")]
    testout.resolve(evs)
    assert evs[0]["out_tests_from"] == "e3" and evs[0]["out_tests"]["summaries"][0]["executed"] == 1643
    assert "out_tests" not in evs[1]
