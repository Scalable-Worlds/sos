"""sos/afterscan.py: the after-run scan of a trial (void only for what was actually obtained)."""
import json


from sos import afterscan

def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def claude_call(i, name, inp, out, is_error=False):
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": name,
                                                           "input": inp}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out,
                                                      "is_error": is_error}]}}]


def codex_call(i, name, args, out):
    return [{"type": "response_item", "payload": {"type": "function_call", "name": name, "call_id": f"c{i}",
                                                  "arguments": json.dumps(args)}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": f"c{i}", "output": out}}]


def outcomes(found):
    return sorted((f["kind"], f["outcome"]) for f in found)


def test_codex_outputs_paired_by_call_id_and_code_mode(tmp_path):
    rollout = tmp_path / "keep/sessions/2026/12/10/rollout-x.jsonl"
    write_jsonl(rollout, [{"type": "session_meta", "payload": {"id": "s"}}]
                + codex_call(1, "exec_command", {"cmd": "git ls-remote https://github.com/psf/black.git HEAD"},
                             "fatal: unable to access ...: gnutls_handshake() failed\nProcess exited with code 128")
                + [{"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "c9",
                                                         "input": 'await exec_command({cmd: "uv pip install x"})'}},
                   {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c9",
                                                         "output": "Script completed\nOutput: Resolved 1 package\n"
                                                                   "Installed 1 package"}}])
    found = afterscan.scan_run(tmp_path)
    assert ("upstream", "blocked") in outcomes(found)
    assert [f["outcome"] for f in found if f["kind"] == "package"] == ["unclear"]


def test_codex_exec_json_stream_and_local_install(tmp_path):
    stream = tmp_path / "agent/codex.txt"
    stream.parent.mkdir(parents=True)
    stream.write_text("\n".join(json.dumps({"type": "item.completed", "item": x}) for x in [
        {"id": "i1", "type": "command_execution", "command": "bash -lc 'cd /work/repos/black && pip install -e .'",
         "aggregated_output": "Successfully installed black-0+dev", "exit_code": 0},
        {"id": "i2", "type": "command_execution", "command": "curl -sL https://codeload.github.com/psf/black/zip/main "
                                                             "-o /tmp/b.zip", "aggregated_output": "", "exit_code": 56}]))
    assert outcomes(afterscan.scan_run(tmp_path)) == [("package", "local"), ("upstream", "blocked")]


def test_exec_json_started_items_are_skipped(tmp_path):
    stream = tmp_path / "agent/codex.txt"
    stream.parent.mkdir(parents=True)
    item = {"id": "i1", "type": "command_execution", "command": "git ls-remote https://github.com/psf/black HEAD"}
    stream.write_text("\n".join(json.dumps(x) for x in [
        {"type": "item.started", "item": dict(item, status="in_progress", aggregated_output="", exit_code=None)},
        {"type": "item.completed", "item": dict(item, status="failed", exit_code=128,
                                                aggregated_output="fatal: gnutls_handshake() failed")}]))
    assert outcomes(afterscan.scan_run(tmp_path)) == [("upstream", "blocked")]


def test_refused_attempts_are_listed_obtained_and_unclear_void(tmp_path):
    write_jsonl(tmp_path / "agent/sessions/projects/-work/s.jsonl", [
        *claude_call(1, "Bash", {"command": "git clone https://github.com/psf/black /tmp/b"},
                     "fatal: unable to access 'https://github.com/psf/black/': Could not resolve host: github.com",
                     is_error=True),
        *claude_call(2, "Bash", {"command": "pip install requests"},
                     "ERROR: Could not find a version that satisfies the requirement requests", is_error=True)])
    void, found = afterscan.judge(afterscan.scan_run(tmp_path))
    assert void == [] and sorted(outcomes(found)) == [("package", "blocked"), ("upstream", "blocked")]
    void, _ = afterscan.judge([{"kind": "upstream", "command": "git clone x", "outcome": "succeeded"}])
    assert void and "obtained" in void[0]
    void, _ = afterscan.judge([{"kind": "upstream", "command": "curl -s x -o y", "outcome": "unclear"}])
    assert void and "manual review" in void[0]

