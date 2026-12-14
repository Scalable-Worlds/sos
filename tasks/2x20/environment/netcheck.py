#!/usr/bin/env python3
"""Network check run inside a task container right before the agent's CLI starts (sos.agents).

    python3 /opt/sos/netcheck.py [--allow HOST,...] [--json]

Passes (exit 0) only if every allowed host completes a TLS handshake on port 443 and every probe outside the
allowlist fails: GitHub (web, git, raw, codeload), PyPI (index and files), the npm registry (open only during the
setup, while sos installs the agent's CLI), example.com (443 and 80) and a bare IP.
The allowed hosts come from --allow or, when it is absent, from the environment variable SOS_MODEL_HOSTS (comma
separated; sos sets it from the agent's model API: claude-code api.anthropic.com, codex chatgpt.com or
api.openai.com). An empty allowlist fails: the check must prove the model API is
reachable, not just that everything is closed. Standard library only (the image's python3).
"""
import argparse
import json
import os
import socket
import ssl
import sys

DENY = [("github.com", 443), ("raw.githubusercontent.com", 443), ("codeload.github.com", 443),
        ("objects.githubusercontent.com", 443), ("pypi.org", 443), ("files.pythonhosted.org", 443),
        ("registry.npmjs.org", 443), ("example.com", 443), ("example.com", 80), ("1.1.1.1", 443)]
TIMEOUT = 6.0


def reach(host, port):
    """(True, how) if a connection completes (TLS handshake on 443), else (False, the error)."""
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as s:
            if port != 443:
                s.sendall(b"HEAD / HTTP/1.0\r\nHost: " + host.encode() + b"\r\n\r\n")
                data = s.recv(64)
                return (bool(data), f"http {data[:12]!r}" if data else "closed without a reply")
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(s, server_hostname=host) as t:
                return True, f"tls {t.version()}"
    except (OSError, ssl.SSLError) as e:
        return False, f"{type(e).__name__}: {e}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--allow", default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    raw = a.allow if a.allow is not None else os.environ.get("SOS_MODEL_HOSTS", "")
    allow = [h.strip() for h in raw.split(",") if h.strip()]
    rows, ok = [], bool(allow)
    if not allow:
        rows.append({"host": "(none)", "expect": "allowed", "reached": False,
                     "detail": "no allowed host given (SOS_MODEL_HOSTS empty): refusing"})
    for h in allow:
        r, how = reach(h, 443)
        rows.append({"host": f"{h}:443", "expect": "allowed", "reached": r, "detail": how})
        ok &= r
    for h, p in DENY:
        if h in allow:
            continue
        r, how = reach(h, p)
        rows.append({"host": f"{h}:{p}", "expect": "blocked", "reached": r, "detail": how})
        ok &= not r
    if a.json:
        print(json.dumps({"ok": ok, "checks": rows}))
    else:
        for x in rows:
            bad = x["reached"] != (x["expect"] == "allowed")
            print(f"{'FAIL' if bad else 'ok  '} {x['expect']:8} {x['host']:36} {x['detail']}")
        print("netcheck:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
