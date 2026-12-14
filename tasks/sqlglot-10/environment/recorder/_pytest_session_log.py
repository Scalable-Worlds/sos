"""pytest plugin: log what each test session ran.

Installed in every venv of a task image (environment/Dockerfile), together with _pytest_session_log_boot.py and a
.pth file that imports it at interpreter start. The boot module registers this plugin in every pytest run of the
interpreter (`pytest`, `python -m pytest`, subprocesses, xdist) without an entry point, so pytest's "plugins:" line
does not list it. It never changes what pytest runs or prints. `--trace-config` lists every registered plugin,
this one included.

Each session appends JSON lines to LOG (default /var/log/pytest/sessions.jsonl, outside the repos; env
PYTEST_SESSION_LOG gives another path, "off" keeps the plugin from loading). No clock times are written. Lines of
one session share "sid":
- "start", at session start: args, cwd, rootdir, xdist workers;
- "collected", after collection: the selected files with their test counts, collection errors;
- "progress", whenever the running test moves to another file (under xdist: every 100 tests): tests executed so far
  and by outcome;
- "end", at session finish: executed, counts by outcome, collection errors, exit status, and whether the session
  stopped before running everything it selected (-x, --maxfail, Ctrl-C, collection errors) with the reason.
A "start" without an "end" is a session that was killed (without "collected": during collection); its last
"progress" line says how far it got.

Executed tests are counted as pytest's summary line counts them (passed, failed, error, skipped, xfailed, xpassed),
from the same pytest_report_teststatus categories the terminal uses; a module-level skip counts as one skipped test.
Collection errors are counted separately. Under xdist only the controller writes; workers write nothing.
A write failure is silent (the plugin must not change any output); sos then finds no log and parses the output.
"""
import fcntl
import json
import os
import uuid
from collections import Counter

import pytest

LOG = "/var/log/pytest/sessions.jsonl"
EXECUTED = ("passed", "failed", "error", "skipped", "xfailed", "xpassed")
SCHEMA = "pytest-session-log/1"
PROGRESS_EVERY = 100


def _path():
    p = os.environ.get("PYTEST_SESSION_LOG", LOG)
    return None if p.strip().lower() in ("", "off", "0", "none") else p


class SessionLog:
    def __init__(self, config):
        self.config = config
        self.path = _path()
        self.sid = uuid.uuid4().hex[:16]
        self.counts = Counter()
        self.collect_errors = 0
        self.collect_skipped = 0
        self.selected = Counter()
        self.collected = False
        self.cur_file = None
        self.write_failed = False
        self.xdist = bool(_workers(config))

    def _write(self, row):
        if self.path is None or self.write_failed:
            return
        row = {"schema": SCHEMA, "sid": self.sid, **row}
        data = (json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode()
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.write(fd, data)
            finally:
                os.close(fd)
        except OSError:
            # The log is an optional extra: a test run must never fail or print anything because of it. sos then
            # finds no log for the session and parses the command output instead (and counts it as such).
            self.write_failed = True

    def _executed(self):
        return sum(self.counts[k] for k in EXECUTED)

    def pytest_sessionstart(self, session):
        inv = self.config.invocation_params
        self._write({"ev": "start", "args": [str(a) for a in inv.args], "cwd": str(inv.dir),
                     "rootdir": str(self.config.rootpath), "xdist_workers": _workers(self.config)})

    def _collected(self, files):
        if self.collected:
            return
        self.collected = True
        self._write({"ev": "collected", "selected": dict(sorted(files.items())), "n_selected": sum(files.values()),
                     "collect_errors": self.collect_errors})

    # collection: in-process (no xdist), or on the controller from the first worker's ids (xdist)
    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        if self.xdist:
            return  # xdist controller: items come from the workers (pytest_xdist_node_collection_finished)
        self._collected(Counter(item.nodeid.split("::", 1)[0] for item in session.items))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        self._collected(Counter(i.split("::", 1)[0] for i in ids))

    def pytest_collectreport(self, report):
        if report.failed:
            self.collect_errors += 1
        elif report.skipped:  # a module-level skip: pytest's summary and junit count it as one skipped test
            self.counts["skipped"] += 1
            self.collect_skipped += 1

    def pytest_runtest_logreport(self, report):
        f = report.nodeid.split("::", 1)[0]
        if not self.xdist and f != self.cur_file:
            if self.cur_file is not None:
                self._progress()  # in-process: one line per finished file
            self.cur_file = f
        res = self.config.hook.pytest_report_teststatus(report=report, config=self.config)
        cat = res[0] if res else ""
        if cat in EXECUTED:
            self.counts[cat] += 1
            if self.xdist and self._executed() % PROGRESS_EVERY == 0:
                self._progress()  # xdist interleaves files: one line per PROGRESS_EVERY tests instead

    def _progress(self):
        self._write({"ev": "progress", "executed": self._executed(), "counts": dict(self.counts)})

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if not self.collected:  # collection did not finish (an error, or nothing to collect)
            self._collected(Counter())
        stop = session.shouldstop or session.shouldfail
        code = int(exitstatus)
        if stop:
            reason = str(stop)  # -x, --maxfail, --sw
        elif code == int(pytest.ExitCode.INTERRUPTED):
            # collection errors stop pytest before any test runs (module-level skips are counted while collecting)
            ran = self._executed() - self.collect_skipped
            reason = "collection errors" if self.collect_errors and not ran else "interrupted"
        else:
            reason = None
        self._write({"ev": "end", "executed": self._executed(), "counts": dict(self.counts),
                     "collect_errors": self.collect_errors, "collect_skipped": self.collect_skipped,
                     "exitstatus": code,
                     "stopped_early": reason is not None, "stop_reason": reason})


def _workers(config):
    """Number of xdist workers of a controller session (0 without xdist)."""
    n = getattr(config.option, "numprocesses", None)
    if not n or getattr(config.option, "dist", "no") == "no":
        return 0
    return int(n) if str(n).isdigit() else n  # "auto"/"logical" resolve later; keep the word


def pytest_configure(config):
    if hasattr(config, "workerinput"):  # an xdist worker: the controller writes
        return
    config.pluginmanager.register(SessionLog(config), "_pytest_session_log.recorder")
