"""Converter fixes from the Sol 4x8/4x16 check (2026-12-08): quoted pytest patterns and tests the shell never reached.

The commands are the ones in the records (Sol `git status --short && pytest`, Opus `pkill -f "pytest tests"; pytest`,
Sol `ps ... | rg 'pytest tests'`).
"""
import json

import pytest

from sos.record import shellcmd
from tests.test_convert_codex import code_trace
from tests import test_convert_claude as tcc
from tests.test_counted_tests import counted, td, testout  # noqa: F401

GIT_FATAL = ("fatal: not a git repository (or any parent up to mount point /)\n"
             "Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n")
SOL_GIT = ("git status --short && SKIP_INTEGRATION=1 /opt/venvs/sqlglot/bin/python -m pytest tests "
           "--ignore=tests/test_sqlglotc.py > /tmp/codex-sqlglot-test.log 2>&1")


@pytest.mark.parametrize("cmd,n", [
    ("tail -20 /tmp/black-final.log; ps -eo pid,stat,cmd | rg '55123|pytest tests|black-env' | cut -c1-200", 0),
    ("tail -8 /tmp/a.log; ps -eo pid,comm | rg 'python|pytest|PID'", 0),
    ("pkill -f \"^/opt/venvs/sqlglot/bin/python -m pytest tests\"; timeout 60 /opt/venvs/sqlglot/bin/python -m pytest "
     "-q tests/test_parser.py::TestParser::test_max_nodes", 1),
    ("bash -lc 'cd /work/repos/black && pytest tests/test_format.py'", 1),  # a quoted shell script runs pytest
    ("T=\"SKIP_INTEGRATION=1 /opt/venvs/sqlglot/bin/python -m pytest -q\"; eval $T tests/x.py", 1),  # the segment parser's reading
    ("python - <<'EOF'\ns='a|b; pytest x'\nEOF\npytest tests/test_a.py -k 'a or b'", 1),
    ("pytest tests/x.py -k 'foo", 1),  # unbalanced quote: the segment parser's reading
])
def test_segments_ignore_pytest_inside_quoted_patterns(cmd, n):
    assert len(shellcmd.segments(cmd)) == n


def test_segments_keep_the_quoted_arguments_of_a_real_run():
    seg, = shellcmd.segments("pytest tests/a.py -k 'x or y' --deselect 'tests/a.py::t[p|q]' | tail -3")
    assert seg == "pytest tests/a.py -k 'x or y' --deselect 'tests/a.py::t[p|q]'"


@pytest.mark.parametrize("cmd,out,code,expected", [
    (SOL_GIT, GIT_FATAL, 128, True),
    ("cd /work/repos/sqlglot && git status && git log --oneline -3 && pytest tests/x.py", GIT_FATAL, 128, True),
    ("git status --short 2>&1 | head; git stash && pytest tests", GIT_FATAL * 2, 128, True),
    ("git status --short; pytest tests", GIT_FATAL, 128, False),  # `;`: pytest ran (its exit code would show)
    ("git status | head && pytest tests", GIT_FATAL, 128, False),  # a pipeline's status is head's: pytest ran
    (SOL_GIT, GIT_FATAL, 0, False),
    (SOL_GIT, "", 128, False),  # no git failure in the output
    (SOL_GIT, GIT_FATAL + "=== 3 passed in 1s ===", 128, False),  # pytest output shown: it ran
    ("pkill -f \"pytest tests\" ; SKIP_INTEGRATION=1 timeout 590 /opt/venvs/sqlglot/bin/python -m pytest tests",
     "Exit code 144", 144, True),
    ("pkill -f '[p]ytest -n 8' ; pytest tests/test_a.py", "Exit code 144", 144, False),  # no self-match
    ("pkill -f \"pytest tests\" ; pytest tests", "Exit code 1", 1, False),
    ("ls; echo done", GIT_FATAL, 128, False),  # no pytest at all
])
def test_tests_not_reached(cmd, out, code, expected):
    assert shellcmd.tests_not_reached(cmd, out, code) is expected


def test_exit_code_of():
    assert shellcmd.exit_code_of("Exit code 128\nfatal: x") == 128
    assert shellcmd.exit_code_of("Error: Exit code 144") == 144
    assert shellcmd.exit_code_of("5 passed\nExit code 1") == 0


def test_codex_failed_git_chain_is_shell(tmp_path):
    js = 'text(await tools.exec_command({cmd:%s,workdir:"/work/repos/sqlglot"}))' % json.dumps(SOL_GIT)
    ev, = code_trace(tmp_path, [(js, [{"exit_code": 128, "output": GIT_FATAL}])])
    assert ev["class"] == "shell" and ev["tests_not_reached"]


def test_codex_same_command_that_ran_stays_test(tmp_path):
    js = 'text(await tools.exec_command({cmd:%s}))' % json.dumps(SOL_GIT)
    ev, = code_trace(tmp_path, [(js, [{"exit_code": 1, "output": ""}])])
    assert ev["class"] == "test" and "tests_not_reached" not in ev


def test_codex_process_end_carries_the_exit_code():
    """item_completed (exit code, aggregated output) decides when the chunk did not show the exit."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    rows = [{"type": "event_msg", "payload": {"type": "item_completed", "started_at_ms": 1_000_100,
             "completed_at_ms": 1_000_101, "item": {"type": "CommandExecution", "process_id": "9",
             "command": ["/usr/bin/bash", "-lc", SOL_GIT], "aggregated_output": GIT_FATAL, "exit_code": 128}}}]
    ev = [{"kind": "tool", "class": "test", "t0": 0.0, "t1": 1.0, "background": False, "command": SOL_GIT}]
    cc._apply_process_ends(ev, cc._process_ends(rows), 1000.0)
    assert ev[0]["class"] == "shell" and ev[0]["tests_not_reached"]


def test_codex_quoted_pattern_is_shell():
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    assert cc._classify("exec_command", {"cmd": "ps -eo pid,cmd | rg 'pytest tests|black'"})[0] == "shell"


def test_claude_failed_git_chain_is_shell(tmp_path):
    cmd = "cd /work/repos/sqlglot && git status && git log --oneline -3 && pytest tests/x.py"
    res = dict(type="tool_result", tool_use_id="call", content="Exit code 128\n" + GIT_FATAL, is_error=True)
    tcc.write(tmp_path, [tcc.row(0), tcc.row(1, "assistant", [tcc.use(command=cmd)], "m", dict(output_tokens=2)),
                         tcc.row(2, content=[res])])
    tool = next(e for e in tcc.events(tcc.convert(tmp_path, {})) if e["kind"] == "tool")
    assert tool["class"] == "shell" and tool["tests_not_reached"]


def test_claude_self_kill_is_shell_and_a_real_failure_is_test(tmp_path):
    cmd = "pkill -f \"pytest tests\" ; timeout 550 /opt/venvs/black/bin/python -m pytest tests -q"
    for content, klass in (("Exit code 144", "shell"), ("Exit code 1\n=== 2 failed, 5 passed in 3s ===", "test")):
        res = dict(type="tool_result", tool_use_id="call", content=content, is_error=True)
        tcc.write(tmp_path, [tcc.row(0), tcc.row(1, "assistant", [tcc.use(command=cmd)], "m", dict(output_tokens=2)),
                             tcc.row(2, content=[res])])
        tool = next(e for e in tcc.events(tcc.convert(tmp_path, {})) if e["kind"] == "tool")
        assert tool["class"] == klass


def test_counted_rule_prices_only_the_real_invocation(counted):  # noqa: F811
    cmd = ("cd /work/repos/black && /opt/venvs/black/bin/python -m pytest tests/test_a.py | tail -3; "
           "ps -eo pid,cmd | rg 'pytest tests|black'")
    v, hows = counted.command("black-5", cmd, event={"out_tests": testout.parse("=== 10 passed in 1s ===")})
    assert v == pytest.approx(2.0 + 10 * 1.0) and hows == ["test_counted"]
