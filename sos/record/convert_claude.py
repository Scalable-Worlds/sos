"""Convert retained Claude Code transcripts to sos-trace/full-1, entirely offline.

Unknown tool completion times and unlinked agents are errors: the full format must
not silently turn unfinished work into a zero-duration event.
"""
import json
import re
import logging
from pathlib import Path

from . import shellcmd, testout
from .segments import parts, scope, waited_in_call, shell_background
from .shellcmd import segments
from .stats import NOTICE_RE, blocks, ts

logger = logging.getLogger(__name__)


OUTPUT_FILE_RE = re.compile(r'Output is being written to:\s*(\S+)')


def _result_text(result):
    """The text of a tool result: the tool_result block's content plus the result metadata's stdout/stderr."""
    if not result:
        return ''
    _, meta, block = result
    content = block.get('content') if isinstance(block, dict) else None
    if isinstance(content, list):
        content = '\n'.join(c.get('text', '') for c in content if isinstance(c, dict))
    # the block's content is what the agent saw (it already holds stdout); the metadata's stdout/stderr only when
    # the content is empty, so a summary line is not counted twice (consistency check)
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(meta, dict):
        return '\n'.join(meta[k] for k in ('stdout', 'stderr') if isinstance(meta.get(k), str) and meta[k])
    return ''


def _rows(path):
    rows = []
    # JSONL rows end at '\n' only: CLIs write U+2028 and other characters splitlines() treats as line ends raw
    # inside strings (seen in an Opus transcript, 2026-12-10)
    for line_no, line in enumerate(path.read_text().split('\n'), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError('expected a JSON object')
            if row.get('type') in ('assistant', 'user', 'queue-operation') and not row.get('timestamp'):
                raise ValueError('missing timestamp')
            if row.get('type') == 'assistant':
                message = row.get('message')
                if not isinstance(message, dict):
                    raise ValueError('assistant message must be an object')
                if message.get('usage') is not None and not isinstance(message['usage'], dict):
                    raise ValueError('assistant usage must be an object')
            if row.get('timestamp'):
                ts(row['timestamp'])
                rows.append(row)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f'{path}:{line_no}: malformed transcript: {exc}') from exc
    if not rows:
        raise ValueError(f'{path}: no timestamped transcript events')
    return sorted(rows, key=lambda row: ts(row['timestamp']))


def _class(name, inp):
    if name == 'Bash':
        command = inp.get('command')
        if not isinstance(command, str) or not command.strip():
            raise ValueError('Bash tool is missing a nonempty command')
        return 'test' if any(scope(seg) in ('full', 'file', 'test') for seg in segments(command)) else 'shell'
    if name in ('Read', 'Glob', 'Grep', 'LS'):
        return 'read'
    if name in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
        return 'edit'
    if name in ('Task', 'Agent'):
        return 'spawn'
    if name in ('BashOutput', 'TaskOutput', 'KillShell', 'TaskStop', 'Wait', 'Sleep') or 'wait' in name.lower():
        return 'wait'
    return 'other'


def convert(path: Path, run: dict) -> dict:
    """Return one session, with a shared timestamp origin and explicit spawn links.

    Repeated assistant IDs are streaming pieces of one request; the last usage
    wins. Completion notices are deduplicated by content, as in b1_detail.
    """
    path = Path(path)
    if not isinstance(run, dict):
        raise ValueError('run metadata must be a JSON object')
    mains = sorted(path.glob('keep/projects/*/*.jsonl'))
    if not mains:
        raise FileNotFoundError(f'missing required main transcripts: {path}/keep/projects/*/*.jsonl')
    subpaths = sorted(path.glob('keep/projects/*/*/subagents/agent-*.jsonl'))
    groups = {'main': sorted([r for p in mains for r in _rows(p)], key=lambda r: ts(r['timestamp']))}
    for sub in subpaths:
        if sub.stem in groups:
            raise ValueError(f'duplicate subagent id: {sub.stem}')
        groups[sub.stem] = _rows(sub)
    origin = min(ts(r['timestamp']) for rows in groups.values() for r in rows)
    agents, tools, results, notices, last_seen = {}, {}, {}, {}, {}
    for who, rows in groups.items():
        agent = agents[who] = dict(id=who, parent=None, spawned_by=None, events=[])
        models = {}
        previous = ts(rows[0]['timestamp'])
        for row in rows:
            t = ts(row['timestamp'])
            msg = row.get('message') or {}
            if row.get('type') == 'assistant':
                ident = msg.get('id')
                if not ident:
                    raise ValueError(f'{path}: assistant row missing message.id agent={who}')
                if ident not in models:
                    models[ident] = dict(id=f'{who}:model:{ident}', kind='model', t0=previous-origin, t1=t-origin)
                    agent['events'].append(models[ident])
                model = models[ident]
                model['t1'] = t-origin
                if 'usage' in msg and msg['usage'] is not None:
                    for key in ('output_tokens', 'input_tokens'):
                        if key in msg['usage']:
                            value = msg['usage'][key]
                            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                                raise ValueError(f'{path}: invalid {key} agent={who} message={ident}')
                            model[key] = value
            content = str(row.get('content') or '')
            if row.get('type') == 'queue-operation' and row.get('operation') == 'enqueue' and '<status>completed</status>' in content:
                for ident in NOTICE_RE.findall(content):
                    ns = notices.setdefault(ident, {})
                    ns[content] = min(ns.get(content, t), t)
            for block in blocks(row):
                if block.get('type') == 'tool_use':
                    ident, name, inp = block.get('id'), block.get('name'), block.get('input')
                    if not ident or not isinstance(name, str) or not isinstance(inp, dict) or row.get('type') != 'assistant':
                        raise ValueError(f'{path}: malformed tool_use agent={who}: {block!r}')
                    if ident in tools:
                        # Retained transcripts can repeat a streaming block verbatim.
                        if tools[ident]['input'] != inp or tools[ident]['name'] != name or tools[ident]['who'] != who:
                            # a retained transcript can carry a later, different block under the same id; the first
                            # one is the call that ran (flagged, not fatal)
                            tools[ident]['event']['duplicate_id_conflict'] = True
                        continue
                    event = dict(id=f'{who}:tool:{ident}', kind='tool', t0=t-origin, t1=None,
                                 issued_by=model['id'], background=bool(inp.get('run_in_background')))
                    event['class'] = _class(name, inp)
                    if name == 'Bash':
                        event['command'] = inp['command']
                    tools[ident] = dict(event=event, name=name, input=inp, who=who)
                    agent['events'].append(event)
                elif block.get('type') == 'tool_result':
                    ident = block.get('tool_use_id')
                    results[ident] = (t, row.get('toolUseResult') or {}, block)
            previous = t
            last_seen[who] = max(last_seen.get(who, t), t)
        if not models:
            raise ValueError(f'{path}: no assistant model calls agent={who}')
    for ident, tool in tools.items():
        event = tool['event']
        result = results.get(ident)
        metadata = result[1] if result and isinstance(result[1], dict) else {}
        event['background'] |= bool(metadata.get('backgroundTaskId') or metadata.get('isAsync'))
        command = tool['input'].get('command', '')
        if tool['name'] == 'Bash':
            # Include shell-level background pipelines, except those waited on in the same call.
            unjoined = any(bg and not waited for bg, waited in zip(shell_background(command), waited_in_call(command)))
            pipelines = parts(command)
            shell_bg = any(bg for _, bg in pipelines)
            joined = any('wait' in part.split() for part, _ in pipelines)
            event['background'] |= unjoined or (shell_bg and not joined)
        # what the output says about tests run, and where output went (testout.resolve links them below)
        text = _result_text(result)
        parsed = testout.parse(text)
        if parsed:
            event['out_tests'] = parsed
        if event['class'] == 'test' and shellcmd.tests_not_reached(command, text, shellcmd.exit_code_of(text)):
            event['class'] = 'shell'  # the record shows the shell stopped before its pytest started
            event['tests_not_reached'] = True
        inp = tool['input']
        if tool['name'] == 'Bash':
            writes = testout.redirects(command) + OUTPUT_FILE_RE.findall(text)
            if writes:
                event['writes'] = writes
            if metadata.get('backgroundTaskId'):
                event['task_ref'] = str(metadata['backgroundTaskId'])
        elif tool['name'] in ('BashOutput', 'TaskOutput', 'AgentOutput'):
            event['reads_task'] = str(inp.get('bash_id') or inp.get('task_id') or inp.get('shell_id') or '')
        elif tool['name'] in ('Read', 'Grep'):
            event['reads'] = str(inp.get('file_path') or inp.get('path') or '')
        ns = notices.get(ident, {})
        if ns:
            end = (max if tool['name'] in ('Task', 'Agent') else min)(ns.values())
        elif result and not event['background']:
            end = result[0]
        else:
            # A background call with no completion in the log (the agent ended without waiting, or killed it): its
            # end is unknown. Record time charges it its standard duration anyway; the measured end is taken as the
            # agent's last log row, and the event is flagged.
            end = last_seen[tool['who']]
            event['completion_unknown'] = True
        event['t1'] = end-origin
        if event['t1'] < event['t0']:
            raise ValueError(f'{path}: completion precedes tool start id={ident}')
    for sub in subpaths:
        who = sub.stem
        meta_path = sub.with_suffix('.meta.json')
        spawn_id = None
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
            except json.JSONDecodeError as exc:
                raise ValueError(f'{meta_path}: malformed subagent metadata: {exc}') from exc
            if not isinstance(meta, dict) or not meta.get('toolUseId'):
                raise ValueError(f'{meta_path}: missing toolUseId')
            spawn_id = meta['toolUseId']
        matches = [ident for ident, (_, data, _) in results.items()
                   if isinstance(data, dict) and data.get('agentId') == who.removeprefix('agent-')
                   and ident in tools and tools[ident]['event']['class'] == 'spawn']
        if spawn_id is None:
            if len(matches) != 1:
                raise ValueError(f'{sub}: missing unambiguous spawn link; retain .meta.json with toolUseId or tool_result agentId')
            spawn_id = matches[0]
        elif matches and spawn_id not in matches:
            raise ValueError(f'{sub}: conflicting metadata and tool_result spawn links')
        spawn = tools.get(spawn_id)
        if not spawn or spawn['event']['class'] != 'spawn':
            raise ValueError(f'{sub}: missing Task/Agent spawn tool id={spawn_id}')
        if 'child' in spawn['event']:
            raise ValueError(f'{sub}: spawn tool links multiple children id={spawn_id}')
        agents[who].update(parent=spawn['who'], spawned_by=spawn['event']['id'])
        spawn['event']['child'] = who
    for ident, tool in tools.items():
        if tool['event']['class'] == 'spawn' and 'child' not in tool['event']:
            raise FileNotFoundError(f'{path}: missing subagent transcript for spawn tool={ident}')
    for agent in agents.values():
        seen, current = set(), agent['id']
        while current is not None:
            if current in seen:
                raise ValueError(f'{path}: cyclic subagent parent links agent={agent["id"]}')
            seen.add(current)
            current = agents[current]['parent']
        agent['events'].sort(key=lambda event: event['t0'])
    for agent in agents.values():
        testout.resolve(agent['events'])
    return dict(schema='sos-trace/full-1', harness='claude-code', run=dict(run), agents=list(agents.values()))
