import json
from datetime import datetime, timezone

import pytest

from sos.record.convert_claude import convert


RUN = dict(system='opus', bundle='black-10', cond='C', split=None, rep=1, worker=None)


def row(t, kind='user', content='start', ident=None, usage=None, **extra):
    message = dict(content=content)
    if ident is not None:
        message['id'] = ident
    if usage is not None:
        message['usage'] = usage
    return dict(type=kind, timestamp=datetime.fromtimestamp(100+t, timezone.utc).isoformat(),
                message=message, **extra)


def use(ident='call', name='Bash', **inp):
    return dict(type='tool_use', id=ident, name=name, input=inp)


def result(ident='call'):
    return dict(type='tool_result', tool_use_id=ident, content='done')


def notice(t, ident='call', text=''):
    event = row(t, 'queue-operation', operation='enqueue')
    event['content'] = f'<tool-use-id>{ident}</tool-use-id><status>completed</status>{text}'
    return event


def write(tmp_path, rows, child=None, meta=None):
    base = tmp_path / 'keep/projects/-work'
    path = base / ('session.jsonl' if child is None else f'session/subagents/agent-{child}.jsonl')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(json.dumps(r) for r in rows))
    if meta is not None:
        path.with_suffix('.meta.json').write_text(json.dumps(meta))
    return path


def events(trace):
    return [e for a in trace['agents'] for e in a['events']]


def invariants(trace):
    assert trace['schema'] == 'sos-trace/full-1'
    assert trace['harness'] == 'claude-code'
    es = events(trace)
    assert len({e['id'] for e in es}) == len(es)
    models = {e['id'] for e in es if e['kind'] == 'model'}
    spawns = {e['id']: e for e in es if e.get('class') == 'spawn'}
    assert sum(e.get('output_tokens', 0) for e in es) > 0
    for agent in trace['agents']:
        assert agent['events'] == sorted(agent['events'], key=lambda e: e['t0'])
        if agent['parent'] is not None:
            assert agent['spawned_by'] in spawns
            assert spawns[agent['spawned_by']]['child'] == agent['id']
        for e in agent['events']:
            assert 0 <= e['t0'] <= e['t1']
            if e['kind'] == 'tool':
                assert e['issued_by'] in models
                assert isinstance(e['background'], bool)
                if e['class'] in ('shell', 'test'):
                    assert e['command']


def test_streaming_model_final_usage_and_previous_row(tmp_path):
    write(tmp_path, [row(0), row(2, 'assistant', [], 'm', dict(output_tokens=1, input_tokens=10)),
                     row(3, 'assistant', [use(command='pytest tests')], 'm', dict(output_tokens=20, input_tokens=12)),
                     row(4, content=[result()]), row(5, 'assistant', [], 'n', dict(output_tokens=3))])
    trace = convert(tmp_path, RUN)
    invariants(trace)
    model, tool, second = trace['agents'][0]['events']
    assert model == dict(id='main:model:m', kind='model', t0=0, t1=3, output_tokens=20, input_tokens=12)
    assert tool['issued_by'] == model['id']
    assert (tool['t0'], tool['t1'], tool['class']) == (3, 4, 'test')
    assert (second['t0'], second['t1']) == (4, 5)
    assert trace['run'] == RUN


@pytest.mark.parametrize('name,inp,expected', [
    ('Bash', {'command': 'cd repo && python -m pytest tests | tail'}, 'test'),
    ('Bash', {'command': 'pytest --collect-only tests'}, 'shell'),
    ('Bash', {'command': 'echo pytest tests'}, 'shell'),
    ('Bash', {'command': "python - <<'PY'\npytest tests\nPY"}, 'shell'),
    ('Bash', {'command': 'ls'}, 'shell'),
    ('Bash', {'command': 'pytest tests & wait'}, 'test'),
    *[(name, {}, 'read') for name in ('Read', 'Glob', 'Grep', 'LS')],
    *[(name, {}, 'edit') for name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')],
    *[(name, {}, 'wait') for name in ('BashOutput', 'TaskOutput', 'KillShell', 'TaskStop', 'Wait', 'wait_agent')],
    ('UnfamiliarTool', {}, 'other'),
])
def test_tool_classes(tmp_path, name, inp, expected):
    write(tmp_path, [row(0), row(1, 'assistant', [use(name=name, **inp)], 'm', dict(output_tokens=2)),
                     row(2, content=[result()])])
    trace = convert(tmp_path, {})
    invariants(trace)
    assert next(e for e in events(trace) if e['kind'] == 'tool')['class'] == expected


@pytest.mark.parametrize('mode', ['explicit', 'automatic', 'shell'])
def test_background_completion_uses_notice_and_deduplicates(tmp_path, mode):
    inp = dict(command='pytest tests &' if mode == 'shell' else 'pytest tests')
    if mode == 'explicit':
        inp['run_in_background'] = True
    metadata = {'backgroundTaskId': 'job'} if mode == 'automatic' else {}
    write(tmp_path, [row(0), row(1, 'assistant', [use(**inp)], 'm', dict(output_tokens=2)),
                     row(2, content=[result()], toolUseResult=metadata), notice(8), notice(9),
                     row(3, 'assistant', [], 'n', dict(output_tokens=3))])
    trace = convert(tmp_path, {})
    invariants(trace)
    tool = next(e for e in events(trace) if e['kind'] == 'tool')
    assert (tool['background'], tool['t1']) == (True, 8)


def test_nested_subagents_metadata_and_result_links_cross_agent_notices(tmp_path):
    write(tmp_path, [row(0), row(1, 'assistant', [use('spawn', 'Task')], 'm', dict(output_tokens=2)),
                     row(2, content=[result('spawn')], toolUseResult=dict(isAsync=True, agentId='one')),
                     notice(8, 'spawn'), notice(9, 'spawn', 'resumed'), notice(10, 'bash')])
    write(tmp_path, [row(1.5), row(3, 'assistant', [use('nested', 'Agent')], 'child', dict(output_tokens=5)),
                     row(7, content=[result('nested')], toolUseResult=dict(agentId='two'))], child='one')
    write(tmp_path, [row(3.5), row(4, 'assistant', [use('bash', 'Bash', command='pytest tests', run_in_background=True)],
                              'grandchild', dict(output_tokens=6)), row(5, content=[result('bash')])],
          child='two', meta=dict(toolUseId='nested'))
    trace = convert(tmp_path, {})
    invariants(trace)
    agents = {a['id']: a for a in trace['agents']}
    assert agents['agent-one']['parent'] == 'main'
    assert agents['agent-two']['parent'] == 'agent-one'
    assert agents['agent-two']['events'][0]['t0'] == 3.5
    tools = {e['id']: e for e in events(trace) if e['kind'] == 'tool'}
    assert tools['main:tool:spawn']['t1'] == 9
    assert tools['agent-two:tool:bash']['t1'] == 10


@pytest.mark.parametrize('problem,match', [
    ('empty', 'no timestamped'), ('json', 'malformed transcript'),
    ('timestamp', 'missing timestamp'), ('message', 'missing message.id'),
    ('command', 'missing a nonempty command'),
    ('usage', 'invalid output_tokens'), ('usage_shape', 'usage must be an object'),
    ('child', 'missing subagent transcript'),
    ('orphan', 'missing unambiguous spawn link'), ('meta', 'missing toolUseId'),
])
def test_malformed_evidence_raises(tmp_path, problem, match):
    rows = [row(0), row(1, 'assistant', [], 'm', dict(output_tokens=1))]
    if problem == 'empty':
        rows = []
    elif problem == 'timestamp':
        rows[0].pop('timestamp')
    elif problem == 'message':
        rows[1]['message'].pop('id')
    elif problem == 'usage_shape':
        rows[1]['message']['usage'] = 'invalid'
    elif problem == 'background':
        rows[1]['message']['content'] = [use(command='pytest tests', run_in_background=True)]
        rows.append(row(2, content=[result()]))
    elif problem == 'usage':
        rows[1]['message']['usage']['output_tokens'] = -1
    elif problem in ('completion', 'command', 'child'):
        rows[1]['message']['content'] = [use(name='Task' if problem == 'child' else 'Bash',
                                            **({} if problem == 'command' else {'command': 'ls'}))]
        if problem == 'child':
            rows.append(row(2, content=[result()]))
    path = write(tmp_path, rows)
    if problem == 'json':
        path.write_text('{broken')
    if problem in ('orphan', 'meta'):
        write(tmp_path, rows, child='orphan', meta={} if problem == 'meta' else None)
    with pytest.raises((ValueError, FileNotFoundError), match=match):
        convert(tmp_path, {})


def test_missing_main(tmp_path):
    with pytest.raises(FileNotFoundError, match='missing required main transcripts'):
        convert(tmp_path, {})


@pytest.mark.parametrize('background', [False, True])
def test_call_without_completion_is_kept_and_flagged(tmp_path, background):
    """No tool_result / completion notice (the agent ended without waiting, was killed, or killed the job): the call
    is kept with completion_unknown, its end set to the agent's last row (record time charges the standard time)."""
    kw = {'command': 'pytest tests', 'run_in_background': True} if background else {'command': 'ls'}
    rows = [row(0), row(1, 'assistant', [use(**kw)], 'm', dict(output_tokens=1))]
    if background:
        rows.append(row(2, content=[result()]))
    write(tmp_path, rows)
    tr = convert(tmp_path, {})
    tools = [e for a in tr['agents'] for e in a['events'] if e['kind'] == 'tool']
    assert len(tools) == 1 and tools[0]['completion_unknown'] is True
    assert tools[0]['t1'] >= tools[0]['t0']


def test_summary_is_not_counted_twice(tmp_path):
    """The tool_result content already holds stdout: the metadata's copy must not add a second summary line."""
    import importlib.util
    import importlib
    cc = importlib.import_module('sos.record.convert_claude')
    out = '..... [100%]\n5 passed in 0.10s'
    text = cc._result_text((0.0, {'stdout': out, 'stderr': ''}, {'content': out}))
    assert text.count('5 passed') == 1
    assert cc._result_text((0.0, {'stdout': out, 'stderr': ''}, {'content': ''})).count('5 passed') == 1
