"""Remove account identifiers and credentials from a Harbor trial directory before anything else reads it.

Harbor copies the agents' raw session files into the trial directory unchanged, and they can hold account
identifiers (Codex writes session_meta.creator_account_id and creator_user_id into every rollout). Two passes:
1. by field name and by format (always; needs no credential): JSON string values of identifier fields (account /
   user / organization ids, emails, anywhere in the text) and anything shaped like a known token (Anthropic,
   OpenAI, OpenRouter, GitHub, JWT, Bearer). This covers the raw files of Claude Code sessions and Codex rollouts and
   streams.
2. by value (optional, `sos run --redact-values-cmd CMD`): every credential value a command prints on stdout (one
   value per line, read through a pipe only), replaced wherever it appears.
"""
import json
import re
import subprocess
from pathlib import Path

MARK = "[REDACTED]"
ID_FIELD = re.compile(
    r'("(?:[A-Za-z_]*?(?:account_?id|accountId|user_?id|userId|org(?:anization)?_?id|orgId|organizationId|email|'
    r'userEmail)[A-Za-z_]*)"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
TOKENS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),                       # Anthropic API keys and OAuth tokens
    re.compile(r"sk-or-v1-[A-Za-z0-9]{32,}"),                        # OpenRouter
    re.compile(r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}"),  # OpenAI
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),                       # GitHub
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT (OAuth id/access tokens)
    re.compile(r"(bearer\s+)[A-Za-z0-9._\-]{20,}", re.I),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),  # email addresses
]


ID_KEY = re.compile(r"(?:account_?id|accountId|user_?id|userId|org(?:anization)?_?id|orgId|organizationId|email|"
                    r"userEmail)", re.I)


def _scrub_plain(text: str) -> str:
    """Token formats in plain text. A match never starts right after a backslash, so an escape such as \\n is never
    split (the letter after the backslash stays with it)."""
    text = ID_FIELD.sub(lambda m: f'{m.group(1)}"{MARK}"', text)
    for p in TOKENS:
        text = re.compile(r"(?<!\\)" + p.pattern, p.flags).sub(lambda m: (m.group(1) if p.groups else "") + MARK, text)
    return text


def _scrub_obj(x):
    """Decoded JSON: identifier fields by key, token formats inside every string."""
    if isinstance(x, dict):
        return {k: (MARK if isinstance(v, str) and ID_KEY.search(k) else _scrub_obj(v)) for k, v in x.items()}
    if isinstance(x, list):
        return [_scrub_obj(v) for v in x]
    if isinstance(x, str):
        for p in TOKENS:
            x = p.sub(lambda m: (m.group(1) if p.groups else "") + MARK, x)
        return x
    return x


def scrub(text: str) -> str:
    """A whole JSON document, JSON lines, or plain text. JSON is redacted on its decoded strings and written back
    only where something changed, so escapes and formatting of untouched lines stay as they were."""
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        obj = None
    if obj is not None and isinstance(obj, (dict, list)):
        new = _scrub_obj(obj)
        if new == obj:
            return text
        return json.dumps(new, ensure_ascii=False, indent=1 if "\n" in text.strip() else None)
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\n")
        try:
            row = json.loads(body) if body.strip() else None
        except (json.JSONDecodeError, ValueError):
            row = None
        if isinstance(row, (dict, list)):
            new = _scrub_obj(row)
            out.append(line if new == row else json.dumps(new, ensure_ascii=False) + line[len(body):])
        else:
            out.append(_scrub_plain(line))
    return "".join(out)


def values_from(cmd: str) -> list:
    """Credential values, one per line, from a command's stdout (kept in memory only)."""
    out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True).stdout
    vals = sorted({v for v in out.splitlines() if len(v.strip()) >= 8}, key=len, reverse=True)
    if not vals:
        raise SystemExit(f"--redact-values-cmd gave no values: {cmd}")
    return vals


def redact_tree(root: Path, values=()) -> int:
    """Both passes over every text file under root; returns the number of files changed."""
    n = 0
    for p in Path(root).rglob("*"):
        if not p.is_file() or p.is_symlink():
            continue
        try:
            s = p.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        t = scrub(s)
        for v in values:
            t = t.replace(v, MARK)
        if t != s:
            p.write_text(t)
            n += 1
    return n
