"""Standard durations of test commands for record time: the executed-count rule.

A test command's record duration is its pytest start-up and collection overhead plus the number of tests it executed
times the mean per-test time of the files it selected, both from the task's standard test table
(tasks/<task>/tests/std_tests.json, measured on an idle machine). The executed count comes from the command's own
pytest summary (or the pytest session log, sos.pytest_record); without one, the tests the invocation selects.
pytest-xdist runs use the table's measured parallel overhead and factor.
"""
import json
import re
import shlex
from collections import defaultdict
from pathlib import Path

from . import shellcmd, testout
from .segments import scope, segments, where, xdist  # noqa: F401 (segments: used by check_traces)

VALUE_OPTS = {"-k", "-m", "-p", "-c", "-o", "-n", "--deselect", "--ignore", "--ignore-glob", "--rootdir", "--tb",
              "--maxfail", "--junitxml", "--durations", "--confcutdir", "--basetemp", "--log-level", "-W",
              "--run-optional", "--dist", "--numprocesses", "--timeout", "--color", "--capture", "-r"}
EARLY_STOP_LONG = ("--exitfirst", "--sw", "--stepwise", "--sx", "--stepwise-skip")
SHORT_WITH_VALUE = set("kmpcornW")  # pytest short options that take a value: the rest of a combined flag is it
SLOT_CPUS = 4  # an agent container's CPUs: xdist workers beyond this run no faster


def _tokens(seg):
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def parse_invocation(seg):
    """One pytest invocation's selection: paths (node ids kept), --ignore paths, --deselect ids, the -k and -m
    expressions, and whether it can stop early (-x, --maxfail, --stepwise; also -x inside combined short flags)."""
    toks = _tokens(seg)
    start = next((i + 1 for i, t in enumerate(toks) if t == "pytest" or t.endswith("/pytest") or t == "py.test"),
                 len(toks))
    out = {"paths": [], "ignored": [], "deselect": [], "k": None, "m": None, "early_stop": False}
    i = start
    while i < len(toks):
        t = toks[i]
        val = toks[i + 1] if i + 1 < len(toks) else ""
        if t in ("&&", "||", ";", "|") or t.startswith(">") or t.startswith("2>"):
            break
        if t in EARLY_STOP_LONG or t.startswith("--maxfail"):
            out["early_stop"] = True
            if t == "--maxfail":
                i += 2
                continue
        elif t.startswith("-") and not t.startswith("--") and len(t) > 1 and t[1] not in SHORT_WITH_VALUE:
            # combined short flags (-xvs, -qx): -x anywhere before a value-taking letter
            for ch in t[1:]:
                if ch in SHORT_WITH_VALUE:
                    break
                if ch == "x":
                    out["early_stop"] = True
        if t in VALUE_OPTS:
            if t == "--ignore":
                out["ignored"].append(val.rstrip("/"))
            elif t == "--deselect":
                out["deselect"].append(val)
            elif t == "-k":
                out["k"] = val
            elif t == "-m":
                out["m"] = val
            i += 2
            continue
        if t.startswith("--ignore="):
            out["ignored"].append(t.split("=", 1)[1].rstrip("/"))
        elif t.startswith("--deselect="):
            out["deselect"].append(t.split("=", 1)[1])
        elif t.startswith("-k") and len(t) > 2:
            out["k"] = t[2:]
        elif not t.startswith("-"):
            out["paths"].append(t.rstrip("/") if "::" not in t else t)
        i += 1
    return out


def _selection(seg):
    """(selected paths, ignored paths) of one pytest invocation (node ids cut at ::)."""
    inv = parse_invocation(seg)
    return [p.split("::")[0].rstrip("/") for p in inv["paths"]], inv["ignored"]


def keyword_match(expr, keywords):
    """pytest's -k: and / or / not / parentheses over case-insensitive substrings of the test's keywords."""
    toks = re.findall(r"\(|\)|[^\s()]+", expr)
    pos = 0
    low = [k.lower() for k in keywords]

    def atom():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "(":
            v = disj()
            pos += 1  # ')'
            return v
        if t == "not":
            return not atom()
        return any(t.lower() in k for k in low)

    def conj():
        nonlocal pos
        v = atom()
        while pos < len(toks) and toks[pos] == "and":
            pos += 1
            v = atom() and v
        return v

    def disj():
        nonlocal pos
        v = conj()
        while pos < len(toks) and toks[pos] == "or":
            pos += 1
            v = conj() or v
        return v

    return disj()


WRAPPERS = {"timeout", "env", "nice", "stdbuf", "time", "nohup", "setsid", "xargs"}


def is_pytest_run(seg):
    """The segment runs pytest itself (python -m pytest, pytest, py.test), not a program that only names it (`rg
    pytest`, `pgrep -af pytest`, `ps ... | grep pytest`)."""
    toks = _tokens(seg)
    i = 0
    while i < len(toks):
        t = toks[i]
        if "=" in t and not t.startswith("-") or t in WRAPPERS:
            i += 1
            if t == "timeout":  # timeout [-s SIG | --signal=SIG | -k DUR | --kill-after=DUR | --foreground] DURATION
                while i < len(toks) and toks[i].startswith("-"):
                    i += 2 if toks[i] in ("-s", "-k", "--signal", "--kill-after") else 1
                i += 1  # the duration
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(toks):
        return False
    prog = toks[i].rsplit("/", 1)[-1]
    if prog in ("pytest", "py.test"):
        return True
    # python -m pytest, also with the interpreter in a shell variable (`P=/opt/venvs/black/bin/python; $P -m pytest`)
    return (prog.startswith("python") or toks[i].startswith("$")) and toks[i + 1:i + 3] == ["-m", "pytest"]


XDIST_APPROX = {"2": "4", "3": "4", "6": "8", "16": "8"}  # unmeasured -n values use the nearest measured one


def xdist_entry(table, n):
    """(table entry, source) for xdist -n n: source "measured", "approx_from_4" / "approx_from_8" (-n 2 and 3 use the
    -n 4 factor, -n 6 and 16 the -n 8 factor), or (None, None) when neither is in the table."""
    xs = table.get("xdist") or {}
    if n in xs:
        return xs[n], "measured"
    base = XDIST_APPROX.get(n)
    if base and base in xs:
        return xs[base], f"approx_from_{base}"
    return None, None


def _xdist_n(seg):
    """The -n value of an xdist invocation as the tables key it ("8", "auto")."""
    toks = seg.split()
    for k, tk in enumerate(toks):
        if tk == "-n" and k + 1 < len(toks):
            return toks[k + 1]
        if tk.startswith("--numprocesses="):
            return tk.split("=", 1)[1]
        if tk.startswith("-n") and len(tk) > 2 and tk[2:].isalnum():
            return tk[2:]
    return None


def _workers(seg):
    toks = seg.split()
    for k, t in enumerate(toks):
        v = toks[k + 1] if t == "-n" and k + 1 < len(toks) else t.split("=", 1)[1] if t.startswith("--numprocesses=") \
            else t[2:] if t.startswith("-n") and t[2:].isdigit() else None
        if v is not None:
            return SLOT_CPUS if v == "auto" else max(1, min(int(v), SLOT_CPUS)) if v.isdigit() else 1
    return 1


EARLY_CONSUMERS = ("head", "less", "more")


def _split_outside_quotes(text, seps):
    """Split text at any of seps that is not inside single or double quotes (longest separators first)."""
    out, cur, i, q = [], [], 0, None
    seps = sorted(seps, key=len, reverse=True)
    while i < len(text):
        ch = text[i]
        if q:
            if ch == q:
                q = None
            cur.append(ch)
            i += 1
            continue
        if ch in "'\"":
            q = ch
            cur.append(ch)
            i += 1
            continue
        sep = next((s for s in seps if text.startswith(s, i)), None)
        if sep and not (sep == "|" and text.startswith("||", i)):
            out.append("".join(cur))
            cur = []
            i += len(sep)
            continue
        cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out


def early_consumer(command, seg):
    """True when the pytest invocation's output goes into a program that can exit before pytest ends (`| head`,
    `| sed ...q`, `grep -m N`, `| less`, `awk ... exit`): pytest then dies of a broken pipe at its next write (exit
    3), so it did not run its whole selection."""
    for part in _split_outside_quotes(command, ("&&", "||", ";", "\n")):
        if seg.strip()[:60] not in part:
            continue
        stages = [s.strip() for s in _split_outside_quotes(part, ("|",))][1:]
        for st_ in stages:
            words = _tokens(st_)
            prog = words[0].rsplit("/", 1)[-1] if words else ""
            if prog in EARLY_CONSUMERS:
                return True
            if prog == "sed" and any(re.search(r"(^|[;}/0-9\s])q\b|\bq$", w) for w in words[1:]):
                return True
            if prog in ("grep", "rg", "egrep") and any(w in ("-m", "--max-count") or w.startswith("-m") and w[2:].isdigit()
                                                       or w.startswith("--max-count=") for w in words[1:]):
                return True
            if prog == "awk" and "exit" in st_:
                return True
    return False


class CountedStandard:
    """Record duration of a test command = start-up and collection overhead +
    executed tests x mean per-test time of the selected files (std_tests/<bundle>.json).

    Executed tests: the summary line of the call's own output (or of a log file only this call wrote, testout.resolve).
    Without one: the tests the invocation selects (node ids, -k, --deselect), flag "selected"; when the output went
    straight into a reader that can exit early (| head, sed q, grep -m) the source is marked "selected_early_reader";
    with an early-stop option (-x, --maxfail, --stepwise) or -m, "undetermined" (still the selected count).
    --collect-only and a collection error: the overhead only.
    pytest-xdist (-n N): the table's parallel overhead for N + the single-process test part x the measured parallel
    factor (parallel full - parallel overhead) / (single-process full - single-process overhead); without a measured
    factor for N the call is priced None and flagged "xdist_factor_missing".
    """
    uses_counts = True

    def __init__(self, tables: dict):
        """tables: {task: its standard test table (tasks/<task>/tests/std_tests.json)}."""
        self.tables = dict(tables)
        if not self.tables:
            raise ValueError("no standard test tables given")

    @classmethod
    def from_tasks(cls, task_dirs: dict):
        """{task: task folder} -> the standard of those tasks, from each folder's tests/std_tests.json."""
        tables = {}
        for task, d in task_dirs.items():
            f = Path(d) / "tests" / "std_tests.json"
            if not f.is_file():
                raise FileNotFoundError(f"{f}: the task ships no standard test table")
            tables[task] = json.loads(f.read_text())
        return cls(tables)

    def _repo(self, bundle, seg, cwd):
        t = self.tables.get(bundle)
        if t is None:
            raise KeyError(f"no standard test table for task {bundle}")
        repo = where(seg, cwd)[0]
        name = repo.rsplit("/", 1)[-1] if repo else None
        if name not in t["repos"]:
            if len(t["repos"]) != 1:
                return None, None
            name = next(iter(t["repos"]))
        return name, t["repos"][name]

    @staticmethod
    def _norm(p, cwd_rel):
        if p.startswith("/work/repos/"):
            return p.replace("/work/repos/", "", 1).split("/", 1)[-1] if p.count("/") > 3 else ""
        return str(Path(cwd_rel, p)) if cwd_rel else p

    def selection(self, table, seg, cwd_rel):
        """(selected files {file: entry}, number of selected tests or None when not determinable, invocation)."""
        inv = parse_invocation(seg)
        paths = [self._norm(p, cwd_rel) for p in inv["paths"]] or [""]
        ignored = [self._norm(p, cwd_rel) for p in inv["ignored"]]
        inside = lambda f, p: p in ("", ".") or f == p or f.startswith(p.rstrip("/") + "/")
        files = {f: v for f, v in table["files"].items()
                 if any(inside(f, p.split("::")[0]) for p in paths) and not any(inside(f, i) for i in ignored)}
        if inv["m"] is not None or any("tests" not in v for v in files.values()):
            return files, None, inv  # markers are not in the table
        desel = {self._norm(d, cwd_rel) for d in inv["deselect"]}
        n = 0
        for f, v in files.items():
            mods = [x for x in Path(f).parts]
            for name in v["tests"]:
                tid = f"{f}::{name}" if name else f
                ids = [p for p in paths if "::" in p and p.split("::")[0] == f]
                if ids and not any(tid == p or tid.startswith(p + "::") or tid.startswith(p + "[") for p in ids):
                    continue
                if any(tid == d or tid.startswith(d + "::") or tid.startswith(d + "[") for d in desel):
                    continue
                if inv["k"] and not keyword_match(inv["k"], [*mods, *name.split("::")]):
                    continue
                n += 1
        return files, n, inv

    def segment_seconds(self, bundle, seg, cwd, summary, progress, flags, command="", visible=None):
        name, table = self._repo(bundle, seg, cwd)
        if table is None:
            flags["test_repo_unknown"] += 1
            return None
        repo_dir = f"/work/repos/{name}"
        rel = cwd["cwd"][len(repo_dir) + 1:] if cwd["cwd"] and cwd["cwd"].startswith(repo_dir + "/") else ""
        files, n_sel, inv = self.selection(table, seg, rel)
        n_files = sum(v["n"] for v in files.values())
        mean = (sum(v["total_s"] for v in files.values()) / n_files) if n_files else table["mean_s"]
        if not n_files:
            flags["test_files_not_in_table"] += 1
        overhead, factor = table["overhead_s"], 1.0
        if xdist(seg):
            x, source = xdist_entry(table, _xdist_n(seg))
            if not x:
                flags["xdist_factor_missing"] += 1
                return None
            flags[f"xdist_factor_{source}"] += 1
            overhead, factor = x["overhead_s"], x["factor"]
        if "--collect-only" in seg.split() or "--co" in seg.split():
            flags["test_collect_only"] += 1
            return overhead
        bound = n_sel if n_sel is not None else n_files or table["n_tests"]
        n_run = testout.executed(summary) if summary is not None else None
        if n_run is not None and n_run > 1.1 * bound + 5:
            # more tests than the invocation selects: the output also shows another run's summary (a `cat` or
            # `tail` of some log in the same command), so it is not this invocation's
            flags["summary_implausible"] += 1
            n_run = None
        if n_run is not None:
            flags["test_counted"] += 1
        else:
            n_run = bound
            if inv["early_stop"] or n_sel is None:
                flags["undetermined"] += 1  # early stop (or -m) without a summary: the selected count, an upper bound
            elif early_consumer(command, seg):
                flags["selected_early_reader"] += 1  # | head, sed q, grep -m straight after pytest
            else:
                flags["selected"] += 1
        return overhead + n_run * mean * factor

    def command(self, bundle, command, measured=None, event=None):
        m = re.search(r"cd\s+(/work/repos/[\w.-]+(?:/[\w./-]*)?)", command)
        cwd = {"repo": m.group(1) if m else None, "cwd": m.group(1) if m else "/work"}
        # quote-aware: a pytest inside a quoted pattern (`rg 'pytest tests'`) is not an invocation (shellcmd)
        segs = [s for s in shellcmd.segments(command) if scope(s) is not None and is_pytest_run(s)]
        if not segs:  # names pytest but runs no tests (`ps ... | rg pytest`, `tail` of a log): not a test run
            return 0.0, ["not_a_test_run"]
        out = (event or {}).get("out_tests") or {}
        summ = out.get("summaries") or []
        # one summary per invocation that runs tests, in order (--collect-only prints none); a single one takes the
        # last summary its output shows
        runs = [s for s in segs if not ({"--collect-only", "--co"} & set(s.split()))]
        mapped = ([summ[-1]] if len(runs) == 1 and summ else summ[:len(runs)] if len(summ) >= len(runs) else [])
        by_seg = dict(zip(map(id, runs), mapped))
        per_seg = [by_seg.get(id(s)) for s in segs]
        flags = defaultdict(int)
        total = 0.0
        for k, seg in enumerate(segs):
            s = per_seg[k] if k < len(per_seg) else None
            prog = out.get("progress") if len(segs) == 1 else None
            vis = out.get("visible") if len(segs) == 1 else None
            v = self.segment_seconds(bundle, seg, cwd, s, prog, flags, command, vis)
            if v is None:
                return None, [k for k, n in flags.items() for _ in range(n)]
            total += v
        return total, [k for k, n in flags.items() for _ in range(n)]

    def full_suite(self, bundle, repos):
        """One full-suite pass of the task (the fixed split's final check): overhead + every test, summed over repos."""
        t = self.tables[bundle]
        return sum(t["repos"][r]["overhead_s"] + t["repos"][r]["total_s"] for r in repos)
