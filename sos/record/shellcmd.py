"""Which pytest invocations a shell command runs, read from the command and its record (record time).

Two converter fixes (Sol 4x8/4x16 check, 2026-12-08):

- `segments(command)`: segs.segments, but `|`, `;`, `&`, newlines and the word pytest inside a quoted argument do
  not count, so `ps ... | rg 'python|pytest tests'` or `pkill -f "pytest tests"` is not a pytest run. A quoted shell
  script (`bash -c '...'`, `eval "..."`) and a quoted assignment (`T="... pytest ..."`) keep the segment parser's reading.
- `tests_not_reached(command, output, exit_code)`: the record shows the shell stopped before any pytest of the command
  started. Two cases: a git command chained with `&&` before every pytest failed (exit code 128, git's `fatal:`
  line; the task repos are not git repositories), or a `pkill -f PATTERN` before the first pytest matched the
  command's own shell and killed it (exit code above 128). In both cases the output shows no pytest output.
"""
import re

from . import segments as segs
from . import testout

_PH = {"|": "\x01", ";": "\x02", "&": "\x03", "\n": "\x04"}
_PYTEST_PH = "\x05ytest"
_SHELL_ARG = re.compile(r"(?:^|\s)(?:-[A-Za-z]*c|eval)\s*$")  # the quote that follows is a shell script
_EXIT = re.compile(r"\A\s*(?:Error: )?Exit code (\d+)")
_FATAL = re.compile(r"^fatal: ", re.M)
_SKIP = ("echo", "grep", "#", "cat", "sed", "ls", "which")  # the segment parser's parts that name pytest but do not run it


def mask(command):
    """The command with heredoc bodies removed and, inside each quoted argument that is not a shell script or an
    assignment, the operators and the word pytest replaced by placeholders. Unbalanced quotes: no masking."""
    command = segs.HEREDOC.sub("<<HEREDOC", command)
    out, i, n = [], 0, len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        if ch in "'\"":
            j = i + 1
            while j < n and command[j] != ch:
                j += 2 if (ch == '"' and command[j] == "\\") else 1
            if j >= n:
                return command
            body, pre = command[i + 1:j], "".join(out)
            if not _SHELL_ARG.search(pre) and not pre.endswith("="):
                body = "".join(_PH.get(c, c) for c in body).replace("pytest", _PYTEST_PH)
            out.append(ch + body + ch)
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def unmask(text):
    for k, v in _PH.items():
        text = text.replace(v, k)
    return text.replace(_PYTEST_PH, "pytest")


def segments(command):
    """segs.segments(command) without the pytest segments that sit inside quoted arguments."""
    return [unmask(s) for s in segs.segments(mask(command))]


def exit_code_of(text):
    """The exit code a Claude/Qoder Bash result states ("Exit code N" first), else 0 (the tool states only nonzero
    codes)."""
    m = _EXIT.match(text or "")
    return int(m.group(1)) if m else 0


def _words(piece):
    """The words of a pipeline piece without leading `(`/`{` and VAR=value assignments."""
    toks = segs.tokens(piece.strip().lstrip("({ ").strip())
    while toks and re.match(r"^\w+=", toks[0]):
        toks = toks[1:]
    return toks


def _runs_pytest(piece):
    for part in piece.split("|"):
        p = part.strip().lstrip("({ ").rstrip(")} ").strip()
        if segs.PYTEST.search(p) and not p.startswith(_SKIP):
            return True
    return False


def tests_not_reached(command, output, exit_code):
    if not command or not exit_code or testout.parse(output or ""):
        return False
    pieces = segs.PIPELINE.split(mask(command))
    cmds, seps = pieces[0::2], [""] + pieces[1::2]  # seps[k]: the operator before cmds[k]
    tests = [k for k, c in enumerate(cmds) if _runs_pytest(c)]
    if not tests:
        return False
    if exit_code == 128 and _FATAL.search(output or ""):
        def blocked(k):
            j = k
            while seps[j] == "&&":
                j -= 1
                if "|" not in cmds[j] and _words(cmds[j])[:1] == ["git"]:
                    return True
            return False
        if all(blocked(k) for k in tests):
            return True
    if exit_code > 128:
        for c in cmds[:tests[0]]:
            w = _words(c)
            if w[:1] == ["pkill"] and "-f" in w and len(w) > 2:
                pattern = unmask(w[-1])
                try:
                    hit = re.search(pattern, command) is not None
                except re.error:
                    hit = pattern in command
                if hit:
                    return True
    return False
