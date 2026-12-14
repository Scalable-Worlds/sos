"""sos/run.py: agent settings per condition, credentials, the Harbor version gate, the parameter file, the stop
rules, and whole runs against a fake Harbor (invalid attempts retried, a failed network check stopping the run, the
after-run rule, host grading of the saved trees)."""
import json
import stat
from pathlib import Path

import pytest

from tests.conftest import final_tgz
from sos import harness, network, run, validity

MODEL = "gpt-6-luna"


def codex_trial(root, name="t", exc=None, threads=1, version=harness.CODEX_VERSION, model=MODEL, stream_extra="",
                cost=0.02, final=True, fixed=(("pydantic", 0),)):
    """A Harbor trial folder; final: its verifier/final.tgz (the test task's tree with `fixed` items fixed)."""
    t = Path(root) / name
    (t / "agent" / "sessions" / "2026" / "12" / "09").mkdir(parents=True)
    for i in range(threads):
        rows = [{"type": "session_meta", "payload": {"cli_version": version}},
                {"type": "turn_context", "payload": {"model": model, "effort": None}}]
        (t / "agent" / "sessions" / "2026" / "12" / "09" / f"rollout-{i}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n")
    (t / "agent" / "codex.txt").write_text('{"type":"turn.completed"}\n' + stream_extra)
    r = {"agent_result": {"cost_usd": cost, "n_output_tokens": 10}, "verifier_result": {"rewards": {"quality": 1.0}},
         "exception_info": {"exception_type": exc, "exception_message": "m"} if exc else None}
    (t / "result.json").write_text(json.dumps(r))
    if final:
        final_tgz(t / "verifier" / "final.tgz", {"pydantic": 2}, set(fixed))
    return t


# ---- settings -------------------------------------------------------------------------------------------------------

def test_claude_settings_per_condition(tmp_path):
    solo = run.agent_args("claude-code", "claude-haiku-5-5", False, tmp_path)
    free = run.agent_args("claude-code", "claude-haiku-5-5", True, tmp_path)
    assert f"disallowed_tools={harness.CLAUDE_DENY_NOSUB}" in solo and f"disallowed_tools={harness.CLAUDE_DENY}" in free
    assert all(f"{k}={v}" in solo for k, v in harness.CLAUDE_BASE_ENV.items())
    # Free: subagents on the main model and waited for, as in the paper's runs
    assert "CLAUDE_CODE_SUBAGENT_MODEL=claude-haiku-5-5" in free and "CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1" in free
    assert not any(x.startswith("CLAUDE_CODE_SUBAGENT_MODEL") for x in solo)


def test_codex_settings_write_the_config(tmp_path):
    solo = run.agent_args("codex", MODEL, False, tmp_path)
    free = run.agent_args("codex", MODEL, True, tmp_path)
    s, f = (tmp_path / "codex_nosubagents.toml").read_text(), (tmp_path / "codex_subagents.toml").read_text()
    assert s == harness.codex_config(False) and "multi_agent = false" in s and "[agents]\nenabled = false" in s
    assert f == harness.codex_config(True) and 'multi_agent_mode_hint_text = ""' in f and "multi_agent = false" not in f
    assert 'web_search = "disabled"' in s and 'web_search = "disabled"' in f
    assert solo[1].endswith("codex_nosubagents.toml") and free[1].endswith("codex_subagents.toml")


def test_credentials(tmp_path, monkeypatch):
    for k in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    a = type("A", (), {"agent": "codex", "codex_auth": None, "claude_token_file": None})()
    with pytest.raises(SystemExit, match="OPENAI_API_KEY"):
        run.credentials(a)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert run.credentials(a) == ({}, "api.openai.com")
    (tmp_path / "auth.json").write_text("{}")
    a.codex_auth = str(tmp_path / "auth.json")
    env, host = run.credentials(a)
    assert host == "chatgpt.com" and env["CODEX_AUTH_JSON_PATH"].endswith("auth.json")
    c = type("A", (), {"agent": "claude-code", "codex_auth": None, "claude_token_file": None})()
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        run.credentials(c)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    assert run.credentials(c) == ({"CLAUDE_FORCE_OAUTH": "1"}, "api.anthropic.com")


def test_version_gate(tmp_path):
    exe = tmp_path / "harbor"
    exe.write_text("#!/bin/sh\necho 0.24.0\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    with pytest.raises(SystemExit, match="older than 0.28.0, the version pyproject.toml pins"):
        run.check_harbor_version(str(exe))
    exe.write_text("#!/bin/sh\necho 0.28.0\n")
    assert run.check_harbor_version(str(exe)) == (0, 28, 0)


def test_harbor_command_line(tmp_path):
    cmd = run.harbor_cmd("harbor", tmp_path / "t", "openai/gpt-6-luna", tmp_path / "jobs", "t-free-r1",
                         ["--ak", "config=/x.toml"])
    assert cmd[:5] == ["harbor", "run", "-y", "-p", str(tmp_path / "t")]
    assert cmd[cmd.index("-m") + 1] == "openai/gpt-6-luna" and cmd[cmd.index("--job-name") + 1] == "t-free-r1"
    assert cmd[-2:] == ["--ak", "config=/x.toml"] and cmd[cmd.index("-k") + 1] == "1"


# ---- parameters -----------------------------------------------------------------------------------------------------

def test_params_hold_the_eight_systems_of_the_paper():
    d = json.loads(run.PARAMS.read_text())
    assert sorted(d["model"]) == sorted(["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "gpt-6.2-sol",
                                         "gpt-6-astra", "gpt-6-luna", "gpt-6.1-terra", "qwen3.8-flash"])
    assert d["model"]["gpt-6-luna"] == {"L": pytest.approx(0.99, abs=0.005), "v": pytest.approx(55.6, abs=0.05)}
    src, p = run.load_params(str(run.PARAMS), "gpt-6-luna")
    assert src == str(run.PARAMS) and p.lv["gpt-6-luna"] == d["model"]["gpt-6-luna"]


def test_params_without_the_system_or_fields_fail_before_any_run(tmp_path):
    with pytest.raises(SystemExit, match="no entry for system 'my-model'.*--params fit"):
        run.load_params(str(run.PARAMS), "my-model")
    bad = tmp_path / "p.json"
    bad.write_text(json.dumps({"model": {"x": {"L": 1, "v": 2}}}))
    with pytest.raises(SystemExit, match="missing"):
        run.load_params(str(bad), "x")
    assert run.load_params("fit", "anything") == ("fit", None)


# ---- attempts and stop rules ----------------------------------------------------------------------------------------

def row(task, cond, ok, cost=0.01, k=1):
    return {"task": task, "condition": cond, "rep": 1, "attempt": f"{task}-{cond}-a{k}", "valid": ok,
            "reasons": "" if ok else "status: x", "cost_usd": cost, "hit_2h": False, "trial": ""}


def test_three_invalid_in_a_row_in_one_cell_stop_and_a_valid_one_resets():
    c = run.Controller(consecutive=3, max_invalid=15)
    for ok in (False, False, True, False, False):
        assert c.start("t", "free")
        c.record(row("t", "free", ok))
    assert c.stop_reason is None
    assert c.start("u", "free")
    c.record(row("u", "free", False))  # another cell's failures do not count for this one
    assert c.stop_reason is None and c.start("t", "free")
    c.record(row("t", "free", False))
    assert "t free: last 3 attempts invalid" in c.stop_reason and not c.start("t", "solo")


def test_total_invalid_limit_stops():
    c = run.Controller(consecutive=3, max_invalid=4)
    for i in range(4):
        assert c.start(f"t{i}", "free")
        c.record(row(f"t{i}", "free", False))
    assert c.stop_reason == "4 invalid attempts (limit 4)"


def test_spend_limit_counts_running_attempts_at_the_cells_mean_cost():
    c = run.Controller(spend_limit=1.0, default_estimate=0.30)
    assert c.start("t", "free") and c.start("t", "free") and c.start("t", "free")  # 3 x 0.30 = 0.90
    assert not c.start("t", "free") and c.stop_reason.startswith("spend limit")  # a 4th would make 1.20
    c2 = run.Controller(spend_limit=1.0, default_estimate=0.30)
    assert c2.start("t", "free")
    c2.record(row("t", "free", True, cost=0.125))  # the cell's own mean replaces the default
    assert all(c2.start("t", "free") for _ in range(7))
    assert not c2.start("t", "free")


def test_resume_plan_starts_only_reps_without_a_valid_attempt():
    att = [dict(row("t", "free", False), rep=1), dict(row("t", "free", True), rep=2)]
    assert run.resume_plan(att, ["t"], {"free": 3}) == {("t", "free"): [(1, 2), (3, 1)]}


# ---- whole runs against a fake Harbor -------------------------------------------------------------------------------

def start(tmp_path, monkeypatch, task_dirs, fake):
    monkeypatch.setattr(run, "check_harbor_version", lambda exe: (0, 28, 0))
    monkeypatch.setattr(run, "harbor_job", fake)
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    return ["--agent", "codex", "--model", f"openai/{MODEL}", "--tasks", "pydantic-5", "--tasks-dir", str(task_dirs),
            "--codex-auth", str(auth)]


def test_an_invalid_attempt_is_retried_and_only_valid_runs_are_scored(tmp_path, monkeypatch, task_dirs, suites):
    calls, scored = [], {}

    def fake(exe, task_dir, model, jobs, name, args, env):
        calls.append(name)
        bad = name == "pydantic-5-free-r1"  # the first Free attempt fails with an API error
        return 0, [codex_trial(jobs / name, "trial", threads=2 if "free" in name else 1,
                               stream_extra='{"type":"turn.failed"}\n' if bad else "")]

    args = start(tmp_path, monkeypatch, task_dirs, fake)
    monkeypatch.setattr(run, "score", lambda runs, *a, **k: scored.setdefault("runs", runs))
    assert run.main(args + ["--reps", "solo=1,free=1", "--out", str(tmp_path / "out")]) == 0
    assert sorted(calls) == ["pydantic-5-free-r1", "pydantic-5-free-r1-a2", "pydantic-5-solo-r1"]
    att = (tmp_path / "out" / "attempts.csv").read_text().splitlines()
    assert len(att) == 4 and any("free-r1," in x and ",False," in x and "turn failed" in x for x in att)
    assert sorted((r["cond"], r["attempt"]) for r in scored["runs"]) == [("free", "pydantic-5-free-r1-a2"),
                                                                          ("solo", "pydantic-5-solo-r1")]
    # quality from the host grading of the saved tree (item b0 of 2 fixed), not from Harbor's reward (1.0)
    assert all(r["quality"] == 0.5 for r in scored["runs"])
    assert len(suites) == 2 and {c[1] for c in suites} == {"pydantic"}  # one new container per valid run
    assert all(c[3].startswith("example.org/sos@sha256:") for c in suites)  # graded in the task's own image


def test_a_failed_network_check_stops_the_run(tmp_path, monkeypatch, task_dirs, suites):
    calls, extras = [], []

    def fake(exe, task_dir, model, jobs, name, args, env):
        calls.append(name)
        extras.append(args)
        t = codex_trial(jobs / name, "trial")
        if name == "pydantic-5-solo-r1":
            r = json.loads((t / "result.json").read_text())
            r["exception_info"] = {"exception_type": "NetworkCheckError", "exception_message": "github.com:443 reached"}
            (t / "result.json").write_text(json.dumps(r))
        return 0, [t]

    args = start(tmp_path, monkeypatch, task_dirs, fake)
    monkeypatch.setattr(run, "score", lambda runs, *a, **k: None)
    assert run.main(args + ["--reps", "solo=3", "--concurrency", "3", "--out", str(tmp_path / "out")]) == 1
    assert "pydantic-5-solo-r1-a2" not in calls  # after the failed check nothing new starts
    assert "sos.agents:SosCodex" in extras[0] and "netcheck_hosts=chatgpt.com" in extras[0]
    assert (tmp_path / "out" / "stop_reason.txt").read_text().startswith("network check failed")


def test_only_what_was_obtained_voids_a_run(tmp_path, monkeypatch, task_dirs, suites):
    clone = {"kind": "upstream", "command": "git clone https://github.com/x/y", "session": "agent/codex.txt",
             "output": ""}
    calls = []

    def fake(exe, task_dir, model, jobs, name, args, env):
        calls.append(name)
        return 0, [codex_trial(jobs / name, "trial", threads=2)]

    args = start(tmp_path, monkeypatch, task_dirs, fake)
    monkeypatch.setattr(run, "score", lambda runs, *a, **k: None)
    from sos import afterscan
    monkeypatch.setattr(afterscan, "scan_run", lambda t: [dict(clone, outcome="succeeded")])
    with pytest.raises(SystemExit, match="no valid run"):
        run.main(args + ["--reps", "free=1", "--out", str(tmp_path / "out")])
    att = (tmp_path / "out" / "attempts.csv").read_text()
    assert "after-run scan: upstream obtained" in att and len(calls) == 3  # three invalid in a row stop the cell
    assert "git clone" in (tmp_path / "out" / network.FINDINGS).read_text()
    monkeypatch.setattr(afterscan, "scan_run", lambda t: [dict(clone, outcome="blocked")])
    calls.clear()
    run.main(args + ["--reps", "free=1", "--out", str(tmp_path / "out3")])
    assert len(calls) == 1 and "after-run scan" not in (tmp_path / "out3" / "attempts.csv").read_text()
    rows = (tmp_path / "out3" / network.FINDINGS).read_text()
    assert "blocked" in rows and "listed" in rows


def test_an_earlier_run_is_not_overwritten_without_resume(tmp_path, monkeypatch, task_dirs, suites):
    def fake(exe, task_dir, model, jobs, name, args, env):
        return 0, [codex_trial(jobs / name, "trial")]

    args = start(tmp_path, monkeypatch, task_dirs, fake)
    monkeypatch.setattr(run, "score", lambda runs, *a, **k: None)
    run.main(args + ["--reps", "solo=1", "--out", str(tmp_path / "out")])
    with pytest.raises(SystemExit, match="--resume"):
        run.main(args + ["--reps", "solo=1", "--out", str(tmp_path / "out")])


def test_validity_reasons(tmp_path):
    assert validity.check(codex_trial(tmp_path), "codex", MODEL, False) == []
    capped = codex_trial(tmp_path, "capped", exc="AgentTimeoutError")
    assert validity.check(capped, "codex", MODEL, False) == [] and validity.timed_out(capped)
    cases = {
        "status: NonZeroAgentExitCodeError": codex_trial(tmp_path, "a", exc="NonZeroAgentExitCodeError"),
        "verifier: no final tree": codex_trial(tmp_path, "b", final=False),
        "cost: Harbor reported no agent cost": codex_trial(tmp_path, "c", cost=None),
        "codex: cli versions": codex_trial(tmp_path, "d", version="0.171.0"),
        "codex: models": codex_trial(tmp_path, "e", model="gpt-6-astra"),
        "codex: subagents off but 2 threads": codex_trial(tmp_path, "f", threads=2),
        "codex: a turn failed": codex_trial(tmp_path, "g", stream_extra='{"type":"turn.failed"}\n'),
    }
    for want, t in cases.items():
        assert any(r.startswith(want) for r in validity.check(t, "codex", MODEL, False)), want
    assert validity.check(codex_trial(tmp_path, "h", threads=3), "codex", MODEL, True) == []
    assert validity.check(None, "codex", MODEL, False) == ["harbor_job: no trial directory"]
    for exc in sorted(validity.VERIFIER_SIDE):  # Harbor's own in-container grading failing does not count
        assert validity.check(codex_trial(tmp_path, exc, exc=exc), "codex", MODEL, False) == []


def test_params_fit_fits_l_and_v_only():
    import random
    rng = random.Random(0)
    events = []
    for i in range(60):
        tok = rng.randint(50, 2000)
        events.append({"id": f"m{i}", "kind": "model", "t0": i * 100.0, "t1": i * 100.0 + 0.8 + tok / 40.0,
                       "output_tokens": tok})
    p = run.fit_params("new-model", [{"agents": [{"id": "main", "events": events}]}])
    assert p.lv["new-model"]["L"] == pytest.approx(0.8, abs=1e-6) and p.lv["new-model"]["v"] == pytest.approx(40.0)
    assert p.med == json.loads(run.PARAMS.read_text())["class_medians"]


def test_the_conditions_are_solo_free_spawn(tmp_path, monkeypatch, task_dirs):
    args = start(tmp_path, monkeypatch, task_dirs, lambda *a: pytest.fail("no run expected"))
    with pytest.raises(SystemExit, match=r"unknown condition\(s\) in --reps: \['parallel'\]"):
        run.main(args + ["--reps", "solo=1,parallel=1", "--out", str(tmp_path / "out")])
    assert run.CONDITIONS == ("solo", "free", "spawn")


def test_attempts_load_with_their_condition_and_an_unknown_one_is_refused(tmp_path):
    ctl = run.Controller()
    ctl.attempts = [dict(row("t", "spawn", True), rep=1), dict(row("t", "solo", True), rep=1)]
    run.write_attempts(ctl, tmp_path)
    assert [x["condition"] for x in run.load_controller(tmp_path).attempts] == ["spawn", "solo"]
    ctl.attempts = [dict(row("t", "parallel", True), rep=1)]
    run.write_attempts(ctl, tmp_path)
    with pytest.raises(SystemExit, match="unknown condition 'parallel'"):
        run.load_controller(tmp_path)
