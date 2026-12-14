"""Pytest segments of one Bash command: heredoc bodies removed, split at && || ; | and newlines, the parts that call
pytest kept (with leading VAR=value assignments and wrappers such as timeout), output redirections dropped."""
import re
import shlex

HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?=\n|$)", re.S)
SPLIT = re.compile(r"&&|\|\||;|\n|\|")
PYTEST = re.compile(r"(^|[\s/])pytest(\s|$)|-m\s+pytest(\s|$)")
REDIR = re.compile(r"^\d?(>>?|<)(&\d+)?$|^\d?>>?\S+$|^&>\S*$|^\d?>&\d$")


def tokens(p):
    try:
        return shlex.split(p)
    except ValueError:
        return p.split()


PIPELINE = re.compile(r"(&&|\|\||;|\n|(?<![&>|<0-9])&(?![&>]))")


def parts(command):
    """[(part, background)]: the command split into pipelines at && || ; newline and a lone &, each pipeline split
    at |; every part of a pipeline that ends with a lone & is in the background (`pytest ... | tail &`)."""
    body = HEREDOC.sub("<<HEREDOC", command)
    pieces = PIPELINE.split(body)
    out = []
    for k in range(0, len(pieces), 2):
        sep = pieces[k + 1] if k + 1 < len(pieces) else ""
        for part in pieces[k].split("|"):
            out.append((part, sep == "&"))
    return out


def _pytest_parts(command):
    for part, bg in parts(command):
        p = part.strip().lstrip("({ ").rstrip(")} ").strip()
        if not PYTEST.search(p) or p.startswith(("echo", "grep", "#", "cat", "sed", "ls", "which")):
            continue
        yield p, bg or tokens(p)[-1:] == ["&"] or p.endswith("&")


def segments(command):
    out = []
    for p, _ in _pytest_parts(command):
        toks, keep, skip = tokens(p), [], False
        for t in toks:
            if skip:
                skip = False
                continue
            if t == "&":
                continue
            if REDIR.match(t):
                skip = t in (">", ">>", "1>", "2>", "<", "&>", "1>>", "2>>")
                continue
            keep.append(t)
        out.append(shlex.join(keep))
    return out


TAKES = {"-c", "--rootdir", "--tb", "-n", "--maxfail", "-p", "--deselect", "--ignore", "--ignore-glob",
         "--run-optional", "-o", "--durations", "--junitxml", "--color", "--capture", "-m", "--basetemp", "-W",
         "--timeout", "-r"}


def scope(seg):
    toks = tokens(seg)
    i = next((k for k, t in enumerate(toks) if t.endswith("pytest")), None)
    if i is None:
        return None
    rest = toks[i + 1:]
    if any(t in ("--collect-only", "--co") for t in rest):
        return "collect"
    if any(t == "-k" or (t.startswith("-k") and len(t) > 2) or t in ("--lf", "--last-failed") for t in rest):
        return "test"
    skip, paths = False, []
    for t in rest:
        if skip:
            skip = False
            continue
        if t in TAKES:
            skip = True
        elif not t.startswith("-"):
            paths.append(t)
    if any("::" in p for p in paths):
        return "test"
    narrow = [p for p in paths if p.rstrip("/").split("/")[-1] not in ("tests", ".", "")]
    return "file" if narrow else "full"


def shell_background(command):
    """Per pytest segment of segments(command): True when the shell ran it in the background (its pipeline ends with &)."""
    return [bg for _, bg in _pytest_parts(command)]


def xdist(seg):
    """True when the invocation runs tests in parallel processes (pytest-xdist -n N / -n auto, N > 1)."""
    toks = tokens(seg)
    for k, t in enumerate(toks):
        v = toks[k + 1] if t == "-n" and k + 1 < len(toks) else t[2:] if t.startswith("-n") and len(t) > 2 and t[2:].isalnum() else \
            t.split("=", 1)[1] if t.startswith("--numprocesses=") else None
        if v is not None:
            return v == "auto" or (v.isdigit() and int(v) > 1)
    return False


def klass(seg):
    """Replay class part of one invocation: scope, plus "-xdist" when it runs in parallel processes."""
    sc = scope(seg)
    return sc + ("-xdist" if sc in ("full", "file", "test") and xdist(seg) else "")


VENV = re.compile(r"/opt/venvs/([\w.-]+)/bin/")


def where(seg, t):
    """(repo, cwd) of a pytest segment. The interpreter path /opt/venvs/<repo>/bin names the repo; the cwd tracking
    of vmstats.shell misses a `cd` after a backgrounded command, so the attributed repo can be wrong (11 of 611)."""
    m = VENV.search(seg)
    if not m:
        return t["repo"], t["cwd"]
    repo = "/work/repos/" + m.group(1)
    cwd = t["cwd"] if t["cwd"] and (t["cwd"] == repo or t["cwd"].startswith(repo + "/")) else repo
    return repo, cwd


def files(seg):
    """The test files a file-scope segment names (positional args ending in .py, node ids cut at ::)."""
    return tuple(sorted({t.split("::")[0] for t in seg.split() if not t.startswith("-") and (t.endswith(".py") or ".py::" in t)}))


WAIT_CMD = re.compile(r"\b(wait|pgrep)\b")


def waited_in_call(command):
    """Per pytest segment: True when a later part of the same command waits (`wait`, a pgrep loop)."""
    ps = parts(command)
    out = []
    for k, (part, _) in enumerate(ps):
        p = part.strip().lstrip("({ ").rstrip(")} ").strip()
        if not PYTEST.search(p) or p.startswith(("echo", "grep", "#", "cat", "sed", "ls", "which")):
            continue
        out.append(any(WAIT_CMD.search(q) for q, _ in ps[k + 1:]))
    return out
