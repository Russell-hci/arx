"""Thin git helpers: worktrees per candidate, editable-only commits, diffs."""
from __future__ import annotations

import io
import shutil
import subprocess
import tarfile
from pathlib import Path

from .config import STATE_DIRNAME

AUTHOR = ["-c", "user.name=arx", "-c", "user.email=arx@localhost",
          "-c", "commit.gpgsign=false"]


class GitError(RuntimeError):
    pass


def git(cwd: Path, *args: str, check: bool = True, input: bytes | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, input=input)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode(errors="replace").strip()


def is_repo(path: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "--git-dir"], cwd=path,
                          capture_output=True).returncode == 0


def is_repo_root(path: Path) -> bool:
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=path, capture_output=True, text=True)
    return r.returncode == 0 and Path(r.stdout.strip()).resolve() == Path(path).resolve()


def ensure_repo(root: Path) -> None:
    # The workspace must be its own repo: being nested inside some other repo (is_repo) is not
    # enough, or `git add -A` / commits would land in the enclosing repository.
    if not is_repo_root(root):
        git(root, "init", "-q", "-b", "main")
    gi = root / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    want = [f"{STATE_DIRNAME}/", ".arx_*", "__pycache__/"]
    missing = [w for w in want if w not in lines]
    if missing:
        gi.write_text("\n".join(lines + missing) + "\n")


def commit_all(root: Path, msg: str) -> str:
    git(root, "add", "-A")
    if git(root, "status", "--porcelain"):
        git(root, *AUTHOR, "commit", "-q", "-m", msg)
    return head(root)


def head(cwd: Path) -> str:
    return git(cwd, "rev-parse", "HEAD")


def short(commit: str | None) -> str:
    return (commit or "-------")[:7]


def resolve(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", ref + "^{commit}")


def add_worktree(root: Path, path: Path, branch: str, commit: str) -> Path:
    if path.exists():
        remove_worktree(root, path)
    git(root, "worktree", "add", "-q", "-f", "-B", branch, str(path), commit)
    return path


def remove_worktree(root: Path, path: Path) -> None:
    git(root, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    git(root, "worktree", "prune", check=False)


def changed_paths(wt: Path) -> list[str]:
    """All modified, deleted and untracked (non-ignored) paths in a worktree."""
    out = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all"], cwd=wt,
                         capture_output=True).stdout.decode(errors="replace")
    paths, parts, i = [], out.split("\0"), 0
    while i < len(parts):
        e = parts[i]
        if len(e) > 3:
            paths.append(e[3:])
            if e[0] in "RC":  # rename/copy: next field is the source path
                i += 1
                paths.append(parts[i])
        i += 1
    return paths


def commit_paths(wt: Path, include: list[str], exclude: list[str], msg: str) -> tuple[str | None, list[str]]:
    """Stage ONLY changed paths matching `include` and not `exclude`, then commit.
    Returns (commit or None if nothing changed, other changed paths that were dropped)."""
    from .config import matches
    keep, leftovers = [], []
    for p in changed_paths(wt):
        if matches(p, include) and not matches(p, exclude):
            keep.append(p)
        elif not p.startswith(".arx_") and "__pycache__" not in p:
            leftovers.append(p)
    commit = None
    if keep:
        git(wt, "add", "-A", "--", *keep)
        if git(wt, "diff", "--cached", "--name-only"):
            git(wt, *AUTHOR, "commit", "-q", "-m", msg)
            commit = head(wt)
    return commit, leftovers


def commit_editable(wt: Path, cfg: dict, msg: str) -> tuple[str | None, list[str]]:
    from .config import protected_patterns
    return commit_paths(wt, cfg["task"]["editable"], protected_patterns(cfg), msg)


def changed_files(root: Path, a: str, b: str) -> list[str]:
    return [l for l in git(root, "diff", "--name-only", a, b).splitlines() if l]


def diff(root: Path, a: str, b: str, max_chars: int = 30000) -> str:
    d = git(root, "diff", a, b)
    return d if len(d) <= max_chars else d[:max_chars] + "\n... (diff truncated)"


def numstat(root: Path, a: str, b: str) -> tuple[int, int]:
    add = rem = 0
    for line in git(root, "diff", "--numstat", a, b).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            add += int(parts[0]); rem += int(parts[1])
    return add, rem


def export_commit(root: Path, commit: str, dest: Path) -> Path:
    """Materialize a commit into dest (no .git)."""
    dest.mkdir(parents=True, exist_ok=True)
    data = subprocess.run(["git", "archive", "--format=tar", commit], cwd=root,
                          capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        # fully_trusted: our own commits; keeps symlinks to large external assets (checkpoints, data)
        if hasattr(tarfile, "fully_trusted_filter"):
            tf.extractall(dest, filter="fully_trusted")
        else:
            tf.extractall(dest)
    return dest


def set_branch(root: Path, name: str, commit: str) -> None:
    git(root, "branch", "-f", name, commit, check=False)
