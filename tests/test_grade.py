"""Grading on the host (sos/grade.py, sos/hostgrade.py) and the Spawn condition's worker tasks and merge
(sos/spawn.py, sos/merge3.py), with the container step faked (conftest.suites)."""
import io
import json
import tarfile

import pytest

from sos import grade, hostgrade, merge3, spawn, tasks
from tests.conftest import FIXED, final_tgz


def test_restore_tests_puts_back_the_original_tests_and_config(tmp_path):
    orig, agent = tmp_path / "orig", tmp_path / "agent"
    for d in (orig, agent):
        (d / "tests").mkdir(parents=True)
        (d / "tests" / "test_a.py").write_text("def test_a():\n    assert 1\n")
        (d / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    (agent / "tests" / "test_a.py").write_text("def test_a():\n    pass  # weakened\n")
    (agent / "tests" / "test_new.py").write_text("x = 1\n")
    (agent / "pyproject.toml").unlink()
    (agent / "src.py").write_text("y = 2\n")  # a source file is not touched
    changes = grade.restore_tests(agent, orig)
    assert changes == {"changed": ["tests/test_a.py"], "added": ["tests/test_new.py"], "deleted": ["pyproject.toml"]}
    assert (agent / "tests" / "test_a.py").read_text() == (orig / "tests" / "test_a.py").read_text()
    assert (agent / "src.py").is_file() and not (agent / "tests" / "test_new.py").exists()



# every file name pytest 9 reads configuration from
@pytest.mark.parametrize("name", ["pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml",
                                  "tox.ini", "setup.cfg"])
def test_a_pytest_config_file_the_agent_adds_at_the_repo_root_is_removed(tmp_path, name):
    orig, agent = tmp_path / "orig", tmp_path / "agent"
    for d in (orig, agent):
        (d / "tests").mkdir(parents=True)
        (d / "tests" / "test_a.py").write_text("def test_a():\n    assert 0\n")
    (agent / name).write_text("[pytest]\naddopts = -p plug\n")
    assert grade.restore_tests(agent, orig) == {"changed": [], "added": [name], "deleted": []}
    assert not (agent / name).exists()


def test_pytest_config_above_the_repositories_is_removed(tmp_path):
    work = tmp_path / "final"
    (work / "repos" / "sqlglot" / "tests").mkdir(parents=True)
    (work / "repos" / "pytest.ini").write_text("[pytest]\naddopts = -p plug\n")
    (work / "repos" / "conftest.py").write_text("")
    (work / ".pytest.toml").write_text("")
    (work / "repos" / "notes.md").write_text("kept\n")
    assert grade.remove_outside_config(work) == [".pytest.toml", "repos/conftest.py", "repos/pytest.ini"]
    assert sorted(p.name for p in (work / "repos").iterdir()) == ["notes.md", "sqlglot"]
    assert grade.remove_outside_config(work) == []


def test_grading_removes_config_above_the_repositories_and_records_it(tmp_path, task_dirs, suites):
    t = tasks.Task(task_dirs / "pydantic-5")
    trial = tmp_path / "trial"
    f = final_tgz(trial / hostgrade.FINAL_TGZ, {"pydantic": 2}, {("pydantic", 1)})
    with tarfile.open(f, "r:gz") as tf:
        members = [(m, tf.extractfile(m).read()) for m in tf.getmembers()]
    with tarfile.open(f, "w:gz") as tf:
        for m, data in members + [(tarfile.TarInfo("repos/pytest.ini"), b"[pytest]\n")]:
            m.size = len(data)
            tf.addfile(m, io.BytesIO(data))
    g = hostgrade.grade_trial(trial, t, tmp_path / "work")
    assert g["quality"] == 0.5 and g["detail"]["tests_touched"] is True
    sc = json.loads((tmp_path / "work" / "score.json").read_text())
    assert sc["outside_config_removed"] == ["repos/pytest.ini"]


def test_nodeid_maps_junit_ids_to_pytest_node_ids(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("")
    assert grade.nodeid("tests.test_x.TestA::test_b[1]", tmp_path) == "tests/test_x.py::TestA::test_b[1]"
    assert grade.nodeid("::tests.test_x", tmp_path) == "tests/test_x.py"
    with pytest.raises(ValueError):
        grade.nodeid("nowhere.mod::t", tmp_path)


def test_a_solo_trial_is_graded_in_the_tasks_image(tmp_path, task_dirs, suites):
    t = tasks.Task(task_dirs / "pydantic-5")
    trial = tmp_path / "trial"
    final_tgz(trial / hostgrade.FINAL_TGZ, {"pydantic": 2}, {("pydantic", 1)})
    g = hostgrade.grade_trial(trial, t, tmp_path / "work")
    assert g["quality"] == 0.5 and g["items"] == {"pydantic:b0": False, "pydantic:b1": True}
    assert [c[3] for c in suites] == [t.image]
    diff = (tmp_path / "work" / "final.diff").read_text()
    assert "pydantic/m1.py" in diff and FIXED in diff and "test_m" not in diff  # test files are not source changes
    assert hostgrade.load(tmp_path / "work")["quality"] == 0.5


def test_a_spawn_run_merges_the_workers_and_grades_the_merged_tree(tmp_path, task_dirs, suites):
    t = tasks.Task(task_dirs / "2x10")
    units = t.split()
    assert [u["repos"] for u in units] == [["black"], ["pydantic"]]
    finals = []
    for u, fixed in zip(units, ({("black", 0)}, {("pydantic", 0), ("pydantic", 1)})):
        repos = {r: 2 for r in u["repos"]}
        finals.append((u, final_tgz(tmp_path / u["id"] / "final.tgz", repos, fixed)))
    g = hostgrade.grade_spawn(t, finals, tmp_path / "merge")
    assert g["quality"] == 0.75 and g["items"]["black:b0"] and not g["items"]["black:b1"]
    assert g["applied"] == {"unit1": {"black/black/m0.py": "applied"},
                            "unit2": {"pydantic/pydantic/m0.py": "applied", "pydantic/pydantic/m1.py": "applied"}}
    assert isinstance(g["merge_s"], float) and sorted(c[1] for c in suites) == ["black", "pydantic"]


def test_merge3_keeps_the_first_version_of_a_conflicting_file(tmp_path):
    base = tmp_path / "base" / "r"
    base.mkdir(parents=True)
    (base / "f.py").write_text("a = 1\nb = 2\nc = 3\n")
    merged = tmp_path / "merged"
    grade.copy_tree(tmp_path / "base", merged)

    def patch_for(text):
        w = tmp_path / "w" / "repos"
        if w.parent.exists():
            import shutil
            shutil.rmtree(w.parent)
        w.parent.mkdir(parents=True)
        grade.copy_tree(tmp_path / "base", w)
        (w / "r" / "f.py").write_text(text)
        out = tmp_path / "p.diff"
        grade.source_diff(str(tmp_path / "base"), str(w), out)
        return grade.repos_relative(out.read_text())

    one = merge3.merge_patch(merged, tmp_path / "base", patch_for("a = 10\nb = 2\nc = 3\n"), tmp_path / "s1")
    two = merge3.merge_patch(merged, tmp_path / "base", patch_for("a = 1\nb = 2\nc = 30\n"), tmp_path / "s2")
    three = merge3.merge_patch(merged, tmp_path / "base", patch_for("a = 11\nb = 2\nc = 3\n"), tmp_path / "s3")
    assert (one, two, three) == ({"r/f.py": "applied"}, {"r/f.py": "merged"}, {"r/f.py": "conflict"})
    assert (merged / "r" / "f.py").read_text() == "a = 10\nb = 2\nc = 30\n"


def test_worker_tasks_hold_only_their_units_repos_and_no_grader(tmp_path, task_dirs):
    t = tasks.Task(task_dirs / "2x10")
    made = spawn.worker_tasks(t, tmp_path / "derived")
    assert [u["id"] for u, _ in made] == ["unit1", "unit2"]
    for u, d in made:
        assert sorted(p.name for p in (d / "environment" / "repos").iterdir()) == u["repos"]
        assert (d / "instruction.md").read_text() == u["prompt"]
        assert "docker_image" not in (d / "task.toml").read_text()  # built from its own environment
        assert sorted(p.name for p in (d / "tests").iterdir()) == ["test.sh"] and not (d / "solution").exists()
        assert "final.tgz" in (d / "tests" / "test.sh").read_text()
    again = spawn.worker_tasks(t, tmp_path / "derived", reuse=True)
    assert [d for _, d in again] == [d for _, d in made]
    with pytest.raises(SystemExit, match="exists"):
        spawn.worker_tasks(t, tmp_path / "derived")
    assert spawn.fingerprint(t) == spawn.fingerprint(tasks.Task(task_dirs / "2x10"))


def test_an_unpinned_image_or_a_foreign_split_is_refused(tmp_path, task_dirs):
    d = task_dirs / "pydantic-5"
    toml = (d / "task.toml").read_text()
    (d / "task.toml").write_text(toml.replace('docker_image = "example.org/sos@sha256:' + "0" * 64 + '"',
                                              'docker_image = "example.org/sos:latest"'))
    with pytest.raises(SystemExit, match="must name a digest"):
        tasks.Task(d).image
    split = json.loads((d / "spawn_split.json").read_text())
    (d / "spawn_split.json").write_text(json.dumps(dict(split, task="black-5")))
    with pytest.raises(SystemExit, match="not a sos-spawn-split/1 split of task pydantic-5"):
        tasks.Task(d).split()


def test_unpack_refuses_a_tree_without_repos(tmp_path):
    f = tmp_path / "final.tgz"
    with tarfile.open(f, "w:gz"):
        pass
    with pytest.raises(ValueError, match="no repos"):
        hostgrade.unpack(f, tmp_path / "w")


def test_suites_run_with_a_safe_sys_path(tmp_path, monkeypatch):
    """`python -m pytest` must not import from the repository root first: a pytest.py the agent added there would
    stand in for pytest (each repository is an editable install, so its package still imports)."""
    seen = []

    def fake_docker(args, **kw):  # the container step only: record the command, then stop
        seen.append(args)
        raise grade.SuiteError("stop")

    monkeypatch.setattr(grade.subprocess, "run", fake_docker)
    with pytest.raises(grade.SuiteError):
        grade.run_suite_status(tmp_path, "black", "cd repos/black && /opt/venvs/black/bin/python -m pytest tests",
                               "img")
    assert seen[0][-1].startswith("cd repos/black && /opt/venvs/black/bin/python -P -m pytest tests ")
    with pytest.raises(ValueError, match="once"):
        grade.safe_cmd("black", "cd repos/black && pytest tests")
