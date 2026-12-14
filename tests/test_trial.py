"""sos/trial.py: a Harbor trial folder's raw logs in the converters' layout."""
import json

import pytest

from sos import trial


def test_trial_layout_links_codex_files(tmp_path):
    t = tmp_path / "trial"
    (t / "agent" / "sessions" / "2026" / "12" / "07").mkdir(parents=True)
    (t / "agent" / "sessions" / "2026" / "12" / "07" / "rollout-x.jsonl").write_text("{}\n")
    (t / "agent" / "codex.txt").write_text('{"type":"turn.started"}\n')
    d = trial.trial_layout(t, "codex")
    assert (d / "keep" / "sessions").resolve() == (t / "agent" / "sessions").resolve()
    assert (d / "trajectory.jsonl").read_text() == '{"type":"turn.started"}\n'


def test_codex_log_messages_are_split_from_the_event_stream(tmp_path):
    # Harbor tees codex's stderr into codex.txt; a failed apply_patch logs a multi-line message, one of whose lines
    # parses as a JSON string
    f = tmp_path / "codex.txt"
    f.write_text('{"type":"turn.started"}\n'
                 '2026-12-09T23:33:54.934360Z ERROR codex_core::tools::router: error=apply_patch verification failed:\n'
                 '        if token_str.startswith(\n'
                 '            "\\\\\\r\\n"\n'
                 '        ):\n'
                 '{"type":"item.completed","item":{"id":"item_1"}}\n\n'
                 '2026-12-09T23:34:00.1Z WARN codex_core::session: x\n'
                 '{"type":"turn.completed"}\n')
    events, log = trial.split_codex_stream(f)
    assert [json.loads(x)["type"] for x in events] == ["turn.started", "item.completed", "turn.completed"]
    assert len(log) == 5 and log[0].endswith("verification failed:") and log[-1].endswith("session: x")


def test_a_line_outside_events_and_log_messages_raises(tmp_path):
    f = tmp_path / "codex.txt"
    f.write_text('{"type":"turn.started"}\n{"type":"item.comp\nleted"}\n')  # an event cut in two
    with pytest.raises(ValueError, match="neither a JSON event"):
        trial.split_codex_stream(f)


def test_trial_layout_requires_the_raw_files(tmp_path):
    (tmp_path / "agent").mkdir()
    with pytest.raises(FileNotFoundError):
        trial.trial_layout(tmp_path, "claude-code")
    with pytest.raises(ValueError, match="no converter"):
        trial.trial_layout(tmp_path, "qoder")


@pytest.mark.parametrize("agent, logs", [("codex", "agent/sessions/2026/12/07/rollout-x.jsonl"),
                                         ("claude-code", "agent/sessions/projects/-work/s.jsonl")])
def test_trial_layout_links_work_for_a_relative_trial_path(tmp_path, monkeypatch, agent, logs):
    # `sos run --out runs/luna` (the README's form) gives relative trial paths; the links sit in a temporary
    # directory elsewhere, so they must point at the absolute path
    monkeypatch.chdir(tmp_path)
    (tmp_path / "runs" / "t" / logs).parent.mkdir(parents=True)
    (tmp_path / "runs" / "t" / logs).write_text("{}\n")
    (tmp_path / "runs" / "t" / "agent" / "codex.txt").write_text('{"type":"turn.started"}\n')
    d = trial.trial_layout(trial.Path("runs/t"), agent)
    link = d / "keep" / ("sessions" if agent == "codex" else "projects")  # where the converters look
    assert [p.read_text() for p in link.rglob("*.jsonl")] == ["{}\n"]
