"""The Spawn condition (the fixed split) on Harbor: independent worker trials, then the merge and grading on the host.

1. Worker tasks. For each unit of the task's split (spawn_split.json) sos derives a task: the main task's
   environment holding only the unit's repos, the unit's worker prompt, and a collector instead of the grader
   (tests/test.sh packs the final source tree into /logs/verifier/final.tgz). Each worker is one ordinary Harbor
   trial with the Solo settings (subagents off). A worker task has no pinned image: Harbor builds it from its
   environment/Dockerfile, FROM the same pinned base image as the main task.
2. Merge and grading (host): each worker's source diff against the starting tree, merged file by file in unit order
   and graded (sos.grade.finish_split). The run's record time is the slowest worker's record time + the merge time
   + one standard full-suite pass.
"""
import hashlib
import re
import shutil
import tarfile
from pathlib import Path

from . import grade

COLLECT_SH = """#!/bin/bash
# Spawn worker: no grading here; hand the final source tree to sos.
set -euo pipefail
# Stop every process the agent left running, so that nothing it started can change the tree, the logs or
# /logs/verifier from here on. The container keeps no CAP_KILL, so the kill runs as user agent. Spared: PID 1
# (Harbor's `sh -c "sleep infinity"`) and its first child, the sleep that keeps the container running.
keep=$(ps -o pid= --ppid 1 --sort=pid | head -n 1 | tr -d ' ')
agent_left() { ps -u agent -o pid=,stat= | awk -v k="$keep" '$1 != 1 && $1 != k && $2 !~ /^Z/ {print $1}'; }
for _ in $(seq 50); do
  pids=$(agent_left)
  [ -z "$pids" ] && break
  setpriv --reuid=agent --regid=agent --clear-groups bash -c "kill -KILL $(echo $pids)" 2>/dev/null || true
  sleep 0.1
done
if [ -n "$(agent_left)" ]; then
  echo "test.sh: processes of user agent still running after 50 kill rounds: $(echo $(agent_left))" >&2; exit 1
fi
mkdir -p /logs/verifier
# the worker's pytest session log into the trial, as the main task's test.sh does
if [ -f /var/log/pytest/sessions.jsonl ]; then cp /var/log/pytest/sessions.jsonl /logs/verifier/pytest_sessions.jsonl; fi
tar czf /logs/verifier/final.tgz -C /work --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.pyc' repos
echo '{"reward": 0}' > /logs/verifier/reward.json
"""
FINGERPRINTED = ("task.toml", "environment/Dockerfile", "environment/docker-compose.yaml", "environment/netcheck.py",
                 "spawn_split.json")


def worker_toml(main_toml: str) -> str:
    """A worker task's task.toml: the main task's without its pinned image (that image holds every repo)."""
    return re.sub(r'(?m)^docker_image = .*\n', "", main_toml)


def fingerprint(task) -> str:
    """A short hash of what the worker tasks copy from the main task, so a changed task never reuses old workers."""
    h = hashlib.sha256()
    for rel in FINGERPRINTED:
        f = task.dir / rel
        h.update(rel.encode() + b"\0" + (f.read_bytes() if f.is_file() else b"<absent>") + b"\0")
    return h.hexdigest()[:12]


def worker_tasks(task, out: Path, reuse: bool = False) -> list:
    """Derived Harbor tasks, one per unit of the task's split -> [(unit, task_dir)]. A worker's tree holds only its
    unit's repos. reuse (sos run --resume): a worker task an earlier run made is kept, after checking it still
    holds the unit's prompt, repos and the main task's task.toml."""
    made = []
    main_toml = (task.dir / "task.toml").read_text()
    for u in task.split():
        d = out / f"{task.name}-{u['id']}"
        if reuse and d.is_dir():
            repos = sorted(r.name for r in (d / "environment" / "repos").iterdir())
            if ((d / "instruction.md").read_text() != u["prompt"] or repos != sorted(u["repos"])
                    or (d / "task.toml").read_text() != worker_toml(main_toml)):
                raise SystemExit(f"{d}: an earlier worker task that no longer matches unit {u['id']}; not reused")
            made.append((u, d))
            continue
        if d.exists():
            raise SystemExit(f"{d} exists; remove it first")
        shutil.copytree(task.dir, d, symlinks=True)
        (d / "task.toml").write_text(worker_toml(main_toml))
        for r in (d / "environment" / "repos").iterdir():
            if r.name not in u["repos"]:
                shutil.rmtree(r)
        (d / "instruction.md").write_text(u["prompt"])  # as the paper's runs sent it: no trailing newline
        shutil.rmtree(d / "tests")
        (d / "tests").mkdir()
        (d / "tests" / "test.sh").write_text(COLLECT_SH)
        (d / "tests" / "test.sh").chmod(0o755)
        shutil.rmtree(d / "solution", ignore_errors=True)
        (d / "spawn_split.json").unlink()
        made.append((u, d))
    return made


def worker_patches(task, units_and_finals: list, work: Path) -> list:
    """Unpack each worker's final tree and diff it against the starting tree -> [(unit id, patch text)] (work/
    workers/<unit>/patch.diff). Not timed: each worker's patch exists before the merge starts."""
    out = []
    for u, final_tgz in units_and_finals:
        wdir = work / "workers" / u["id"]
        shutil.rmtree(wdir, ignore_errors=True)
        (wdir / "final").mkdir(parents=True)
        with tarfile.open(final_tgz) as tf:
            tf.extractall(wdir / "final", filter="data")
        grade.worker_patch(task, wdir)
        pf = wdir / "patch.diff"
        out.append((u["id"], grade.repos_relative(grade.drop_tool_caches(pf.read_text())) if pf.is_file() else ""))
    return out
