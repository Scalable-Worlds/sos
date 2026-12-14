"""JSONL rows end at '\\n' only: a raw U+2028 (or form feed) inside a string is part of the row (regression,
2026-12-10: an Opus transcript with a raw U+2028 in a tool call failed conversion)."""
import json

import pytest

from sos.record import convert_claude, convert_codex

ROWS = [{"type": "user", "timestamp": "2026-12-10T07:24:41.000Z", "message": {"content": "start"}},
        {"type": "assistant", "timestamp": "2026-12-10T07:24:42.508Z",
         "message": {"content": [{"type": "text", "text": "a b\x0cc d\x85e"}]}}]


@pytest.mark.parametrize("mod", [convert_claude, convert_codex])
def test_raw_unicode_line_separators_stay_inside_a_row(tmp_path, mod):
    path = tmp_path / "log.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ROWS) + "\n")
    rows = mod._rows(path)
    assert [r["type"] for r in rows] == ["user", "assistant"]
    assert rows[1]["message"]["content"][0]["text"] == "a b\x0cc d\x85e"
