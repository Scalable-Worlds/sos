"""pytest result summaries in terminal text an agent saw.

Two forms occur in the four repos (tests/fixtures/pytest_output holds real output of each repo: pass, fail, a
failing subtest, a collection error; plain and -q):
- pytest's own final line, with or without the `=` border:
  "==== 3 failed, 120 passed, 2 skipped in 9.81s (0:00:09) ====" / "3 failed, 120 passed in 9.81s" /
  "1 error in 0.52s" / "no tests ran in 0.01s"
- pytest-pretty's block (pydantic installs the plugin), which replaces that line:
  "Results (55.86s):" followed by one "   23 failed" line per outcome.

Used by sos.record.testout.
When a repo with another summary format is added, add its fixtures and extend this module.
"""
import re
from dataclasses import dataclass

# pytest's outcome words (terminal summary and pytest-pretty), as in pytest 9.x and its subtests support
_WORD = (r"(?:(?:subtests )?(?:passed|failed|skipped|xfailed|xpassed)|deselected|warnings?|errors?|rerun)")
_COUNT = rf"\d+ {_WORD}"
# not anchored to a line start: a Codex tool output can hold the summary inside JSON-escaped text
LINE_RE = re.compile(rf"(?<![\w.])(?P<counts>{_COUNT}(?:, {_COUNT})*|no tests ran) in (?P<s>\d+(?:\.\d+)?)s\b")
PRETTY_RE = re.compile(rf"Results \((?P<s>\d+(?:\.\d+)?)s\):[ \t]*\n(?P<counts>(?:[ \t]+{_COUNT}[ \t]*(?:\n|$))+)")
PAIR_RE = re.compile(rf"(\d+) ({_WORD})")
FAILING = ("failed", "error", "errors", "subtests failed")


@dataclass(frozen=True)
class Summary:
    pos: int  # offset in the text
    counts: dict  # outcome word -> number, e.g. {"failed": 3, "passed": 120}
    seconds: float

    @property
    def failing(self) -> bool:
        """Some test failed or errored (a collection error counts: CI is red)."""
        return any(self.counts.get(k, 0) > 0 for k in FAILING)


def summaries(text: str) -> list:
    """Every pytest result summary in `text`, in order."""
    text = text.replace("\\n", "\n")  # JSON-escaped output; positions only order the summaries
    out = []
    for rx in (LINE_RE, PRETTY_RE):
        for m in rx.finditer(text):
            counts = {w.strip(): int(n) for n, w in PAIR_RE.findall(m.group("counts"))}
            out.append(Summary(m.start(), counts, float(m.group("s"))))
    return sorted(out, key=lambda s: s.pos)


def has_summary(text: str) -> bool:
    return bool(summaries(text))
