"""Shared fixtures: a small task folder in the release layout, Harbor final trees for it, and the grader's container
step (sos.grade.run_suite_status, one `docker run` per repo) replaced by a fake that reads the tree, so everything
between unpacking a trial's tree and the item results is the real code."""
import io
import json
import tarfile
from pathlib import Path

import pytest

from sos import grade, tasks

FIXED = "# FIXED"
IMAGE = "example.org/sos@sha256:" + "0" * 64


def make_task(root: Path, name: str, repos: dict, units=None) -> Path:
    """A task folder; repos: {repo: n_items}. Item i of a repo is fixed when repos/<repo>/<repo>/m<i>.py holds FIXED.
    units: the fixed split [(unit id, [item ids], [repos])]; default one unit per repo."""
    d = root / name
    bugs, cmds = [], {}
    for repo, n in repos.items():
        src = d / "environment" / "repos" / repo
        (src / repo).mkdir(parents=True)
        (src / "tests").mkdir()
        orig = d / "tests" / "orig" / repo / "tests"
        orig.mkdir(parents=True)
        for i in range(n):
            (src / repo / f"m{i}.py").write_text("X = 1\n")
            test = f"def test_m{i}():\n    pass\n"
            (src / "tests" / f"test_m{i}.py").write_text(test)
            (orig / f"test_m{i}.py").write_text(test)
            bugs.append({"id": f"{repo}:b{i}", "repo": repo, "src_files": [f"{repo}/m{i}.py"],
                         "group": [f"tests/test_m{i}.py::test_m{i}"]})
        cmds[repo] = {"cmd": f"cd repos/{repo} && /opt/venvs/{repo}/bin/python -m pytest tests", "deselect": []}
    (d / "tests" / "answers.json").write_text(json.dumps({"name": name, "K": len(bugs), "bugs": bugs, "repos": cmds}))
    (d / "tests" / "start_state.json").write_text(json.dumps({r: {"pass": []} for r in repos}))
    table = {"schema": "sos-std-tests/1", "task": name, "repos": {
        r: {"overhead_s": 2.0, "n_tests": n, "total_s": 1.0 * n, "mean_s": 1.0, "xdist": {},
            "files": {f"tests/test_m{i}.py": {"n": 1, "total_s": 1.0, "mean_s": 1.0, "tests": [f"test_m{i}"]}
                      for i in range(n)}} for r, n in repos.items()}}
    (d / "tests" / "std_tests.json").write_text(json.dumps(table))
    units = units or [(f"unit{k + 1}", [b["id"] for b in bugs if b["repo"] == r], [r])
                      for k, r in enumerate(repos)]
    (d / "spawn_split.json").write_text(json.dumps({"schema": tasks.SPLIT_SCHEMA, "task": name,
                                                     "merge": "per_file_3way", "units": [
        {"id": u, "bugs": b, "repos": rs, "prompt": f"fix {b}"} for u, b, rs in units]}))
    (d / "environment" / "Dockerfile").write_text("FROM example.org/sos@sha256:" + "1" * 64 + "\n")
    (d / "instruction.md").write_text("fix the tests")
    (d / "task.toml").write_text(
        f'[metadata]\ntask = "{name}"\nrepos = {json.dumps(sorted(repos))}\n\n'
        '[agent]\nnetwork_mode = "allowlist"\nallowed_hosts = ["api.anthropic.com", "api.openai.com", "openrouter.ai"]\n\n'
        f'[environment]\ndocker_image = "{IMAGE}"\nnetwork_mode = "allowlist"\nallowed_hosts = ["registry.npmjs.org"]\n'
        'cpus = 4\n')
    return d


def final_tgz(path: Path, repos: dict, fixed: set):
    """A trial's verifier/final.tgz: the starting tree with the items in `fixed` ({(repo, i)}) fixed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        for repo, n in repos.items():
            for i in range(n):
                for rel, text in ((f"repos/{repo}/{repo}/m{i}.py", "X = 1\n" + (FIXED + "\n" if (repo, i) in fixed else "")),
                                  (f"repos/{repo}/tests/test_m{i}.py", f"def test_m{i}():\n    pass\n")):
                    data = text.encode()
                    info = tarfile.TarInfo(rel)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture
def task_dirs(tmp_path):
    """pydantic-5 with one repo and two items, and 2x10 with two repos (a cross-repo task)."""
    root = tmp_path / "tasks"
    make_task(root, "pydantic-5", {"pydantic": 2})
    make_task(root, "2x10", {"black": 2, "pydantic": 2})
    return root


@pytest.fixture
def suites(monkeypatch):
    """The grader's per-repo container step, faked: a test passes when its module is FIXED. Returns the calls
    [(work_root, repo, cmd, image)], one per repo per grading (each a new container in the real grader)."""
    calls = []

    def run(work_root, repo, cmd, image, tag="", timeout=1800, allow_interrupted=False):
        calls.append((Path(work_root), repo, cmd, image))
        tree = Path(work_root) / "repos" / repo
        out = {}
        for t in sorted((tree / "tests").glob("test_m*.py")):
            i = t.stem[len("test_m"):]
            ok = FIXED in (tree / repo / f"m{i}.py").read_text()
            out[f"tests/test_m{i}.py::test_m{i}"] = "pass" if ok else "fail"
        return out, 0.1, False

    monkeypatch.setattr(grade, "run_suite_status", run)
    return calls
