"""Merge the fixed split's worker patches file by file with a three-way merge.

Each file a patch touches is merged on its own (a whole-patch `patch --fuzz=0` would reject every change of a worker
when another worker had edited the same lines):

  base   the task's start version of the file
  ours   the file in the tree merged so far
  theirs the worker's final version (its patch applied to base, which always applies: the patch was made from base)

  ours == theirs                     identical (both made the same change, or neither changed it)
  ours == base                       applied (theirs is taken)
  theirs == base                     unchanged (the patch touched the file without changing it in the end)
  both changed, `git merge-file` ok  merged
  otherwise                          conflict: ours is kept for that file, the rest of the patch still merges

Which items are fixed is then decided by the tests of the merged tree alone. A file that is added or deleted on one
side and changed differently on the other is a conflict.
"""
import shutil
import subprocess
from pathlib import Path

STATES = ("identical", "applied", "unchanged", "merged", "conflict")


def patch_files(patch: str) -> list:
    """Relative paths ("<repo>/<path>") a repos_relative patch touches, in order, from its +++ headers."""
    out = []
    for ln in patch.splitlines():
        if ln.startswith("+++ "):
            p = ln[4:].split("\t")[0].split(" ")[0]
            rel = p.split("/", 1)[1]
            if rel not in out:
                out.append(rel)
    return out


def _read(p: Path):
    return p.read_bytes() if p.is_file() else None


def worker_versions(base_repos: Path, patch: str, scratch: Path) -> dict:
    """{rel: the worker's final bytes, or None if it deleted the file}: the patch applied to copies of the base files."""
    tree = scratch / "theirs"
    shutil.rmtree(tree, ignore_errors=True)  # a fresh tree per patch: leftovers of the last one would collide
    files = patch_files(patch)
    for rel in files:
        if (base_repos / rel).is_file():
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base_repos / rel, tree / rel)
    tree.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["patch", "-p1", "--forward", "--fuzz=0", "--no-backup-if-mismatch", "-E", "-d", str(tree)],
                       input=patch, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"a worker patch does not apply to its own base tree (it was made from it): "
                           f"{(r.stdout + r.stderr)[-800:]}")
    return {rel: _read(tree / rel) for rel in files}


def merge_file(base, ours, theirs, scratch: Path):
    """-> (state, bytes to write or None to delete, or ... to leave ours)."""
    if ours == theirs:
        return "identical", ...
    if ours == base:
        return "applied", theirs
    if theirs == base:
        return "unchanged", ...
    if base is None or ours is None or theirs is None:
        return "conflict", ...
    d = scratch / "m"
    d.mkdir(parents=True, exist_ok=True)
    for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
        (d / name).write_bytes(data)
    r = subprocess.run(["git", "merge-file", "-p", str(d / "ours"), str(d / "base"), str(d / "theirs")],
                       capture_output=True)
    if r.returncode < 0 or r.returncode > 127:
        raise RuntimeError(f"git merge-file failed rc={r.returncode}: {r.stderr[-500:]!r}")
    return ("merged", r.stdout) if r.returncode == 0 else ("conflict", ...)


def merge_patch(merged_repos: Path, base_repos: Path, patch: str, scratch: Path) -> dict:
    """Merge one worker's patch into merged_repos file by file; -> {rel: state}."""
    theirs = worker_versions(base_repos, patch, scratch)
    out = {}
    for rel, t in theirs.items():
        target = merged_repos / rel
        state, data = merge_file(_read(base_repos / rel), _read(target), t, scratch)
        if data is None:
            target.unlink()
        elif data is not ...:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        out[rel] = state
    return out
