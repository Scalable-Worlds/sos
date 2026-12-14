"""record_time.py on hand-built traces whose record times can be worked out by hand."""
import importlib

import pytest

def module(name):
    return importlib.import_module(f"sos.record.{name}")


rt = module("record_time")


class FakeStd:
    """Every test command takes 10 s at standard; a full suite 50 s."""

    def command(self, bundle, command, measured=None):
        v = 10.0
        return (min(v, measured) if measured is not None else v), ["class"]

    def full_suite(self, bundle, repos):
        return 50.0


def params(L=2.0, v=50.0, med=None, h=1.0):
    return rt.Params({"opus": {"L": L, "v": v}}, med or {"read": 0.5, "edit": 0.3, "shell": 1.0, "other": 0.2},
                     {"opus": h})


def model(i, t0, t1, out):
    return {"id": f"m{i}", "kind": "model", "t0": t0, "t1": t1, "output_tokens": out, "input_tokens": 1000}


def tool(i, cls, t0, t1, by, **kw):
    return dict({"id": f"t{i}", "kind": "tool", "class": cls, "t0": t0, "t1": t1, "issued_by": by,
                 "command": "pytest tests -q" if cls == "test" else ("ls" if cls == "shell" else None),
                 "background": False}, **kw)


def trace(agents):
    return {"schema": "sos-trace/full-1", "harness": "claude-code",
            "run": {"system": "opus", "bundle": "black-5", "cond": "B", "split": None, "rep": 1, "worker": None},
            "agents": agents}


def test_sequential_events_add_up():
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 9, 100), tool(0, "read", 9, 10, "m0"), model(1, 10, 30, 400), tool(1, "test", 30, 80, "m1"),
        model(2, 80, 90, 50)]}])
    total, flags = rt.record_full(tr, params(), FakeStd(), "black-5")
    # models: (2 + 100/50) + (2 + 400/50) + (2 + 50/50) = 4 + 10 + 3; read 0.5; test 10
    assert total == pytest.approx(17 + 0.5 + 10)
    assert flags == {"test_std": 1}


def test_parallel_tools_of_one_turn_take_the_slower():
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 5, 100), tool(0, "test", 5, 40, "m0"), tool(1, "shell", 5.5, 7, "m0"), model(1, 40, 45, 100)]}])
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5")
    assert total == pytest.approx(4 + max(10, 1.0) + 4)


def test_foreground_subagent_blocks_the_parent():
    tr = trace([
        {"id": "main", "parent": None, "spawned_by": None, "events": [
            model(0, 0, 5, 100), tool(0, "spawn", 5, 100, "m0", child="a1"), model(1, 100, 110, 100)]},
        {"id": "a1", "parent": "main", "spawned_by": "t0", "events": [
            model(10, 6, 30, 500), tool(10, "test", 30, 90, "m10"), model(11, 90, 99, 100)]}])
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5")
    child = (2 + 10) + 10 + (2 + 2)
    assert total == pytest.approx(4 + child + 4)


def test_background_test_does_not_block_but_ends_the_run():
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 5, 100), tool(0, "test", 5, 300, "m0", background=True), model(1, 6, 9, 50)]}])
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5")
    # the second model call does not wait for the test (it started before the test ended)
    assert total == pytest.approx(4 + 10)


def test_compact_blocks_parent_from_start_to_return_turn():
    comp = {"schema": "sos-trace/compact-1", "run": {"system": "opus"}, "agents": [
        {"id": "main", "parent": None, "model_calls": 4, "output_tokens": 400, "test_commands": []},
        {"id": "a1", "parent": "main", "model_calls": 2, "output_tokens": 1000, "test_commands": ["pytest -q"],
         "start_turn": 1, "return_turn": 3}]}
    total, _ = rt.record_compact(comp, params(L=2.0, v=50.0, h=1.0), FakeStd(), "black-5")
    p = (4 * 3 + 400 / 50) / 4            # parent time per turn: 5
    child = 2 * 3 + 1000 / 50 + 10        # 36
    assert total == pytest.approx(max(2 * p, p + child) + 2 * p)


def test_compact_from_full_turns():
    tr = trace([
        {"id": "main", "parent": None, "spawned_by": None, "events": [
            model(0, 0, 5, 100), tool(0, "spawn", 5, 100, "m0", child="a1"), model(1, 100, 110, 100)]},
        {"id": "a1", "parent": "main", "spawned_by": "t0", "events": [model(10, 6, 30, 500)]}])
    comp = rt.compact_from_full(tr)
    a1 = next(a for a in comp["agents"] if a["id"] == "a1")
    assert (a1["start_turn"], a1["return_turn"], a1["model_calls"], a1["output_tokens"]) == (1, 2, 1, 500)


def test_fit_recovers_latency_and_speed():
    pts = [(1.5 + o / 40.0, o) for o in range(10, 2000, 37)]
    f = rt.fit_latency_speed(pts)
    assert f["L"] == pytest.approx(1.5, abs=1e-6) and f["v"] == pytest.approx(40.0, rel=1e-6)


def test_spawn_is_slowest_worker_plus_merge_plus_full_suite():
    assert rt.record_spawn([100, 250, 180], 3.0, 50.0) == 303.0


def test_tests_are_never_capped_by_measured_time():
    """Codex yields after yield_time_ms: the call's interval is not the test's run time, so no cap applies."""
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 5, 100), tool(0, "test", 5, 6, "m0", background=True)]}])
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5")
    assert total == pytest.approx(4 + 10)  # the standard 10 s, not the 1 s yield
    tr["agents"][0]["events"][1]["background"] = False
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5")
    assert total == pytest.approx(4 + 10)  # no cap in the foreground either: the measured time varies by environment


def test_compact_background_test_overlaps_like_a_subagent():
    """A background test started after turn 1 and read at turn 3 overlaps turns 2..3 instead of adding after them."""
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 5, 100), tool(0, "test", 5, 40, "m0", background=True),
        model(1, 6, 10, 100), model(2, 10, 14, 100), model(3, 41, 45, 100)]}])
    comp = rt.compact_from_full(tr)
    assert comp["agents"][0]["test_commands"] == [{"command": "pytest tests -q", "start_turn": 1, "return_turn": 4}]
    total, _ = rt.record_compact(comp, params(L=2.0, v=50.0, h=0.0), FakeStd(), "black-5")
    p = 4.0                                   # (4 * 2 + 400 / 50) / 4 per turn
    assert total == pytest.approx(max(3 * p, p + 10) + p)   # turn 4 waits for the 10 s test that began after turn 1


def test_all_measured_replays_the_measured_log():
    """With every duration measured, the schedule reproduces the measured session (diagnostic mode)."""
    tr = trace([{"id": "main", "parent": None, "spawned_by": None, "events": [
        model(0, 0, 9, 100), tool(0, "read", 9, 10, "m0"), model(1, 10, 30, 400), tool(1, "test", 30, 80, "m1"),
        tool(2, "shell", 30.5, 31, "m1"), model(2, 80, 90, 50)]}])
    total, _ = rt.record_full(tr, params(), FakeStd(), "black-5", use_measured={"model", "test", "other"})
    assert total == pytest.approx(90)
