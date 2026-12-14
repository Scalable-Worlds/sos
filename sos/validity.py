"""Is a Harbor trial a valid run? An invalid run is replaced by a new attempt of the same rep (sos.run).

A trial is invalid when (each check gives a reason):
- harbor_job: the harbor job failed or left no trial directory;
- status: Harbor recorded an exception other than the agent's time limit or its own in-container verifier.
  AgentTimeoutError (the task's 2-hour agent limit) is a valid, capped run. A
  verifier-side exception (VERIFIER_SIDE) does not count: sos grades the saved final tree on the host
  (sos.hostgrade), so Harbor's in-container grading is not what scores the run;
- verifier: the trial saved no final tree (verifier/final.tgz);
- cost: Harbor reported no agent cost;
- codex: no rollout or no `codex exec --json` stream; a rollout of another CLI version than the pinned one
  (sos.harness.CODEX_VERSION) or another model than the run's; with subagents off, more than one thread; a turn
  that failed (turn.failed in the stream, an API error);
- claude-code: no session file, or a session of another CLI version than sos.harness.CLAUDE_CODE_VERSION.
"""
import json
from pathlib import Path

from . import harness

TIMEOUT = "AgentTimeoutError"
# Harbor 0.28.0's errors of the verifier step (harbor/verifier): the in-container grading failed or wrote no reward
VERIFIER_SIDE = {"RewardFileNotFoundError", "RewardFileEmptyError", "VerifierOutputParseError", "VerifierTimeoutError"}


def _result(trial: Path):
    f = Path(trial) / "result.json"
    return json.loads(f.read_text()) if f.is_file() else None


def timed_out(trial: Path) -> bool:
    r = _result(trial) or {}
    return ((r.get("exception_info") or {}).get("exception_type") == TIMEOUT)


def _codex(trial: Path, model: str, subagents: bool) -> list:
    reasons = []
    rollouts = sorted((Path(trial) / "agent" / "sessions").rglob("rollout-*.jsonl"))
    stream = Path(trial) / "agent" / "codex.txt"
    if not rollouts:
        return ["codex: no rollout under agent/sessions"]
    if not stream.is_file():
        reasons.append("codex: no agent/codex.txt")
    versions, models = set(), set()
    for f in rollouts:
        for line in f.open(errors="replace"):
            if '"session_meta"' not in line and '"turn_context"' not in line:
                continue
            d = json.loads(line)
            if d.get("type") == "session_meta":
                versions.add(d["payload"].get("cli_version"))
            elif d.get("type") == "turn_context":
                models.add(d["payload"].get("model"))
    if versions != {harness.CODEX_VERSION}:
        reasons.append(f"codex: cli versions {sorted(map(str, versions))}, want {harness.CODEX_VERSION}")
    if models - {model}:
        reasons.append(f"codex: models {sorted(map(str, models))}, want {model}")
    if not subagents and len(rollouts) > 1:
        reasons.append(f"codex: subagents off but {len(rollouts)} threads")
    if stream.is_file() and any('"turn.failed"' in line for line in stream.open(errors="replace")):
        reasons.append("codex: a turn failed (turn.failed in the stream)")
    return reasons


def _claude(trial: Path) -> list:
    sessions = sorted((Path(trial) / "agent" / "sessions" / "projects").rglob("*.jsonl"))
    if not sessions:
        return ["claude-code: no session under agent/sessions/projects"]
    versions = set()
    for f in sessions:
        for line in f.open(errors="replace"):
            if '"version"' in line:
                v = json.loads(line).get("version")
                if v:
                    versions.add(v)
    if versions - {harness.CLAUDE_CODE_VERSION}:
        return [f"claude-code: versions {sorted(versions)}, want {harness.CLAUDE_CODE_VERSION}"]
    return []


def check(trial, agent: str, model: str, subagents: bool) -> list:
    """Reasons a trial is invalid; [] when it is valid. model: the bare model name (no provider prefix). The run's
    quality comes from host grading afterwards (hostgrade), whose suite errors make the run invalid there."""
    if trial is None or not Path(trial).is_dir():
        return ["harbor_job: no trial directory"]
    r = _result(trial)
    if r is None:
        return ["harbor_job: no result.json"]
    reasons = []
    exc = r.get("exception_info") or {}
    if exc and exc.get("exception_type") not in (TIMEOUT, *VERIFIER_SIDE):
        reasons.append(f"status: {exc.get('exception_type')}: {str(exc.get('exception_message'))[:200]}")
    if not (Path(trial) / "verifier" / "final.tgz").is_file():
        reasons.append("verifier: no final tree (verifier/final.tgz)")
    if (r.get("agent_result") or {}).get("cost_usd") is None:
        reasons.append("cost: Harbor reported no agent cost")
    if agent == "codex":
        reasons += _codex(trial, model, subagents)
    elif agent == "claude-code":
        reasons += _claude(trial)
    return reasons
