"""Evaluation: run the task's eval command on clean copies, paired statistics, gates.

The evaluator is owned by the harness, never by the agents:
  * candidates are materialized from *commits* that only contain editable paths,
  * gate seeds are drawn fresh from the OS RNG after the agents have finished,
  * champion and candidates are always scored on the *same* seeds (paired), which
    removes most instance-difficulty variance from the comparison.
"""
from __future__ import annotations

import json
import math
import os
import random
import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import gitops
from .config import STATE_DIRNAME, Task, is_editable

_SYS_RNG = random.SystemRandom()


def fresh_seed() -> int:
    return _SYS_RNG.randrange(1, 2**31 - 1)


@dataclass
class EvalResult:
    ok: bool
    score: float | None = None
    cases: list[float] = field(default_factory=list)
    info: dict = field(default_factory=dict)
    seconds: float = 0.0
    error: str = ""
    stdout_tail: str = ""
    stderr_tail: str = ""
    profile: str = ""
    seed: int = 0
    n: int = 0
    run_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _tail(s: str, lines: int = 30) -> str:
    return "\n".join(s.splitlines()[-lines:])


def _parse(stdout: str, out_file: Path) -> dict | None:
    if out_file.exists() and out_file.stat().st_size:
        try:
            d = json.loads(out_file.read_text())
            if isinstance(d, dict):
                return d
        except json.JSONDecodeError:
            pass
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                d = json.loads(line)
                if isinstance(d, dict) and "score" in d:
                    return d
            except json.JSONDecodeError:
                continue
    return None


_IGNORE = shutil.ignore_patterns(".git", STATE_DIRNAME, "__pycache__", ".arx_*")


def materialize(task: Task, source: str | Path, dest_parent: Path | None = None,
                trusted: str | None = None) -> Path:
    """Create a clean copy of a commit (str) or a working directory (Path).
    With `trusted`, everything except the candidate's editable files comes from the
    trusted commit (the champion): one evaluator, one environment, for everyone."""
    parent = dest_parent or (task.state_dir / "tmp")
    parent.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="eval-", dir=parent))
    if isinstance(source, Path):
        shutil.copytree(source, dest, symlinks=True, ignore=_IGNORE, dirs_exist_ok=True)
    elif trusted and trusted != source:
        gitops.export_commit(task.root, trusted, dest)
        for f in gitops.git(task.root, "ls-tree", "-r", "--name-only", trusted).splitlines():
            if is_editable(task.cfg, f):
                (dest / f).unlink(missing_ok=True)
        cand = Path(tempfile.mkdtemp(prefix="cand-", dir=parent))
        try:
            gitops.export_commit(task.root, source, cand)
            for f in gitops.git(task.root, "ls-tree", "-r", "--name-only", source).splitlines():
                if is_editable(task.cfg, f):
                    (dest / f).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cand / f, dest / f, follow_symlinks=False)
        finally:
            shutil.rmtree(cand, ignore_errors=True)
    else:
        gitops.export_commit(task.root, source, dest)
    return dest


def run_eval(task: Task, code_dir: Path, profile: str, seed: int, n: int,
             timeout: float | None = None, save_dir: Path | None = None) -> EvalResult:
    out_file = code_dir / f".arx_eval_{uuid.uuid4().hex[:8]}.json"
    cmd = (task.cfg["eval"]["command"]
           .replace("{seed}", str(seed)).replace("{n}", str(n))
           .replace("{profile}", profile).replace("{out}", str(out_file)))
    env = {**os.environ, "ARX_WORKSPACE": str(task.root), "ARX_SEED": str(seed), "ARX_N": str(n), "ARX_PROFILE": profile,
           "ARX_OUT": str(out_file), "PYTHONDONTWRITEBYTECODE": "1"}
    t0 = time.time()
    res = EvalResult(ok=False, profile=profile, seed=seed, n=n)
    try:
        p = subprocess.run(cmd, shell=True, cwd=code_dir, capture_output=True, text=True,
                           timeout=timeout or task.cfg["eval"]["timeout"], env=env,
                           start_new_session=True)
        stdout, stderr, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired as e:
        stdout = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr = (e.stderr or b"").decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        rc = None
        res.error = f"eval timed out after {timeout or task.cfg['eval']['timeout']}s"
    res.seconds = time.time() - t0
    res.stdout_tail, res.stderr_tail = _tail(stdout), _tail(stderr)
    data = _parse(stdout, out_file)
    if rc is not None:
        if data is None:
            res.error = f"no JSON result (exit code {rc})"
        else:
            try:
                score = float(data["score"])
                if not math.isfinite(score):
                    raise ValueError("non-finite score")
                if data.get("valid") is False:
                    raise ValueError(data.get("error") or "evaluator marked result invalid")
                res.score = score
                res.cases = [float(c) for c in data.get("cases", []) if c is not None]
                res.info = {k: v for k, v in data.items() if k not in ("score", "cases")}
                res.ok = True
            except (KeyError, TypeError, ValueError) as e:
                res.error = f"bad result: {e}"
    if save_dir is not None:
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "stdout.txt").write_text(stdout)
        (save_dir / "stderr.txt").write_text(stderr)
        (save_dir / "result.json").write_text(json.dumps(res.to_dict(), indent=2))
    try:
        out_file.unlink()
    except FileNotFoundError:
        pass
    return res


# ------------------------------------------------------------------ gates
def run_matrix(task: Task, sources: dict[str, str | Path], seeds: dict[str, list[int]], n: int,
               on_progress=None, trusted: str | None = None) -> dict[str, dict[str, list[EvalResult]]]:
    """Evaluate every source on every (profile, seed). Same seeds for all sources."""
    tmp_parent = task.state_dir / "tmp"
    base_dirs = {name: materialize(task, src, tmp_parent, trusted) for name, src in sources.items()}
    parallel = max(1, int(task.cfg["eval"]["parallel"]))
    # Interleave: all sources for one (profile, seed) run back-to-back in random order, so
    # slow drift (thermal, background load) can't systematically favour one side of a pair.
    jobs = []
    for prof, ss in seeds.items():
        for i, s in enumerate(ss):
            names = list(sources)
            random.shuffle(names)
            jobs += [(name, prof, i, s) for name in names]
    out: dict[str, dict[str, list]] = {name: {p: [None] * len(ss) for p, ss in seeds.items()} for name in sources}

    def work(job):
        name, prof, i, seed = job
        d = base_dirs[name]
        if parallel > 1:  # isolate concurrent runs from each other's scratch files
            d = Path(tempfile.mkdtemp(prefix="job-", dir=tmp_parent))
            shutil.copytree(base_dirs[name], d, symlinks=True, dirs_exist_ok=True)
        try:
            return job, run_eval(task, d, prof, seed, n)
        finally:
            if d != base_dirs[name]:
                shutil.rmtree(d, ignore_errors=True)

    done = 0
    with ThreadPoolExecutor(parallel) as ex:
        for fut in as_completed([ex.submit(work, j) for j in jobs]):
            (name, prof, i, _), r = fut.result()
            out[name][prof][i] = r
            done += 1
            if on_progress:
                on_progress(done, len(jobs), name, r)
    for d in base_dirs.values():
        shutil.rmtree(d, ignore_errors=True)
    return out


def fresh_seeds(task: Task, repeats: int) -> dict[str, list[int]]:
    return {p: [fresh_seed() for _ in range(repeats)] for p in task.profiles}


def _mean(x):
    return statistics.fmean(x) if x else float("nan")


def paired(task: Task, champ: dict[str, list[EvalResult]], cand: dict[str, list[EvalResult]]) -> dict:
    """Paired comparison candidate vs champion. Deltas are relative to the champion's
    score and signed so that positive == better regardless of direction."""
    e = task.cfg["eval"]
    z, min_gain, max_reg = float(e["z"]), float(e["min_rel_gain"]), float(e["max_profile_regression"])
    profiles, crash = {}, None
    num = den = var = 0.0
    for prof, w in task.profiles.items():
        diffs, base, cscores, kscores = [], [], [], []
        for a, b in zip(champ.get(prof, []), cand.get(prof, [])):
            if b is None or not b.ok:
                crash = crash or (b.error if b else "missing result") + (f"\n{b.stderr_tail}" if b and b.stderr_tail else "")
                continue
            if a is None or not a.ok:
                continue
            cscores.append(a.score); kscores.append(b.score)
            use_cases = (a.cases and b.cases and len(a.cases) == len(b.cases)
                         and abs(_mean(a.cases) - a.score) <= 1e-6 * max(1.0, abs(a.score)))
            if use_cases:
                diffs += [y - x for x, y in zip(a.cases, b.cases)]
                base += a.cases
            else:
                diffs.append(b.score - a.score)
                base.append(a.score)
        if not diffs:
            profiles[prof] = {"mean": float("nan"), "se": float("inf"), "n": 0}
            continue
        scale = abs(_mean(base)) or 1e-12
        rel = [task.sign * d / scale for d in diffs]
        m = _mean(rel)
        se = (statistics.stdev(rel) / math.sqrt(len(rel))) if len(rel) > 1 else float("inf")
        profiles[prof] = {"mean": m, "se": se, "n": len(rel),
                          "champion": _mean(cscores), "candidate": _mean(kscores)}
        num += w * m; den += w; var += (w * se) ** 2
    mean = num / den if den else float("nan")
    se = math.sqrt(var) / den if den else float("inf")
    if crash:
        verdict = "crash"
    elif not math.isfinite(mean):
        verdict = "invalid"
    else:
        regressed = [p for p, s in profiles.items()
                     if s["n"] and s["mean"] + z * s["se"] < -max_reg]
        if mean - z * se > min_gain and not regressed:
            verdict = "win"
        elif mean - z * se > min_gain:
            verdict = "regressed:" + ",".join(regressed)
        elif mean >= -se:
            verdict = "near_miss"
        else:
            verdict = "worse"
    return {"verdict": verdict, "mean": mean, "se": se, "profiles": profiles,
            "error": (crash or "")[:2000]}


def fmt_delta(mean: float, se: float) -> str:
    if mean is None or not math.isfinite(mean):
        return "n/a"
    s = f"{mean*100:+.2f}%"
    if se is not None and math.isfinite(se):
        s += f" ±{se*100:.2f}"
    return s
