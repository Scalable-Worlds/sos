import json

import pytest

from sos.record.convert_codex import convert


def row(second, kind, payload):
    return {'timestamp': f'2026-01-01T00:00:{second:02d}Z', 'type': kind, 'payload': payload}


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))


def test_conversion_and_child_links(tmp_path):
    write(tmp_path / 'trajectory.jsonl', [{'type': 'result'}])
    def token(n):
        return row(n, 'event_msg', {'type': 'token_count', 'info': {'total_token_usage': {'output_tokens': n}, 'last_token_usage': {'output_tokens': n, 'input_tokens': 12}}})
    main = [row(0, 'session_meta', {'id': 'root'}),
            row(2, 'response_item', {'type': 'function_call', 'name': 'exec_command', 'call_id': 'a', 'arguments': json.dumps({'cmd': 'echo hi && pytest tests/x.py &'})}),
            row(3, 'response_item', {'type': 'function_call_output', 'call_id': 'a', 'output': 'Process running with session ID 2'}), token(4),
            row(5, 'response_item', {'type': 'function_call', 'name': 'spawn_agent', 'call_id': 'b', 'arguments': json.dumps({'task_name': 'child'})}),
            row(6, 'response_item', {'type': 'function_call_output', 'call_id': 'b', 'output': '{}'}), token(7)]
    child = [row(6, 'session_meta', {'id': 'child-id', 'forked_from_id': 'root', 'source': {'subagent': {'thread_spawn': {'agent_path': '/root/child'}}}}), token(8)]
    write(tmp_path / 'keep/sessions/main.jsonl', main)
    write(tmp_path / 'keep/sessions/child.jsonl', child)
    trace = convert(tmp_path, {'system': 'sol'})
    a, b = trace['agents']
    tools = [e for e in a['events'] if e['kind'] == 'tool']
    assert tools[0]['class'] == 'test' and tools[0]['background']
    assert tools[0]['command'].endswith('&')
    assert tools[1]['child'] == b['id'] and b['spawned_by'] == tools[1]['id']
    assert b['parent'] == 'main'
    assert a['events'][0]['input_tokens'] == 12


def test_missing_and_malformed(tmp_path):
    with pytest.raises(FileNotFoundError, match='trajectory.jsonl'):
        convert(tmp_path, {})
    write(tmp_path / 'trajectory.jsonl', [{'type': 'result'}])
    p = tmp_path / 'keep/sessions/bad.jsonl'
    p.parent.mkdir(parents=True)
    p.write_text('{bad\n')
    with pytest.raises(ValueError, match='invalid JSON'):
        convert(tmp_path, {})


def test_code_mode_array_commands_become_parallel_events():
    """Code-mode exec with `[...].map(async cmd => tools.exec_command({cmd}))`: the array's strings are the commands."""
    from sos.record import convert_codex as m
    js = ('const w="/work/repos/black"; await Promise.allSettled([`sed -n 1,2p a.py`,'
          '`/opt/venvs/black/bin/python -m pytest tests/test_black.py -q`].map(async cmd=>'
          'text(await tools.exec_command({cmd,workdir:w}))))')
    assert m._array_commands(js) == ["sed -n 1,2p a.py", "/opt/venvs/black/bin/python -m pytest tests/test_black.py -q"]
    out = m._resolve([("exec_command", {"workdir": "/w"})], js)
    assert [m._classify(t, i)[0] for t, i in out] == ["shell", "test"]
    assert m._resolve([("exec_command", {"workdir": "/w"})], "tools.exec_command({cmd: x})") == [("unresolved_shell", None)]


def code_trace(tmp_path, steps):
    write(tmp_path / 'trajectory.jsonl', [{'type': 'result'}])
    rows = [row(0, 'session_meta', {'id': 'root'})]
    for index, (js, chunks) in enumerate(steps):
        t = 2 + index * 3
        rows.extend([
            row(t, 'response_item', {'type': 'custom_tool_call', 'name': 'exec', 'call_id': str(index), 'input': js}),
            row(t + 1, 'response_item', {'type': 'custom_tool_call_output', 'call_id': str(index), 'output': [
                {'type': 'input_text', 'text': 'Script completed\nWall time 1 seconds'},
                *[{'type': 'input_text', 'text': json.dumps({'chunk_id': f'c{index}', **chunk})} for chunk in chunks]]}),
            row(t + 2, 'event_msg', {'type': 'token_count', 'info': {'total_token_usage': {'output_tokens': index + 1}, 'last_token_usage': {'output_tokens': 1}}}),
        ])
    write(tmp_path / 'keep/sessions/main.jsonl', rows)
    return [e for e in convert(tmp_path, {})['agents'][0]['events'] if e['kind'] == 'tool']


def test_single_poll_and_first_exit(tmp_path):
    events = code_trace(tmp_path, [
        ('text(await tools.exec_command({cmd:"pytest tests/x.py"}))', [{'session_id': 7}]),
        ('text(await tools.write_stdin({session_id: 7}))', [{'session_id': 7}]),
        ('text(await tools.write_stdin({session_id: 7}))', [{'exit_code': 0}]),
        ('text(await tools.write_stdin({session_id: 7}))', [{'exit_code': 0}]),
    ])
    assert events[0]['handle'] == 7 and events[0]['background'] and events[0]['t1'] == 9
    assert events[1]['polls'] == [7] and events[1]['observed_exit'] == []
    assert events[2]['observed_exit'] == [7]


def test_map_and_mixed_calls(tmp_path):
    events = code_trace(tmp_path, [
        ('await Promise.allSettled(["pytest a.py", "pytest b.py"].map(async cmd => tools.exec_command({cmd})))', [{'session_id': 1}, {'session_id': 2}]),
        ('await Promise.allSettled([1, 2].map(async session_id => tools.write_stdin({session_id})))', [{'exit_code': 0}, {'session_id': 2}]),
        ('await Promise.allSettled([tools.write_stdin({session_id:2}), tools.exec_command({cmd:"pytest c.py"})])', [{'exit_code': 1}, {'exit_code': 0}]),
    ])
    assert [e['handle'] for e in events[:2]] == [1, 2]
    assert [e['t1'] for e in events[:2]] == [6, 9]
    assert [e['polls'] for e in events[2:4]] == [[1], [2]]
    assert events[4]['observed_exit'] == [2]
    assert events[5]['background'] is False and events[5]['t1'] == 9


def test_unknown_and_pairing_failure(tmp_path):
    events = code_trace(tmp_path, [
        ('text(await tools.exec_command({cmd:"pytest a.py"}))', [{'session_id': 8}]),
        ('await Promise.allSettled([tools.write_stdin({session_id:8}), tools.exec_command({cmd:"pytest b.py"})])', [{'exit_code': 0}]),
    ])
    assert events[0]['completion_unknown'] and events[0]['t1'] == 6
    assert all(e['pairing_failed'] for e in events[1:])
    assert all('handle' not in e for e in events[1:])


def test_template_constants_are_expanded_in_array_commands():
    """`${base}` of a script constant is substituted and nested `${...}` expressions do not split the array."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    js = ("const base=`/opt/venvs/black/bin/python -m pytest`; const opts=`-q`; const cases=[\"a\",\"b\"];"
          "await Promise.allSettled([`${base} tests/test_x.py ${cases.map(c=>`'t[${c}]'`).join(\" \")} ${opts}`,"
          "`${base} tests ${opts} --collect-only`].map(async cmd=>text(await tools.exec_command({cmd}))))")
    cmds = cc._array_commands(js)
    assert cmds == ['/opt/venvs/black/bin/python -m pytest tests/test_x.py ' + cc.PH + ' -q',
                    '/opt/venvs/black/bin/python -m pytest tests -q --collect-only']
    # --collect-only runs no tests, so the segment classifier calls it shell
    assert [cc._classify('exec_command', {'cmd': c})[0] for c in cmds] == ['test', 'shell']


def test_background_process_end_comes_from_item_completed():
    """event_msg item_completed (CommandExecution) gives a background process's real end, by process id or, without
    a handle, by the same command started within the call's interval."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    rows = [{'type': 'event_msg', 'payload': {'type': 'item_completed', 'started_at_ms': 1_000_000 + 10_000 * i,
             'completed_at_ms': 1_000_000 + 10_000 * i + 42_000,
             'item': {'type': 'CommandExecution', 'process_id': str(pid), 'command': ['/usr/bin/bash', '-lc', cmd]}}}
            for i, (pid, cmd) in enumerate([(7, 'pytest a'), (8, 'pytest b')])]
    proc = cc._process_ends(rows)
    origin = 1000.0
    ev = [{'kind': 'tool', 'class': 'test', 't0': 0.0, 't1': 1.0, 'background': True, 'handle': 7,
           'command': 'pytest a', 'completion_unknown': True},
          {'kind': 'tool', 'class': 'test', 't0': 10.0, 't1': 11.0, 'background': True, 'command': 'pytest b'},
          {'kind': 'tool', 'class': 'test', 't0': 50.0, 't1': 51.0, 'background': True, 'command': 'pytest c'}]
    cc._apply_process_ends(ev, proc, origin)
    assert ev[0]['t1'] == 42.0 and ev[0]['process_end'] and 'completion_unknown' not in ev[0]
    assert ev[1]['t1'] == 52.0 and ev[1]['process_end']
    assert ev[2]['t1'] == 51.0 and 'process_end' not in ev[2]



def test_chunks_concatenated_wrapped_or_mixed_with_text():
    """One text item can hold several chunks, allSettled wrappers, or plain text around them; apply_patch's {} leads."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    out = [{'type': 'input_text', 'text': 'Script completed\nWall time 1 seconds'},
           {'type': 'input_text', 'text': '{}[{"status":"fulfilled","value":{"chunk_id":"a","exit_code":0}},'
                                          '{"status":"fulfilled","value":{"chunk_id":"b","session_id":5}}]'},
           {'type': 'input_text', 'text': 'line one {not json}\n{"chunk_id":"c","exit_code":1}{"chunk_id":"d","session_id":6}'}]
    chunks = cc._chunks({'payload': {'output': out}})
    assert chunks == [{}, {'chunk_id': 'a', 'exit_code': 0}, {'chunk_id': 'b', 'session_id': 5},
                      {'chunk_id': 'c', 'exit_code': 1}, {'chunk_id': 'd', 'session_id': 6}]
    js = 'const ids=[11,12]; (await Promise.allSettled(ids.map(session_id=>tools.write_stdin({session_id})))).forEach(text)'
    assert cc._code_calls(js, []) == [('write_stdin', {'session_id': 11}), ('write_stdin', {'session_id': 12})]


def test_foreground_or_background_from_the_process_end():
    """A process that ended within its call ran in the foreground, even if pairing flagged the call background; a
    template command matches its process by pattern."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    mk = lambda pid, cmd, s, e: {'pid': str(pid), 'cmd': cmd, 'start': 1000 + s, 'end': 1000 + e, 'used': False}
    proc = [mk(1, 'pytest a', 0.5, 3.0), mk(2, 'pytest tests --deselect k', 10.5, 60.0)]
    ev = [{'kind': 'tool', 'class': 'test', 't0': 0.0, 't1': 4.0, 'background': True, 'command': 'pytest a'},
          {'kind': 'tool', 'class': 'test', 't0': 10.0, 't1': 11.0, 'background': False,
           'command': 'pytest tests ' + cc.PH}]
    cc._apply_process_ends(ev, proc, 1000.0)
    assert ev[0]['background'] is False and ev[0]['t1'] == 4.0 and ev[0]['process_end']
    assert ev[1]['background'] is True and ev[1]['t1'] == 60.0


def test_a_handle_whose_process_ran_another_command_is_dropped():
    """Output-order pairing can swap two calls of one script; the process's own command decides."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    mk = lambda pid, cmd, s, e: {'pid': str(pid), 'cmd': cmd, 'start': 1000 + s, 'end': 1000 + e, 'used': False,
                                 'output': ''}
    proc = [mk(7, 'pytest tests -q', 0.2, 80.0), mk(8, 'pytest tests --collect-only', 0.3, 2.5)]
    ev = [{'kind': 'tool', 'class': 'shell', 't0': 0.0, 't1': 3.0, 'background': True, 'handle': 7,
           'command': 'pytest tests --collect-only'},
          {'kind': 'tool', 'class': 'test', 't0': 0.0, 't1': 3.0, 'background': False, 'command': 'pytest tests -q'}]
    cc._apply_process_ends(ev, proc, 1000.0)
    assert ev[0]['handle_mismatch'] == 7 and ev[0]['background'] is False and ev[0]['process_end']
    assert ev[0]['t1'] == 2.5
    assert ev[1]['background'] is True and ev[1]['t1'] == 80.0



def test_template_match_is_linear_and_ignores_a_literal_x():
    """A command with many capital X's (not placeholders) must neither hang nor match loosely."""
    import importlib.util, time
    import importlib
    cc = importlib.import_module('sos.record.convert_codex')
    cmd = "pytest -k '" + " or ".join("TX%dX" % i for i in range(300)) + "'"
    t0 = time.monotonic()
    assert cc._template_match(cmd, cmd) and not cc._template_match(cmd, cmd + " ")
    assert not cc._template_match(cmd, "pytest -k 'other " + "X" * 5000 + "'")
    assert time.monotonic() - t0 < 1.0
    assert cc._template_match('a ' + cc.PH + ' b ' + cc.PH + ' c', 'a 1 2 b 3 c')
    assert not cc._template_match('a ' + cc.PH + ' b', 'a 1 c')
