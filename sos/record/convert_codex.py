"""Convert kept Codex rollouts into the record-time full trace."""
import json
import re
from pathlib import Path

from . import commands, shellcmd, testout
from . import segments as segs
from .stats import codex_own_rows, ts


def _rows(path):
    rows = []
    # JSONL rows end at '\n' only (raw U+2028 inside strings; see convert_claude._rows)
    for n, line in enumerate(path.read_text().split('\n'), 1):
        if line.strip():
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f'{path}:{n}: invalid JSON: {exc}') from exc
            if not isinstance(row, dict):
                raise ValueError(f'{path}:{n}: expected JSON object')
            rows.append(row)
    if not rows:
        raise ValueError(f'{path}: empty log')
    return rows


def _time(row, path):
    try:
        return ts(row['timestamp'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'{path}: missing or invalid timestamp') from exc


SHELL_TOOLS = ('exec_command', 'shell', 'local_shell_call', 'container.exec')
ARRAY_MAP = re.compile(r'\[((?:\s*(?:`[^`]*`|"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\s*,?)+)\s*\]\s*\.map\(', re.S)
STRING = re.compile(r'`([^`]*)`|"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'')


CONST = re.compile(r'\b(?:const|let|var)\s+(\w+)\s*=\s*(?:`([^`$]*)`|"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\')')


def _expand_templates(js):
    """Substitute template placeholders: `${name}` of a string constant defined in the script becomes its value;
    any other `${expr}` (possibly holding nested template strings) becomes the placeholder PH, so the array's elements stay intact
    and a command such as `${base} tests/... ${opts}` is classified by its real text."""
    consts = {m.group(1): next(g for g in m.groups()[1:] if g is not None) for m in CONST.finditer(js)}
    out, i = [], 0
    while i < len(js):
        if js.startswith('${', i):
            depth, j = 1, i + 2
            while j < len(js) and depth:
                depth += {'{': 1, '}': -1}.get(js[j], 0)
                j += 1
            expr = js[i + 2:j - 1].strip()
            out.append(consts.get(expr, PH))
            i = j
        else:
            out.append(js[i])
            i += 1
    return ''.join(out)


def _array_commands(js):
    """Code-mode exec often runs `[cmd1, cmd2, ...].map(async cmd => tools.exec_command({cmd, ...}))` under
    Promise.allSettled: the shell commands are the array's string elements, run concurrently."""
    out = []
    for m in ARRAY_MAP.finditer(_expand_templates(js or '')):
        for s in STRING.finditer(m.group(1)):
            out.append(next(g for g in s.groups() if g is not None))
    return out


def _has_cmd(inp):
    if isinstance(inp, dict):
        c = inp.get('cmd', inp.get('command'))
        return bool(c) and isinstance(c, (str, list))
    return isinstance(inp, (str, list)) and bool(inp)


def _resolve(extracted, args):
    """Replace shell calls whose command is a runtime variable by the array's commands (one event each, same
    measured interval, so record time treats them as parallel); else mark them unresolved (class shell)."""
    out, arr = [], None
    for tool, inp in extracted:
        nm = tool.rsplit('.', 1)[-1]
        if nm in SHELL_TOOLS and not _has_cmd(inp):
            if arr is None:
                arr = _array_commands(args if isinstance(args, str) else '')
            if arr:
                out.extend((nm, {'cmd': c}) for c in arr)
                arr = []
            else:
                out.append(('unresolved_shell', None))
        else:
            out.append((tool, inp))
    return out



def _code_calls(js, extracted):
    """Add poll calls in source order, expanding literal numeric map inputs."""
    calls = iter(extracted)
    out = []
    pattern = re.compile(r'tools\.(exec_command|shell|apply_patch|write_stdin)\s*\(')
    for match in pattern.finditer(js):
        name = match.group(1)
        if name != 'write_stdin':
            mapped_commands = _array_commands(js[:match.start()])
            count = len(mapped_commands) if mapped_commands and re.search(r'\]\s*\.map\s*\([^\[]*$', js[:match.start()], re.S) else 1
            for _ in range(count):
                try:
                    out.append(next(calls))
                except StopIteration:
                    break
            continue
        obj_start = js.find('{', match.end())
        obj = commands._js_object(js, obj_start) if obj_start >= 0 else None
        field = re.search(r'\bsession_id\s*:\s*(\d+)', obj[0]) if obj else None
        if field:
            out.append(('write_stdin', {'session_id': int(field.group(1))}))
            continue
        prefix = js[:match.start()]
        mapped = re.search(r'\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]\s*\.map\s*\([^\[]*$', prefix, re.S)
        if not mapped:  # `const ids=[1,2]; ... ids.map(session_id => tools.write_stdin(...))`
            var = re.search(r'\b(\w+)\s*\.map\s*\([^\[]*$', prefix, re.S)
            if var:
                mapped = re.search(r'\b(?:const|let|var)\s+' + re.escape(var.group(1)) +
                                   r'\s*=\s*\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]', js)
        if mapped:
            out.extend(('write_stdin', {'session_id': int(n)}) for n in re.findall(r'\d+', mapped.group(1)))
        else:
            out.append(('write_stdin', {}))
    out.extend(calls)
    return out


CELL_RE = re.compile(r'Script running with cell ID (\w+)')


def _text(row):
    output = (row.get('payload') or {}).get('output')
    if isinstance(output, list):
        return ''.join(i.get('text', '') for i in output if isinstance(i, dict))
    return output if isinstance(output, str) else ''


def _cell_completions(rows):
    """cell id -> the first function_call_output of a wait on that cell that reports 'Script completed'."""
    waits, done = {}, {}
    for row in rows:
        p = row.get('payload') or {}
        if p.get('type') == 'function_call' and p.get('name', '').rsplit('.', 1)[-1] == 'wait':
            try:
                cell = json.loads(p.get('arguments') or '{}').get('cell_id')
            except json.JSONDecodeError:
                cell = None
            if cell is not None:
                waits[p.get('call_id')] = str(cell)
        elif p.get('type') == 'function_call_output' and p.get('call_id') in waits:
            cell = waits[p['call_id']]
            if cell not in done and _text(row).startswith('Script completed'):
                done[cell] = row
    return done


def _process_ends(rows):
    """Codex logs each shell process's end as event_msg item_completed (CommandExecution): process id, command,
    started_at_ms, completed_at_ms. This is the authoritative end of a background process."""
    out = []
    for row in rows:
        p = row.get('payload') or {}
        item = p.get('item') or {}
        if row.get('type') == 'event_msg' and p.get('type') == 'item_completed' and item.get('type') == 'CommandExecution' \
                and p.get('completed_at_ms') and p.get('started_at_ms'):
            cmd = item.get('command')
            cmd = cmd[-1] if isinstance(cmd, list) and cmd else cmd
            out.append({'pid': str(item.get('process_id')), 'cmd': cmd, 'start': p['started_at_ms'] / 1000,
                        'end': p['completed_at_ms'] / 1000, 'used': False,
                        'output': item.get('aggregated_output') or '', 'exit_code': item.get('exit_code')})
    return out


PH = '\x1f'  # placeholder for an unresolved `${expr}` of a template command (cannot occur in a real command)


def _template_match(command, text):
    """Whether text is the template command with each placeholder standing for any text. Linear: the literal parts
    must appear in order, the first at the start and the last at the end (a regex with one lazy group per placeholder
    backtracked exponentially on long commands)."""
    parts = command.split(PH)
    if len(parts) == 1:
        return command == text
    if not (text.startswith(parts[0]) and text.endswith(parts[-1])) or len(text) < len(parts[0]) + len(parts[-1]):
        return False
    pos, end = len(parts[0]), len(text) - len(parts[-1])
    for mid in parts[1:-1]:
        k = text.find(mid, pos, end)
        if k < 0:
            return False
        pos = k + len(mid)
    return True


def _apply_process_ends(events, proc, origin, slack=2.0):
    """Give every shell/test call its process's real end from item_completed, matched by process id (handle), else
    by identical command, else by command pattern (template placeholders), the process starting within the call's
    interval (+-slack s). A process that ended by the time the call returned ran in the foreground; one that ended
    later ran in the background and the call ends when the process does. Unmatched calls keep what pairing gave."""
    calls = [e for e in events if e['kind'] == 'tool' and e['class'] in ('test', 'shell')]
    by_pid = {p['pid']: p for p in proc}
    window = lambda e, p: e['t0'] - slack <= p['start'] - origin <= e['t1'] + slack
    hits = {}
    same = lambda e, p: isinstance(p['cmd'], str) and e.get('command') and _template_match(e['command'], p['cmd'])
    for e in calls:  # pass 1: process id, when the process ran this call's command
        p = by_pid.get(str(e['handle'])) if 'handle' in e else None
        if p is not None and not p['used']:
            if e.get('command') and not same(e, p):
                # pairing by output order went wrong (scripts print results in completion order): drop the handle
                e['handle_mismatch'] = e.pop('handle')
                continue
            p['used'] = True
            hits[id(e)] = p
    for exact in (True, False):  # pass 2: same command; pass 3: command pattern
        for e in calls:
            if id(e) in hits or not e.get('command'):
                continue
            p = next((p for p in proc if not p['used'] and window(e, p) and isinstance(p['cmd'], str)
                      and (p['cmd'] == e['command'] if exact else _template_match(e['command'], p['cmd']))), None)
            if p is not None:
                p['used'] = True
                hits[id(e)] = p
    for e in calls:
        p = hits.get(id(e))
        if p is None:
            continue
        end = p['end'] - origin
        if 'handle_mismatch' in e:  # its end came from the wrong process's polls: its own process decides
            e['t1'] = max(e['t0'], min(e['t1'], end))
        if end <= e['t1'] + slack and not e.get('completion_unknown'):
            e['background'] = False  # finished within its own call: the call's interval stands
        else:
            e['background'] = True
            e['t1'] = max(e['t0'], end)
        e['process_end'] = True
        e.pop('completion_unknown', None)
        whole = testout.parse(p.get('output'))
        if whole and whole['summaries']:  # the process's whole output beats pieces seen in chunks and polls
            e['out_tests'] = whole
        _not_reached(e, p.get('output'), p.get('exit_code'))


def _not_reached(event, output, exit_code, command=None):
    """A test call whose record shows the shell stopped before its pytest started ran no tests: class shell."""
    command = command if command is not None else event.get('command')
    if event['class'] == 'test' and shellcmd.tests_not_reached(command, output, exit_code):
        event['class'] = 'shell'
        event['tests_not_reached'] = True


def _json_values(text):
    """Every JSON object or array in a text, in order (outputs concatenate several, or mix them with plain text)."""
    dec, i, out = json.JSONDecoder(), 0, []
    while True:
        starts = [k for k in (text.find('{', i), text.find('[', i)) if k >= 0]
        if not starts:
            return out
        k = min(starts)
        try:
            value, end = dec.raw_decode(text, k)
        except json.JSONDecodeError:
            i = k + 1
            continue
        out.append(value)
        i = end


def _flatten_chunks(value):
    """Tool results: a chunk dict (has chunk_id), allSettled's {"status", "value"} wrapper, or a list of them."""
    if isinstance(value, list):
        return [c for v in value for c in _flatten_chunks(v)]
    if isinstance(value, dict):
        if 'status' in value and ('value' in value or 'reason' in value):
            return _flatten_chunks(value.get('value', {}))
        if 'chunk_id' in value:
            return [value]
    return []


def _chunks(result):
    output = result.get('payload', {}).get('output') if result else None
    if not isinstance(output, list):
        return []
    chunks = []
    for item in output:
        if not isinstance(item, dict) or item.get('type') != 'input_text':
            continue
        text = item.get('text', '')
        if text.startswith('Script completed') or text.startswith('Script running'):
            continue
        if text.lstrip().startswith('{}'):  # apply_patch's empty result opens the text it shares
            chunks.append({})
        for value in _json_values(text):
            chunks.extend(_flatten_chunks(value))
    return chunks

def _classify(name, args):
    name = name.rsplit('.', 1)[-1]
    if name == 'unresolved_shell':
        return 'shell', None
    if name in ('exec_command', 'shell', 'local_shell_call', 'container.exec'):
        command = args.get('cmd', args.get('command', '')) if isinstance(args, dict) else args
        if isinstance(command, list):
            command = command[-1] if len(command) >= 3 and command[-2] == '-c' else ' '.join(command)
        if not isinstance(command, str) or not command:
            raise ValueError(f'{name}: missing shell command')
        return ('test' if any(segs.scope(s) in ('test', 'file', 'full') for s in shellcmd.segments(command)) else 'shell', command)
    if name == 'apply_patch':
        return 'edit', None
    if name in ('spawn_agent', 'spawn'):
        return 'spawn', None
    if name in ('wait_agent', 'wait', 'write_stdin', 'poll', 'wait_for_agent'):
        return 'wait', None
    if any(x in name for x in ('read', 'search', 'glob', 'list')):
        return 'read', None
    return 'other', None


def convert(path: Path, run: dict) -> dict:
    path = Path(path)
    _rows(path / 'trajectory.jsonl')
    files = sorted((path / 'keep' / 'sessions').rglob('*.jsonl'))
    if not files:
        raise FileNotFoundError(f'{path}: missing Codex rollouts under keep/sessions')
    threads = []
    for file in files:
        rows = _rows(file)
        meta = next((r.get('payload') for r in rows if r.get('type') == 'session_meta'), None)
        if not isinstance(meta, dict) or not meta.get('id'):
            raise ValueError(f'{file}: missing session_meta id')
        threads.append((file, meta, codex_own_rows(rows)))
    mains = [x for x in threads if not (x[1].get('forked_from_id') or x[1].get('parent_thread_id'))]
    if len(mains) != 1:
        raise ValueError(f'{path}: expected one main Codex thread, found {len(mains)}')
    origin = _time(mains[0][2][0], mains[0][0])
    ids = {m['id']: ('main' if (f, m, rows) == mains[0] else m['id']) for f, m, rows in threads}
    agents, spawn_lookup = [], {}
    for file, meta, rows in sorted(threads, key=lambda x: x != mains[0]):
        aid = ids[meta['id']]
        parent_id = meta.get('forked_from_id') or meta.get('parent_thread_id')
        if parent_id and parent_id not in ids:
            raise ValueError(f'{file}: missing parent thread {parent_id}')
        agent = {'id': aid, 'parent': ids.get(parent_id), 'spawned_by': None, 'events': []}
        events, pending, outputs, state = agent['events'], [], {}, {}
        running = {}
        cell_done = _cell_completions(rows)
        proc = _process_ends(rows)
        previous = max(0.0, _time(rows[0], file) - origin)
        last_total = None
        for row in rows:
            p = row.get('payload') or {}
            typ = p.get('type')
            if row.get('type') == 'response_item' and typ in ('function_call_output', 'custom_tool_call_output', 'local_shell_call_output'):
                outputs[p.get('call_id')] = row
            elif row.get('type') == 'response_item' and typ in ('function_call', 'custom_tool_call', 'local_shell_call'):
                pending.append(row)
            elif row.get('type') == 'event_msg' and typ == 'token_count' and p.get('info'):
                info = p['info']
                total = info.get('total_token_usage')
                if total == last_total:
                    continue
                last_total = total
                usage = info.get('last_token_usage')
                if not isinstance(usage, dict) or 'output_tokens' not in usage:
                    raise ValueError(f'{file}: token_count missing last_token_usage output_tokens')
                end = _time(pending[0], file) - origin if pending else _time(row, file) - origin
                model = {'id': f'{aid}:m{sum(e["kind"] == "model" for e in events)}', 'kind': 'model', 't0': min(previous, end), 't1': end, 'output_tokens': usage['output_tokens']}
                if 'input_tokens' in usage:
                    model['input_tokens'] = usage['input_tokens']
                events.append(model)
                for call in pending:
                    q = call['payload']; name = q.get('name') or q['type']
                    args = q.get('arguments', q.get('input', q.get('action', {})))
                    extracted = list(commands.extract(name, args, state))
                    if not extracted and not (name.rsplit('.', 1)[-1] == 'exec' and isinstance(args, str) and 'tools.write_stdin' in args):
                        extracted = [(name, args)]
                    extracted = _resolve(extracted, args)
                    code_mode = name.rsplit('.', 1)[-1] == 'exec' and isinstance(args, str)
                    if code_mode:
                        extracted = _code_calls(args, extracted)
                    result = outputs.get(q.get('call_id'))
                    if code_mode and result is not None:
                        # a script that outlived its yield time reports "Script running with cell ID N"; its calls'
                        # results (and its real end) come from the later wait on that cell
                        cell = CELL_RE.match(_text(result))
                        if cell and cell.group(1) in cell_done:
                            result = cell_done[cell.group(1)]
                    start = _time(call, file) - origin
                    stop = _time(result, file) - origin if result else start
                    output = json.dumps(result.get('payload', {}).get('output', '')) if result else ''
                    chunks = _chunks(result) if code_mode else []
                    paired = code_mode and len(chunks) == len(extracted) and bool(extracted)
                    # a completed script that printed only text (e.g. `(await tools.exec_command(...)).output`) has no
                    # chunks; with no session id in its output, every call in it finished within the script
                    done_inline = (code_mode and not paired and not chunks and result is not None
                                   and _text(result).startswith('Script completed') and 'session_id' not in output)
                    for index, (tool, inp) in enumerate(extracted):
                        cls, command = _classify(tool, inp)
                        bg = cls == 'spawn' or bool(re.search(r'Process running with session ID|session_id|Script running with cell ID', output)) or bool(command and re.search(r'(?<![&])&(?![&>])', command))
                        event = {'id': f'{aid}:t{sum(e["kind"] == "tool" for e in events)}', 'kind': 'tool', 'class': cls, 't0': start, 't1': max(start, stop), 'issued_by': model['id'], 'background': bg}
                        if done_inline:
                            event['background'] = cls == 'spawn'
                        elif code_mode and not paired:
                            event['pairing_failed'] = True
                        if paired:
                            chunk = chunks[index]
                            piece = testout.parse(chunk.get('output'))
                            if tool == 'write_stdin':
                                handle = inp.get('session_id')
                                if piece and handle in running:
                                    running[handle]['out_tests'] = testout.merge(running[handle].get('out_tests'), piece)
                                if piece:
                                    event['out_tests'] = piece
                                event['polls'] = [handle] if handle is not None else []
                                event['observed_exit'] = [handle] if handle is not None and 'exit_code' in chunk else []
                                if handle in running and 'exit_code' in chunk:
                                    running.pop(handle)['t1'] = max(start, stop)
                            elif tool == 'exec_command':
                                if piece:
                                    event['out_tests'] = piece
                                if 'exit_code' in chunk:
                                    _not_reached(event, chunk.get('output'), chunk['exit_code'], command)
                                if 'exit_code' in chunk:
                                    event['background'] = False
                                elif 'session_id' in chunk:
                                    event['background'] = True
                                    event['handle'] = chunk['session_id']
                                    running[chunk['session_id']] = event
                        if command is not None:
                            event['command'] = command
                            if testout.redirects(command):
                                event['writes'] = testout.redirects(command)
                            # plain-text output belongs to this call alone (a non-code-mode call, or a script with
                            # one call that printed only text)
                            if 'out_tests' not in event and (not code_mode or (done_inline and len(extracted) == 1)):
                                whole = testout.parse(output)
                                if whole:
                                    event['out_tests'] = whole
                        elif tool == 'unresolved_shell':
                            event['command_unresolved'] = True
                        if cls == 'spawn':
                            try:
                                data = json.loads(args) if isinstance(args, str) else args
                            except json.JSONDecodeError as exc:
                                raise ValueError(f'{file}: invalid spawn arguments') from exc
                            spawn_lookup[(meta['id'], data.get('task_name'))] = event
                        events.append(event)
                previous = max([end] + [e['t1'] for e in events if e['kind'] == 'tool' and not e['background']])
                pending = []
        if pending:
            raise ValueError(f'{file}: tool calls without token_count')
        if not any(e['kind'] == 'model' for e in events):
            raise ValueError(f'{file}: missing model token counts')
        last = max((e['t1'] for e in events), default=previous)
        for event in running.values():
            event['t1'] = max(event['t0'], last)
            event['completion_unknown'] = True
        _apply_process_ends(events, proc, origin)
        testout.resolve(events)
        events.sort(key=lambda e: e['t0'])
        agents.append(agent)
    for file, meta, _ in threads:
        parent = meta.get('forked_from_id') or meta.get('parent_thread_id')
        if not parent:
            continue
        source = meta.get('source') or {}
        spawn = source.get('subagent', {}).get('thread_spawn', {}) if isinstance(source, dict) else {}
        name = spawn.get('agent_path', '').rsplit('/', 1)[-1]
        event = spawn_lookup.get((parent, name))
        if event is None:
            raise ValueError(f'{file}: cannot match child {name!r} to parent spawn')
        child = ids[meta['id']]
        event['child'] = child
        next(a for a in agents if a['id'] == child)['spawned_by'] = event['id']
    return {'schema': 'sos-trace/full-1', 'harness': 'codex', 'run': run, 'agents': agents}
