"""python -m sos: the command dispatch."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sos(*args):
    return subprocess.run([sys.executable, "-m", "sos", *args], cwd=ROOT, capture_output=True, text=True)


def test_usage_and_commands():
    r = sos()
    assert r.returncode == 2 and "commands:" in r.stdout
    assert sos("--help").returncode == 0
    for cmd in ("run", "rescore", "score"):
        r = sos(cmd, "--help")
        assert r.returncode == 0 and f"sos {cmd}" in r.stdout
    assert sos("nope").returncode == 2
