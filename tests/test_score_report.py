"""What `sos run` writes about the score: SCORE.md and score.json hold only the score by the paper's rule
(record_s_output_rule); the checks of the logs go to diagnostics.md."""
import csv
import json
from types import SimpleNamespace

from sos import run, score as scorer

COLS = ["system", "task", "condition", "rep", "attempt", "quality", "record_s", "record_s_output_rule", "cost_usd",
        "hit_2h", "merge_s", "sessions_record_s", "pytest_log", "tests_from_record", "tests_from_output",
        "invariants", "output_tokens_trace", "output_tokens_harbor", "graded"]


def rows_for_one_task():
    """black-5 with two runs per condition; the Free runs' record_s is 3 times their record_s_output_rule, so
    a score computed on the wrong column differs."""
    out = []
    for cond, times, cost in (("solo", (300, 320), 1.0), ("spawn", (200, 220), 2.0), ("free", (250, 400), 1.5)):
        for i, t in enumerate(times, 1):
            out.append({"system": "demo", "task": "black-5", "condition": cond, "rep": i, "attempt": f"{cond}-r{i}",
                        "quality": 1.0, "record_s": t * (3 if cond == "free" else 1), "record_s_output_rule": t, "cost_usd": cost,
                        "hit_2h": cond == "free" and i == 2, "merge_s": "", "sessions_record_s": "", "pytest_log": "yes",
                        "tests_from_record": 5, "tests_from_output": 1,
                        "invariants": "executed > selected=1" if i == 1 else "none",
                        "output_tokens_trace": 1000, "output_tokens_harbor": 1000 if i == 1 else 1100, "graded": "g"})
    return out


def write_runs_csv(path, rows):
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def test_score_uses_only_the_papers_time_column(tmp_path):
    rows = rows_for_one_task()
    write_runs_csv(tmp_path / "runs.csv", rows)
    got = run.score_runs_csv(tmp_path / "runs.csv", "demo")
    want = scorer.evaluate(scorer.read_runs(tmp_path / "runs.csv", "record_s_output_rule")["demo"], details=True)
    other = scorer.evaluate(scorer.read_runs(tmp_path / "runs.csv", "record_s")["demo"], details=True)
    assert got == want
    assert got["task_results"]["black-5"]["score"] != other["task_results"]["black-5"]["score"]


def test_score_md_has_one_score_and_the_report_fields(tmp_path):
    rows = rows_for_one_task()
    write_runs_csv(tmp_path / "runs.csv", rows)
    result = run.score_runs_csv(tmp_path / "runs.csv", "demo")
    ctl = run.Controller()
    ctl.attempts = [{"task": "black-5", "condition": r["condition"], "valid": True, "cost_usd": r["cost_usd"]}
                    for r in rows] + [{"task": "black-5", "condition": "free", "valid": False, "cost_usd": 0.5}]
    ctl.stop_reason = "spend limit: test"
    params = SimpleNamespace(lv={"demo": {"L": 0.99, "v": 55.6}})
    run.write_score_md(tmp_path, rows, result, "demo", "codex", "/x/params.json", params, ctl)
    text = (tmp_path / "SCORE.md").read_text()
    assert text.count("Score") == 1 and "not defined over the 15-task panel (1 of 15 tasks scorable)" in text
    assert "L 0.99 s, v 55.6 tokens/s, from params.json" in text
    assert "Valid runs 6; invalid attempts 1; spent $9.50" in text and "**Stopped: spend limit: test**" in text
    assert f"| black-5 | free | 2 | 2 | 1.000 | 325.0 | 1.5000 |" in text  # record_s_output_rule, not record_s
    assert f"- **black-5: score {result['task_results']['black-5']['score']:.2f}**" in text
    for gone in ("pytest session log", "record_s`", "Converter", "2-hour", "harbor-time"):
        assert gone not in text


def test_score_md_with_a_full_panel_score_lists_the_losses_and_missing_references(tmp_path):
    result = {"score": 45.5, "repeat_run_95pct_interval": [40.1, 50.2], "completion_rate": 0.8,
              "completion_loss": 20.0, "efficiency_loss": 34.5, "tasks_without_successful_reference": ["4x42"],
              "points_without_successful_reference": 3.21, "task_results": {}}
    run.write_score_md(tmp_path, [], result, "demo", "codex", "fit", SimpleNamespace(lv={"demo": {"L": 1, "v": 2}}),
                       None)
    text = (tmp_path / "SCORE.md").read_text()
    assert "Score: **45.50** (95% repeat-run interval 40.10-50.20" in text
    assert "Completion rate 0.800; completion loss 20.00; efficiency loss 34.50." in text
    assert "4x42 (3.21 points earned on them)" in text and "fitted on this run's own model calls" in text


def test_diagnostics_md_holds_the_log_checks(tmp_path):
    rows = rows_for_one_task()
    run.write_diagnostics(tmp_path, rows, "demo")
    text = (tmp_path / "diagnostics.md").read_text()
    assert "executed > selected 3" in text
    assert "more than 0.5% apart: 3 runs (solo-r2, spawn-r2, free-r2)" in text
    assert "pytest session log: 30; from command output: 6" in text
    assert "2-hour agent limit: 1" in text
