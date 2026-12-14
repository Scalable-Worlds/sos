"""sos/redact.py: identifiers and token-shaped strings go, the fields our converters read stay."""
import json

from sos import redact


def test_codex_session_meta_ids_are_removed_and_the_row_still_parses():
    row = {"timestamp": "2026-01-01T00:00:00Z", "type": "session_meta",
           "payload": {"id": "01a2-thread", "creator_account_id": "4f0c1b2a-1111-2222-3333-444455556666",
                       "creator_user_id": "user-AbCdEf123456", "session_id": "01a2-thread", "cwd": "/work"}}
    out = json.loads(redact.scrub(json.dumps(row)))
    assert out["payload"]["creator_account_id"] == redact.MARK and out["payload"]["creator_user_id"] == redact.MARK
    assert out["payload"]["id"] == "01a2-thread" and out["payload"]["session_id"] == "01a2-thread"


def test_fields_converters_use_are_kept():
    row = {"sessionId": "s1", "userType": "external", "agentId": "a1", "uuid": "u1", "message": {"id": "msg_1"},
           "toolUseResult": {"agentId": "a2"}}
    assert json.loads(redact.scrub(json.dumps(row))) == row


def test_token_formats_and_emails():
    text = ("key sk-ant-oat01-" + "A" * 40 + " or sk-or-v1-" + "b" * 64 + " and sk-proj-" + "c" * 40 +
            " jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U" +
            " Authorization: Bearer abcdefghijklmnopqrstuvwxyz123 mail someone@example.org")
    out = redact.scrub(text)
    for secret in ("A" * 40, "b" * 64, "c" * 40, "eyJhbGci", "abcdefghijklmnopqrstuvwxyz123", "someone@example.org"):
        assert secret not in out
    assert "Bearer [REDACTED]" in out


def test_value_pass_and_tree(tmp_path):
    f = tmp_path / "agent" / "sessions" / "r.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text('{"a": "plain-secret-value-xyz", "creator_account_id": "x"}\n')
    assert redact.redact_tree(tmp_path, values=["plain-secret-value-xyz"]) == 1
    assert "plain-secret-value-xyz" not in f.read_text() and '"creator_account_id": "[REDACTED]"' in f.read_text()


def test_escape_sequences_stay_valid_json():
    """Regression (sos Haiku run, 2026-12-07): an email right after an escape (\\n) used to take the escape's letter,
    leaving an invalid JSON escape. Redaction now works on decoded JSON strings."""
    row = {"type": "user", "message": {"content": "line one\nsomeone@example.org\tsk-ant-oat01-" + "Q" * 40}}
    for text in (json.dumps(row), json.dumps(row, ensure_ascii=False), json.dumps(row) + "\n" + json.dumps(row)):
        for line in redact.scrub(text).splitlines():
            out = json.loads(line)
            assert out["message"]["content"] == "line one\n[REDACTED]\t[REDACTED]"


def test_plain_text_after_backslash_keeps_the_escape():
    out = redact.scrub("not json: x \\nobody@example.org")
    assert out.count(redact.MARK) == 1 and "\\[REDACTED]" not in out
