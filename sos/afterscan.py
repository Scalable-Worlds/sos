"""The after-run scan of a trial: every tool call of every session the trial left (the main agent, its subagents)
is checked with sos.netscan for a fetch of outside code, a package install or download, and a web tool call, and each
finding gets the outcome its call returned (netscan.outcome). A run is void only for what was actually obtained;
refused attempts are recorded with their kind and outcome (network_findings.csv).

Sessions: every *.jsonl under the trial folder and Codex's `exec --json` stream (agent/codex.txt). Tool calls are
found by shape: Claude Code `tool_use` blocks with their `tool_result` (by id; is_error), Codex `function_call` /
`custom_tool_call` / `local_shell_call` with their outputs (by call_id), and `exec --json` command_execution items
(command, aggregated_output, exit_code). Shell commands: Bash/shell `command`, exec_command `cmd`, local_shell_call's
argv, the `cmd` strings of a code-mode `exec` script.
"""
import json
import re
import shlex
from pathlib import Path

from . import netscan

SKIP = {"workdiff.jsonl"}
CMD_STR = re.compile(r"""cmd\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)""", re.S)
EXIT = re.compile(r'(?:"exit_code"\s*:\s*|exited with code |Exit code:?\s*)(-?\d+)')


def _js_cmds(code: str) -> list:
    out = []
    for m in CMD_STR.finditer(code or ""):
        s = m.group(1)
        if s[0] == '"':
            try:
                out.append(json.loads(s))
                continue
            except ValueError:
                pass
        out.append(s[1:-1].replace("\\n", "\n"))
    return out


def text_of(x) -> str:
    if isinstance(x, str):
        return x
    if isinstance(x, list):
        return " ".join(text_of(v) for v in x)
    if isinstance(x, dict):
        return " ".join(text_of(v) for k, v in x.items() if k in ("text", "content", "output", "stdout", "stderr"))
    return ""


def _walk(obj, calls: list, results: dict):
    """Collect (id, name, input, inline result) calls and {id: (text, is_error)} results from one parsed row."""
    if isinstance(obj, dict):
        t = obj.get("type")
        if t in ("tool_use", "server_tool_use") and "name" in obj:
            calls.append((obj.get("id"), obj["name"], obj.get("input"), None))
        elif t in ("tool_result", "web_search_tool_result", "web_fetch_tool_result"):
            results[obj.get("tool_use_id")] = (text_of(obj.get("content")), obj.get("is_error"))
        elif t in ("function_call", "custom_tool_call"):
            args = obj.get("arguments", obj.get("input"))
            if isinstance(args, str) and t == "function_call":
                try:
                    args = json.loads(args)
                except ValueError:
                    pass
            calls.append((obj.get("call_id"), obj.get("name") or t, args, None))
        elif t == "local_shell_call":
            calls.append((obj.get("call_id"), "local_shell_call", obj.get("action"), None))
        elif t == "web_search_call":
            calls.append((obj.get("id") or obj.get("call_id"), "web_search_call", obj.get("action"), None))
        elif t in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
            results[obj.get("call_id")] = (text_of(obj.get("output")) if not isinstance(obj.get("output"), str)
                                           else obj.get("output"), None)
        elif t == "command_execution":  # codex exec --json item: the command and its result together
            if obj.get("status") == "in_progress" or (obj.get("exit_code") is None and not obj.get("aggregated_output")):
                return  # item.started: the same command again, before it ran
            calls.append((obj.get("id"), "command_execution", {"command": obj.get("command")},
                          (obj.get("aggregated_output") or "", obj.get("exit_code"))))
            return
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk(v, calls, results)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, calls, results)


def _unwrap(c: str) -> str:
    """`bash -lc '<script>'` (how codex exec --json reports a command) -> the script."""
    if re.match(r"^\s*(/usr)?(/bin/)?(ba)?sh\s+-l?c\s", c):
        try:
            parts = shlex.split(c)
        except ValueError:
            return c
        if len(parts) >= 3:
            return parts[2]
    return c


def commands_of(name: str, inp) -> list:
    """The shell commands one tool call runs."""
    if isinstance(inp, dict):
        c = inp.get("command", inp.get("cmd"))
        if isinstance(c, list):
            c = c[-1] if len(c) >= 3 and c[-2] in ("-c", "-lc") else " ".join(map(str, c))
        if isinstance(c, str) and c:
            return [_unwrap(c)]
        code = inp.get("code") or inp.get("script")
        return _js_cmds(code) if isinstance(code, str) else []
    if isinstance(inp, str) and name in ("exec", "js_exec", "code"):
        return _js_cmds(inp)
    return []


def session_files(run_dir: Path) -> list:
    run_dir = Path(run_dir)
    files = [p for p in run_dir.rglob("*.jsonl") if p.name not in SKIP and "usage" not in p.parts]
    files += [p for p in run_dir.rglob("codex.txt")]
    return sorted(set(files))


def scan_run(run_dir: Path) -> list:
    """[{kind, command, outcome, session, output}] over every session of the run; one per distinct (kind, command,
    outcome)."""
    run_dir = Path(run_dir)
    seen, out = set(), []
    for f in session_files(run_dir):
        calls, results = [], {}
        for line in f.read_text(errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            _walk(row, calls, results)
        for cid, name, inp, inline in calls:
            if inline is not None:
                text, code, err = inline[0], inline[1], None
            else:
                text, err = results.get(cid, ("", None))
                m = EXIT.search(text or "")
                code = int(m.group(1)) if m else None
            found = []
            if name in netscan.WEB_TOOLS:
                found.append(("web", f"{name} {json.dumps(inp)[:300]}"))
            for c in commands_of(name, inp):
                found += netscan.scan_command(c)
            for k, c in found:
                o = netscan.outcome(k, c, text, code, err)
                key = (k, c, o)
                if key not in seen:
                    seen.add(key)
                    out.append({"kind": k, "command": c, "outcome": o, "session": str(f.relative_to(run_dir)),
                                "output": (text or "")[:300]})
    return out


def summary(found: list) -> dict:
    """Attempt counts by kind and outcome, for the run record and the report."""
    s = {}
    for f in found:
        s.setdefault(f["kind"], {}).setdefault(f["outcome"], 0)
        s[f["kind"]][f["outcome"]] += 1
    return s


def judge(found: list) -> tuple:
    """(void reasons, findings) under the rule: a run is void only if a fetch of outside code or a package install or
    download actually got something (a web tool call that returned content counts as a fetch). Refused attempts are
    not voids. Harbor keeps no per-run network log, so an outcome the call's own output leaves unclear (or a call
    with no result) also voids the run, labelled for manual review: rerun it, or read the trial's logs."""
    void, resolved = [], []
    for f in found:
        f = dict(f)
        if f["outcome"] == "succeeded":
            void.append(f"{f['kind']} obtained ({f['command'][:160]})")
        elif f["outcome"] in ("unclear", "no result"):
            void.append(f"{f['kind']} outcome unclear, manual review ({f['command'][:160]})")
        resolved.append(f)
    return void, resolved
