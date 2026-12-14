"""Static reading of the commands agents run: which files a shell command or a Codex exec script
writes, which pytest runs it starts, and which repository copies it makes.

Nothing is executed; paths are normalized lexically, never resolved on the host. Shell parsing is best effort: literal
paths, same-command cd and an explicit workdir are honored; variables, globs and dynamic JS beyond the forms named in
extract() are not reconstructed. tests/fixtures/agent_commands.json holds real commands these functions are tested on.
"""
import ast
import json
import logging
import posixpath as pp
import re
import shlex

logger = logging.getLogger(__name__)
LITERAL = r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`$]*`)'''


def absolute(path, cwd='/work'):
    if not path or re.search(r'[$*?\[\]`]', path) or path.startswith('~'):
        return None
    result = pp.normpath(pp.join(cwd, path))
    return None if result.startswith('/dev/') else result


def shared_repo(path):
    m = re.match(r'^/work/repos/([^/]+)(?:/|$)', path or '')
    return '/work/repos/' + m[1] if m else None


def literal(value):
    try:
        return value[1:-1] if value.startswith('`') else ast.literal_eval(value)
    except (ValueError, SyntaxError):
        return None


def patch_paths(patch, cwd):
    return [p for raw in re.findall(r'^\*\*\* (?:(?:Update|Add|Delete) File|Move to): (.+)$', patch, re.M)
            if (p := absolute(raw.strip(), cwd))]


def python_writes(script):
    """Paths a Python script literally writes: open(path, 'w'/'a'/'x'/'+'), Path(path).write_text/write_bytes, also
    through a name bound to a string or to Path(string) (`p = "src/x.py"; open(p, "w")`, `f = Path(p); f.write_text`).
    Nothing is executed; other dynamic paths are not reconstructed."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return []
    names = {}

    def path_of(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return names.get(node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'Path' and node.args:
            return path_of(node.args[0])
        return None

    out = []
    for node in ast.walk(tree):  # breadth-first: module-level bindings come before the calls nested deeper
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            v = path_of(node.value)
            if v is not None:
                names.setdefault(node.targets[0].id, v)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == 'open' and node.args:
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == 'mode'), None)
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and any(c in mode.value for c in 'wax+'):
                if (v := path_of(node.args[0])):
                    out.append(v)
        if isinstance(node.func, ast.Attribute) and node.func.attr in ('write_text', 'write_bytes'):
            if (v := path_of(node.func.value)):
                out.append(v)
    return out


HEREDOC_RE = re.compile(r'<<-?\s*[\'"]?(\w+)[\'"]?[^\n]*\n(.*?)\n\1(?:\n|$)', re.S)
ASSIGN_RE = re.compile(r'^[A-Za-z_]\w*=')  # `SKIP_INTEGRATION=1 pytest ...`
WRAPPERS = ('uv', 'env', 'timeout', 'nohup', 'nice', 'time', 'xvfb-run')


def shell(command, cwd='/work', state=None):
    """Return edit paths, test descriptions and explicit repository copies. If `state` is a dict, its 'cwd'
    is set to the working directory after the command (Claude's Bash tool keeps it between calls)."""
    edits, tests, copies = [], [], []
    # Heredocs: their bodies are data (a Python script, a patch), not shell. Every body is cut out and analyzed on its
    # own below; the shell text around them, including everything after a terminator, is parsed (
    # before, only the text before the first heredoc was parsed, so a pytest run after `cat > f <<EOF ... EOF` was
    # missed).
    bodies, header, pos = [], '', 0
    for body in HEREDOC_RE.finditer(command):
        header += command[pos:body.start(2)]
        bodies.append(body[2])
        pos = body.end()
    header += command[pos:]
    script = '\n'.join(bodies)
    try:
        lexer = shlex.shlex(header, posix=True, punctuation_chars=';&|<>\n')
        lexer.whitespace = ' \t\r'
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        logger.warning('unparsed_shell command=%r', command[:100])
        return edits, tests, copies
    segments, part, sep = [], [], ';'
    for token in tokens + [';']:
        if token in (';', '&&', '||', '|', '&', '\n'):
            if part:
                segments.append((sep, part))
            part, sep = [], token
        else:
            part.append(token)
    for sep, words in segments:
        if words[0] == 'cd' and len(words) > 1:
            # `cd a || cd b`: the fallback runs only if the first cd failed; assume the first one worked
            if sep != '||':
                cwd = absolute(words[1], cwd) or cwd
            continue
        for i, word in enumerate(words[:-1]):
            if word in ('>', '>>', '&>'):
                p = absolute(words[i + 1], cwd)
                if p:
                    edits.append(p)
        # Cut at the first redirection; shlex splits `2>&1` into '2', '>&', '1', so a file-descriptor number
        # right before the redirection operator is cut too (it is not an argument).
        cut = next((i for i, w in enumerate(words) if w in ('>', '>>', '<', '<<', '>&', '&>', '>|')), len(words))
        if 0 < cut < len(words) and words[cut - 1].isdigit():
            cut -= 1
        clean = words[:cut]
        if not clean:
            continue
        # `nohup bash -c ...`, `FOO=1 sed -i ...`, `timeout 600 cp ...`: the command is the first word after them
        lead = 0
        while lead < len(clean) - 1 and (ASSIGN_RE.match(clean[lead]) or clean[lead] in WRAPPERS
                                         or (lead and clean[lead - 1] == 'timeout' and clean[lead][:1].isdigit())):
            lead += 1
        cmd = pp.basename(clean[lead])
        args = clean[lead + 1:]
        operands = [a for a in args if not a.startswith('-')]
        if cmd in ('cp', 'mv', 'rsync') and len(operands) >= 2:
            src, dest = absolute(operands[-2], cwd), absolute(operands[-1], cwd)
            recursive = cmd == 'rsync' or any(re.match(r'-.*[rRa]', a) for a in args if a.startswith('-'))
            if src and dest and shared_repo(src) and recursive:
                copies.append({'source': src, 'destination': dest})
            elif dest:
                edits.append(pp.join(dest, pp.basename(src)) if src and operands[-1].endswith('/') else dest)
                if cmd == 'mv' and src:
                    edits.append(src)
        if cmd == 'git' and 'worktree' in args and 'add' in args:
            idx = args.index('add')
            remaining = iter(args[idx + 1:])
            dest = None
            for arg in remaining:
                if arg in ('-b', '-B', '--reason'):
                    next(remaining, None)
                elif not arg.startswith('-'):
                    dest = arg
                    break
            root = cwd
            if '-C' in args:
                root = absolute(args[args.index('-C') + 1], cwd) or cwd
            if dest and shared_repo(root):
                copies.append({'source': shared_repo(root), 'destination': absolute(dest, cwd)})
        if cmd == 'tee':
            edits.extend(p for a in operands if (p := absolute(a, cwd)))
        if cmd in ('sed', 'perl') and any(re.match(r'-[^-]*i', a) or a.startswith('--in-place') for a in args):
            # Expressions follow -e or are the first non-option operand.
            files = operands[:]
            if files:
                files = files[1:]
            edits.extend(p for a in files if (p := absolute(a, cwd)))
        if cmd == 'patch' and operands:
            edits.extend(p for a in operands if not a.isdigit() and (p := absolute(a, cwd)))
        if cmd in ('patch', 'git') and script:
            strip = 1 if cmd == 'git' else 0
            for a in args:
                if re.fullmatch(r'-p\d+', a):
                    strip = int(a[2:])
            for raw in re.findall(r'^(?:---|\+\+\+) ([^\t\n]+)', script, re.M):
                if (p := absolute('/'.join(raw.split('/')[strip:]), cwd)):
                    edits.append(p)
        if cmd in ('bash', 'sh') and '-c' in args and args.index('-c') + 1 < len(args):
            # `bash -c '...'` / `nohup bash -c '...'`: the script is one token; parse it as a command of its own
            e, t, c = shell(args[args.index('-c') + 1], cwd)
            edits.extend(e)
            tests.extend(t)
            copies.extend(c)
        pytest = next((i for i, a in enumerate(clean) if pp.basename(a) == 'pytest'), None)
        if pytest is not None and (pytest == 0 or '-m' in clean[:pytest] or clean[0] in WRAPPERS
                                   or all(ASSIGN_RE.match(w) for w in clean[:pytest])):
            selection = clean[pytest + 1:]
            targeted, paths = False, []
            takes_value = {'-c', '--rootdir', '--confcutdir', '--basetemp', '--tb', '--color', '--durations',
                           '--junitxml', '-o', '--override-ini', '-n', '--maxfail', '--capture', '-p',
                           '--deselect', '--ignore', '--ignore-glob', '--run-optional'}
            # The repos' own full-suite commands (given to the agent) carry --deselect (flaky tests), --ignore and
            # --run-optional; these do not narrow a run to the tests of one bug, so they do not make it targeted.
            not_narrowing = ('--deselect', '--ignore', '--ignore-glob', '--run-optional')
            skip = False
            for arg in selection:
                if skip:
                    skip = False
                    continue
                if arg in takes_value:
                    skip = True
                elif arg.startswith(not_narrowing):
                    continue
                elif arg == '-k' or arg.startswith(('-k', '-m', '--lf', '--last-failed', '--ff', '--failed-first')):
                    targeted = True
                elif not arg.startswith('-'):
                    paths.append(absolute(arg.split('::')[0], cwd))
                    if '::' in arg or pp.basename(arg.rstrip('/')) not in ('tests', '.', ''):
                        targeted = True
            repo = next((shared_repo(p) for p in paths if shared_repo(p)), None) or shared_repo(cwd)
            tests.append({'repo': repo, 'cwd': cwd, 'kind': 'targeted' if targeted else 'full', 'command': command})
    for body in bodies:
        edits.extend(p for raw in python_writes(body) if (p := absolute(raw, cwd)))
    if state is not None:
        state['cwd'] = cwd
    return sorted(set(edits)), tests, copies


def _js_string(src, i):
    """(value, end) of the JS string literal starting at src[i] ('...', "..." or `...`); None if there is none. In a
    template literal each ${...} becomes X (its value is not known)."""
    q = src[i:i + 1]
    if q not in ('"', "'", '`'):
        return None
    j, out = i + 1, []
    while j < len(src):
        ch = src[j]
        if ch == '\\' and j + 1 < len(src):
            out.append(src[j:j + 2])
            j += 2
            continue
        if q == '`' and src.startswith('${', j):
            depth, j = 1, j + 2
            while j < len(src) and depth:
                depth += {'{': 1, '}': -1}.get(src[j], 0)
                j += 1
            out.append('X')
            continue
        if ch == q:
            raw = ''.join(out)
            if q == '`':
                return raw.replace('\\`', '`').replace('\\\\', '\\'), j + 1
            value = literal(q + raw + q)
            return (value if isinstance(value, str) else raw), j + 1
        out.append(ch)
        j += 1
    return None


def _js_object(src, i):
    """(text, end) of the balanced {...} starting at src[i], skipping braces inside strings."""
    depth, j = 0, i
    while j < len(src):
        if src[j] in '"\'`':
            s = _js_string(src, j)
            j = s[1] if s else j + 1
            continue
        depth += {'{': 1, '}': -1}.get(src[j], 0)
        j += 1
        if depth == 0:
            return src[i:j], j
    return None


def _js_value(src, i, names):
    """A string argument at src[i]: a literal, or a name bound earlier by const/let/var."""
    while i < len(src) and src[i] in ' \t\n':
        i += 1
    s = _js_string(src, i)
    if s:
        return s[0]
    m = re.match(r'[A-Za-z_$][\w$]*', src[i:])
    return names.get(m[0]) if m else None


def _js_fields(obj, names):
    fields = {}
    for m in re.finditer(r'["\']?\b(cmd|command|workdir|cwd)\b["\']?\s*(:)?', obj):
        if m[2]:
            v = _js_value(obj, m.end(), names)
        else:  # shorthand {cmd}: a name bound earlier
            v = names.get(m[1])
        if isinstance(v, str):
            fields.setdefault(m[1], v)
    return fields


EXEC_CALL_RE = re.compile(r'tools\.(exec_command|shell|apply_patch)\s*\(\s*')
HELPER_CALL_RE = re.compile(r'eval\(\s*load\(\s*["\'](\w+)["\']\s*\)\s*\)\s*\(\s*')
HELPER_STORE_RE = re.compile(r'store\(\s*["\'](\w+)["\']\s*,\s*')
BIND_RE = re.compile(r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*')


def extract(name, args, state=None):
    """Yield (tool, input) including code-mode nested calls. Codex's exec tool runs JavaScript: tools.exec_command /
    shell / apply_patch calls are read with their literal arguments; names bound by const/let/var to a literal are
    resolved; a helper stored with store("h", `async(cmd)=>...tools.exec_command({workdir:...,cmd})...`) and called as
    eval(load("h"))(`...`) yields that command (state keeps helpers across calls of one agent); ${...} in a template
    literal stands for an unknown value (X). Other dynamic JS is not reconstructed."""
    name = name.rsplit('.', 1)[-1]
    if name == 'exec' and isinstance(args, str):
        state = state if state is not None else {}
        helpers = state.setdefault('helpers', {})
        names = {}
        for m in BIND_RE.finditer(args):
            v = _js_value(args, m.end(), names)
            if isinstance(v, str):
                names[m[1]] = v
        for m in HELPER_STORE_RE.finditer(args):
            body = _js_value(args, m.end(), names)
            if isinstance(body, str):
                call = EXEC_CALL_RE.search(body)
                obj = _js_object(body, call.end()) if call and body[call.end():call.end() + 1] == '{' else None
                if call:
                    helpers[m[1]] = (call[1], _js_fields(obj[0], {}) if obj else {})
        for m in EXEC_CALL_RE.finditer(args):
            tool, i = m[1], m.end()
            if args[i:i + 1] == '{':
                obj = _js_object(args, i)
                if obj:
                    yield tool, _js_fields(obj[0], names)
            else:
                v = _js_value(args, i, names)
                if isinstance(v, str):
                    yield tool, v if tool == 'apply_patch' else {'cmd': v}
        for m in HELPER_CALL_RE.finditer(args):
            if m[1] in helpers:
                tool, fixed = helpers[m[1]]
                v = _js_value(args, m.end(), names)
                if isinstance(v, str):
                    yield tool, (v if tool == 'apply_patch' else dict({k: x for k, x in fixed.items() if k in ('workdir', 'cwd')}, cmd=v))
        return
    if isinstance(args, str) and name != 'apply_patch':
        try:
            args = json.loads(args)
        except ValueError:
            return
    yield name, args
