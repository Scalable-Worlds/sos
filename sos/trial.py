"""A Harbor trial directory -> a record-time trace (sos-trace/full-1), from the raw session files Harbor collects.

Harbor copies the agent's native logs into the trial directory:
- claude-code: agent/sessions/projects/<cwd-slug>/<session>.jsonl (+ <session>/subagents/agent-*.jsonl);
- codex: agent/sessions/YYYY/MM/DD/rollout-*.jsonl (every thread) and agent/codex.txt (the `codex exec --json`
  stream).
The converters (sos.record.convert_*) read the layout keep/projects, keep/sessions, trajectory.jsonl; trial_layout()
links the trial's files into it (for Codex it splits codex.txt into the event stream and Codex's log messages).
"""
import json
import re
import tempfile
from pathlib import Path

HARNESS = {"claude-code": "claude", "codex": "codex"}


# a Codex log line on stderr: "2026-12-09T21:35:21.232718Z ERROR codex_core::tools::router: error=..."
CODEX_LOG = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z\s+(ERROR|WARN|INFO|DEBUG|TRACE)\s+\S")


def split_codex_stream(path: Path) -> tuple:
    """Harbor runs `codex exec --json ... 2>&1 | tee codex.txt`, so Codex's own log messages (stderr) are mixed into
    the JSON event stream. -> (event lines, log lines).
    An event is a JSON object with a "type"; a log message is a Codex log line plus every following line up to the
    next event (messages such as a failed apply_patch span several lines, some of which parse as JSON strings).
    Any other line raises: it would mean an event was cut by a log message."""
    events, log, in_log = [], [], False
    for n, line in enumerate(Path(path).read_text(errors="replace").split("\n"), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except ValueError:
            d = None
        if isinstance(d, dict) and "type" in d:
            events.append(line)
            in_log = False
        elif CODEX_LOG.match(line) or in_log:
            log.append(line)
            in_log = True
        else:
            raise ValueError(f"{path}:{n}: neither a JSON event nor part of a Codex log message: {line[:120]!r}")
    return events, log


def trial_layout(trial: Path, agent: str) -> Path:
    """A temporary directory with the converters' layout, linking the trial's raw files."""
    trial = Path(trial).resolve()  # the links live in a temporary directory: a relative target would dangle
    tmp = Path(tempfile.mkdtemp(prefix="sos-trial-"))
    (tmp / "keep").mkdir()
    if agent == "claude-code":
        src = trial / "agent" / "sessions" / "projects"
        if not src.is_dir():
            raise FileNotFoundError(f"{trial}: no Claude sessions under agent/sessions/projects")
        (tmp / "keep" / "projects").symlink_to(src)
    elif agent == "codex":
        src = trial / "agent" / "sessions"
        if not any(src.rglob("rollout-*.jsonl")):
            raise FileNotFoundError(f"{trial}: no Codex rollouts under agent/sessions")
        (tmp / "keep" / "sessions").symlink_to(src)
        stream = trial / "agent" / "codex.txt"
        if not stream.is_file():
            raise FileNotFoundError(f"{trial}: missing agent/codex.txt (the codex exec --json stream)")
        events, log = split_codex_stream(stream)
        (tmp / "trajectory.jsonl").write_text("".join(x + "\n" for x in events))
        (tmp / "stderr.log").write_text("".join(x + "\n" for x in log))
    else:
        raise ValueError(f"no converter for Harbor agent {agent!r}; known: {sorted(HARNESS)}")
    return tmp


def trace(trial: Path, agent: str, run: dict) -> dict:
    import importlib
    conv = importlib.import_module(f"sos.record.convert_{HARNESS[agent]}")
    return conv.convert(trial_layout(trial, agent), run)


def result(trial: Path) -> dict:
    """Harbor's own result for the trial: rewards and the agent's token and cost totals."""
    r = json.loads((Path(trial) / "result.json").read_text())
    ar = r.get("agent_result") or {}
    vr = (r.get("verifier_result") or {}).get("rewards") or {}
    if "quality" not in vr:
        raise ValueError(f"{trial}: verifier reward has no quality (did the verifier run?)")
    return {"quality": vr["quality"], "fixed": vr.get("fixed"), "K": vr.get("K"),
            "n_regressions": vr.get("n_regressions"), "cost_usd": ar.get("cost_usd"),
            "output_tokens": ar.get("n_output_tokens"), "started_at": r.get("started_at"),
            "finished_at": r.get("finished_at")}


def result_cost(trial: Path) -> float:
    """The agent's cost for a trial without a quality score (a Spawn worker)."""
    r = json.loads((Path(trial) / "result.json").read_text())
    cost = (r.get("agent_result") or {}).get("cost_usd")
    if cost is None:
        raise ValueError(f"{trial}: Harbor reported no agent cost")
    return cost
