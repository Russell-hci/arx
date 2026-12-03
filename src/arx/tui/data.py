"""Non-UI helpers for the TUI: recent runs, directory discovery, fuzzy matching and size
estimates. No Textual imports, so everything here is plain, testable and safe to call from
worker threads. Run state is read through `State` and workspace rules through `cli`, so the
TUI never re-implements what `arx start` / `arx watch` already do."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import cli
from ..config import CONFIG_NAME, STATE_DIRNAME
from ..state import State

HUGE_FILES = 50_000                 # warn before copying more than this many files…
HUGE_BYTES = 2 * 1024 ** 3          # …or more than ~2 GB
SCAN_DEPTH = 4                      # git repo discovery under ~
SCAN_SKIP = {"Library", "Applications", "node_modules", "__pycache__", "site-packages", "Pictures",
             "Music", "Movies", "Photos", "go", "target", "dist", "build", *cli.SKIP_DIRS}
REPO_CACHE_TTL = 15 * 60
Never = Callable[[], bool]


def _never() -> bool:
    return False


# ------------------------------------------------------------------ small store (~/.arx/tui.json)
def _store_path() -> Path:
    return cli.HOME / "tui.json"


def load_store() -> dict:
    try:
        return json.loads(_store_path().read_text())
    except (OSError, ValueError):
        return {}


def save_store(data: dict) -> None:
    try:
        cli.HOME.mkdir(parents=True, exist_ok=True)
        tmp = _store_path().with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, _store_path())
    except OSError:
        pass


def remember_dir(path: Path) -> None:
    store = load_store()
    dirs = [str(path)] + [d for d in store.get("recent_dirs", []) if d != str(path)]
    store["recent_dirs"] = dirs[:20]
    save_store(store)


# ------------------------------------------------------------------ formatting
def tilde(path: Path | str) -> str:
    p = str(path)
    for h in {str(Path.home()), os.path.realpath(Path.home())}:   # macOS: /var → /private/var
        if p == h or p.startswith(h + os.sep):
            return "~" + p[len(h):]
    return p


def shorten(text: str, width: int) -> str:
    """Trim the middle of a path, keeping its last segment readable."""
    if len(text) <= width:
        return text
    keep = max(1, width - 1)
    tail = text[text.rfind("/"):] if "/" in text else ""
    if len(tail) >= keep - 3:
        return "…" + text[-(keep):]
    head = keep - len(tail)
    return text[:head] + "…" + tail


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def ago(t: float | None) -> str:
    if not t:
        return "—"
    s = max(0, time.time() - t)
    for lim, div, unit in ((60, 1, "s"), (3600, 60, "m"), (86400, 3600, "h"), (86400 * 60, 86400, "d")):
        if s < lim:
            return f"{int(s // div)}{unit} ago"
    return time.strftime("%Y-%m-%d", time.localtime(t))


# ------------------------------------------------------------------ fuzzy matching
_BOUNDARY = "/-_. "


def fuzzy(query: str, text: str) -> tuple[int, list[int]] | None:
    """Subsequence match (case-insensitive). Returns (score, matched positions) or None.
    Rewards consecutive runs, word/path boundaries and matches in the last path segment.
    Tries every word-boundary start, so `alsol` prefers `…/alpha-solver` over stray letters
    earlier in a long path."""
    q = query.lower().replace(" ", "")
    if not q:
        return 0, []
    t = text.lower()
    tail = t.rfind("/") + 1
    starts = {0, tail} | {j for j in range(len(t)) if t[j] == q[0] and (j == 0 or t[j - 1] in _BOUNDARY)}
    best = None
    for start in sorted(starts):
        m = _greedy(q, t, start, tail)
        if m and (best is None or m[0] > best[0]):
            best = m
    return (best[0] * 100 - len(text), best[1]) if best else None


def _greedy(q: str, t: str, i: int, tail: int) -> tuple[int, list[int]] | None:
    pos, score, last = [], 0, -2
    for ch in q:
        j = t.find(ch, i)
        if j < 0:
            return None
        bonus = 1
        if j == last + 1:
            bonus += 6
        if j == 0 or t[j - 1] in _BOUNDARY:
            bonus += 5
        if j >= tail:
            bonus += 3
        score += bonus
        pos.append(j)
        last, i = j, j + 1
    return score, pos


# ------------------------------------------------------------------ recent runs
@dataclass
class RunInfo:
    path: Path
    name: str
    status: str          # running | stopped | crashed
    phase: str
    gain: str
    last: float | None
    request: str


def registry() -> list[Path]:
    try:
        return [Path(p) for p in json.loads(cli.REGISTRY.read_text())]
    except (OSError, ValueError):
        return []


def run_info(ws: Path) -> RunInfo | None:
    sd = ws / STATE_DIRNAME
    if not sd.is_dir():
        return None
    st = State(sd)
    s = st.data
    phase = s.get("phase") or "new"
    status = "running" if st.running_pid() else "crashed" if phase in ("crashed", "failed") else "stopped"
    if not s.get("champion") or not s.get("promotions"):
        gain = "—"
    elif s.get("engine") == "judge":
        gain = f"{s.get('promotions', 0)} promoted"
    else:
        gain = f"{float(s.get('cum_gain') or 0) * 100:+.2f}%"
    times = [p.stat().st_mtime for p in (st.events_path, st.path) if p.exists()]
    req = ws / "REQUEST.md"
    try:
        request = req.read_text().strip().splitlines()[0][:120] if req.exists() else ""
    except (OSError, IndexError):
        request = ""
    return RunInfo(ws, ws.name, status, phase, gain, max(times) if times else None, request)


def recent_runs(limit: int = 30) -> list[RunInfo]:
    out = []
    for ws in registry()[:limit]:
        try:
            info = run_info(ws)
        except OSError:
            info = None
        if info:
            out.append(info)
    return out


def config_exists() -> bool:
    from .. import profile
    return profile.CONFIG.exists()


def claude_missing() -> bool:
    return shutil.which("claude") is None


# ------------------------------------------------------------------ directory discovery
def recent_dirs() -> list[Path]:
    """Folders used before: the TUI's own history, then the parents of registered workspaces
    (`arx start` builds the workspace next to the materials)."""
    seen, out = set(), []
    for d in [*load_store().get("recent_dirs", []), *(str(p.parent) for p in registry())]:
        d = os.path.realpath(d)
        if d not in seen and os.path.isdir(d):
            seen.add(d)
            out.append(Path(d))
    return out


def cached_repos() -> tuple[list[Path], bool]:
    """(git repos under ~ from the cache, cache is fresh)."""
    store = load_store()
    repos = [Path(os.path.realpath(p)) for p in store.get("repos", []) if os.path.isdir(p)]
    return repos, time.time() - float(store.get("repos_at") or 0) < REPO_CACHE_TTL


def scan_repos(root: Path | None = None, depth: int = SCAN_DEPTH, cancelled: Never = _never,
               budget_s: float = 12.0, on_found: Callable[[Path], None] | None = None) -> list[Path]:
    """Breadth-first search for git repositories, depth-limited, skipping dot-folders and
    heavy system/vendor folders. Does not descend into a repo once found."""
    root = root or Path.home()
    found, frontier, t0 = [], [(root, 0)], time.time()
    while frontier and not cancelled() and time.time() - t0 < budget_s:
        d, lvl = frontier.pop(0)
        try:
            with os.scandir(d) as it:
                entries = [e for e in it if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        if any(e.name == ".git" for e in entries) and d != root:
            d = Path(os.path.realpath(d))
            found.append(d)
            if on_found:
                on_found(Path(d))
            continue
        if lvl < depth:
            frontier += [(Path(e.path), lvl + 1) for e in sorted(entries, key=lambda e: e.name.lower())
                         if not e.name.startswith((".", "arx-")) and e.name not in SCAN_SKIP]
    if not cancelled() and root == Path.home():
        store = load_store()
        store["repos"], store["repos_at"] = [str(p) for p in found], time.time()
        save_store(store)
    return found


def looks_like_path(q: str) -> bool:
    return q.startswith(("~", "/", "./", "../")) or q in (".", "..")


def complete_path(q: str, limit: int = 60) -> list[Path]:
    """Directories matching a typed path: `~/pro` lists folders in ~ fuzzy-matching `pro`."""
    raw = os.path.expanduser(q)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    if q.endswith("/") or q in ("~", ".", ".."):
        base, frag = raw, ""
    else:
        base, frag = os.path.dirname(raw), os.path.basename(raw)
    out: list[tuple[int, Path]] = []
    if os.path.isdir(raw):
        out.append((10 ** 9, Path(os.path.normpath(raw))))
    try:
        with os.scandir(base) as it:
            for e in it:
                if not e.is_dir() or (e.name.startswith(".") and not frag.startswith(".")):
                    continue
                m = fuzzy(frag, e.name)
                if m:
                    out.append((m[0], Path(os.path.normpath(e.path))))
    except OSError:
        pass
    out.sort(key=lambda x: -x[0])
    seen, res = set(), []
    for _, p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res[:limit]


# ------------------------------------------------------------------ preview
def is_risky_root(path: Path) -> bool:
    p = path.resolve()
    return p == Path.home().resolve() or p == Path(p.anchor)


def git_summary(path: Path) -> str:
    try:
        r = subprocess.run(["git", "-C", str(path), "status", "--porcelain=v1", "-b"], capture_output=True,
                           text=True, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return "git: unavailable"
    if r.returncode != 0:
        return "not a git repo (arx makes one in the workspace)"
    lines = r.stdout.splitlines()
    head = lines[0][3:] if lines and lines[0].startswith("## ") else "?"
    branch = head.split("...")[0].replace("No commits yet on ", "")
    ahead = head[head.find("[") + 1:head.find("]")] if "[" in head else ""
    changed = sum(1 for ln in lines[1:] if not ln.startswith("??"))
    untracked = sum(1 for ln in lines[1:] if ln.startswith("??"))
    bits = [f"branch {branch}"] + ([ahead] if ahead else [])
    bits.append("clean" if not changed and not untracked else
                ", ".join(x for x in (f"{changed} changed" if changed else "",
                                      f"{untracked} untracked" if untracked else "") if x))
    return " · ".join(bits)


def top_level(path: Path, limit: int = 12) -> tuple[list[tuple[str, bool]], int]:
    try:
        with os.scandir(path) as it:
            entries = [(e.name, e.is_dir()) for e in it]
    except OSError:
        return [], 0
    entries.sort(key=lambda x: (not x[1], x[0].startswith("."), x[0].lower()))
    return entries[:limit], len(entries)


def has_config(path: Path) -> bool:
    return (path / CONFIG_NAME).exists()


@dataclass
class Estimate:
    files: int = 0
    bytes: int = 0         # copied into the workspace
    linked: int = 0        # files over 20 MB: symlinked, not copied
    linked_bytes: int = 0
    truncated: bool = False
    done: bool = False

    @property
    def huge(self) -> bool:
        return self.files > HUGE_FILES or self.bytes > HUGE_BYTES

    def describe(self) -> str:
        more = "+" if self.truncated else ""
        s = f"{self.files:,}{more} files · {human_size(self.bytes)}{more}"
        if self.linked:
            s += f" · {self.linked} large file(s) linked ({human_size(self.linked_bytes)})"
        return s


def estimate(paths: list[Path], cancelled: Never = _never, progress: Callable[[Estimate], None] | None = None,
             cap: int = HUGE_FILES) -> Estimate:
    """What `make_workspace` would copy, using its own file walk (.gitignore, skipped folders,
    the 20 MB link threshold). Stops counting once past `cap` files: that is already "huge"."""
    est = Estimate()
    for src, _ in cli._iter_materials(paths):
        if cancelled():
            return est
        try:
            size = src.stat().st_size
        except OSError:
            continue
        est.files += 1
        if size > cli.BIG_FILE:
            est.linked += 1
            est.linked_bytes += size
        else:
            est.bytes += size
        if est.files > cap or est.bytes > HUGE_BYTES:
            est.truncated = True
            break
        if progress and est.files % 2000 == 0:
            progress(est)
    est.done = True
    return est


def list_files(root: Path, limit: int = 20_000, cancelled: Never = _never) -> list[str]:
    """Relative paths of the files a run would see (for @-mentions)."""
    out = []
    for _, rel in cli._iter_materials([root]):
        if cancelled() or len(out) >= limit:
            break
        out.append(str(rel))
    return sorted(out, key=lambda r: (r.count("/"), r.lower()))


def default_workspace(folder: Path, request: str) -> Path:
    return folder / f"arx-{cli._slug(request)}"
