"""The `judge` engine: for tasks with a clear goal but no programmatic metric.

Quality is made gradable by RUBRIC.md (weighted criteria with anchors, hard
requirements, probes). A panel of independent judge agents compares champion and
candidate *blind* (random A/B assignment, fresh context, no history), per criterion.
Each judge yields one sample in [-1, 1] (+1 = candidate better on every criterion);
the panel's samples feed the same significance rule as the metric engine.
"""
from __future__ import annotations

import math
import random
import shutil
import statistics
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import json
import os

from .agents import run_agent
from .config import Task, is_editable
from .evaluator import materialize
from .state import State

# Single-shot judging: when both versions' editable files fit in this many characters, a judge
# gets them inline with no tools and answers through --json-schema in one model call, instead
# of a 12-16 turn agent reading files one tool call at a time. `[judge] inline_max_chars`.
INLINE_MAX_CHARS = 120_000
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "criteria": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "weight": {"type": "number"},
            "winner": {"type": "string", "enum": ["A", "B", "tie"]}, "reason": {"type": "string"}},
            "required": ["name", "winner", "reason"]}},
        "overall": {"type": "string", "enum": ["A", "B", "tie"]},
        "summary": {"type": "string"}},
    "required": ["criteria", "overall"]}
JUDGE_SYSTEM = ("You are a careful, skeptical evaluator on a blind review panel. You compare two "
                "versions of a piece of work against a rubric and report a verdict per criterion.")
_SKIP_DIRS = {".git", ".arx", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"}


def _bundle(task: Task, root: Path, limit: int) -> str | None:
    """The version's editable files as one text block, or None if it is too big or not text."""
    parts, size = [], 0
    for dirpath, dirnames, files in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(files):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if not is_editable(task.cfg, rel) or p.is_symlink():
                continue
            try:
                text = p.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return None                       # a binary deliverable needs a judge with tools
            size += len(text) + len(rel) + 20
            if size > limit:
                return None
            parts.append(f"--- {rel} ---\n{text}")
    return "\n\n".join(parts) if parts else None


def _read(task: Task, key: str, section: str) -> str:
    p = task.root / task.cfg[section][key]
    try:
        return p.read_text()
    except OSError:
        return "(missing)"


def inline_mode(task: Task) -> bool:
    return str(task.cfg["judge"].get("mode") or "auto") != "agent"


def _blind_dir(task: Task, a_src, b_src, trusted: str | None) -> Path:
    d = Path(tempfile.mkdtemp(prefix="judge-", dir=task.state_dir / "tmp"))
    for name, src in (("A", a_src), ("B", b_src)):
        m = materialize(task, src, task.state_dir / "tmp", trusted)
        shutil.move(str(m), d / name)
    for f in (task.cfg["task"]["brief"], task.cfg["judge"]["rubric"]):
        p = task.root / f
        if p.exists():
            shutil.copy2(p, d / Path(f).name)
    return d


def _score(verdict: dict, cand_is: str) -> float | None:
    crit = [c for c in verdict.get("criteria", []) if isinstance(c, dict)]
    if not crit:
        return None
    num = den = 0.0
    for c in crit:
        w = float(c.get("weight") or 1.0)
        win = str(c.get("winner", "tie")).strip().upper()[:1]
        num += w * (1.0 if win == cand_is else -1.0 if win in ("A", "B") else 0.0)
        den += w
    return num / den if den else None


def panels(task: Task, state: State | None = None) -> tuple[int, int, int]:
    """(gate start, gate max, dev compare) judges. Explicit [judge] panel / dev_panel win;
    otherwise the efficiency preset and the task's judging complexity decide (intake rates
    complexity 1-3; calibrate raises it when the first panel disagrees a lot)."""
    from . import presets
    j = task.cfg["judge"]
    cx = int(j.get("complexity") or (state["judge_complexity"] if state is not None else 0) or 2)
    start, top, dev = presets.judge_panel(task.cfg["loop"].get("profile"), cx)
    if int(j.get("panel") or 0) > 0:
        start = top = int(j["panel"])
    if int(j.get("dev_panel") or 0) > 0:
        dev = int(j["dev_panel"])
    return start, top, min(dev, start)


def decisive(task: Task, samples: list[float]) -> bool:
    """True when the panel is unanimous, or two more judges could not change the verdict
    (both voting +1 or both -1)."""
    if len(samples) == 1:
        return samples[0] <= -0.5        # one judge may reject a clearly worse candidate, never promote
    if len(samples) < 2:
        return False
    if all(x > 0 for x in samples) or all(x < 0 for x in samples):
        return True                      # a unanimous panel: more judges are not worth it
    v = stats(task, samples)["verdict"]
    return all(stats(task, samples + [x, x])["verdict"] == v for x in (1.0, -1.0))


def judge_pair(task: Task, state: State, champ_src, cand_src, panel: int, tag: str,
               trusted: str | None = None, role: str = "judge", start_index: int = 0) -> tuple[list[float], list[dict]]:
    """Run `panel` blind judges. Returns (samples, verdicts); sample > 0 = candidate better."""
    from .orchestrator import prompt  # late import (shared prompt loader)

    limit = int(task.cfg["judge"].get("inline_max_chars") or INLINE_MAX_CHARS)
    bundles: dict = {}
    if inline_mode(task):
        tmp = task.state_dir / "tmp"
        for key, src in (("champ", champ_src), ("cand", cand_src)):
            m = materialize(task, src, tmp, trusted)
            try:
                bundles[key] = _bundle(task, m, limit // 2)
            finally:
                shutil.rmtree(m, ignore_errors=True)
    shared = task.state_dir / "judge-cwd"     # one fixed cwd: the same system prompt for every judge
    shared.mkdir(parents=True, exist_ok=True)

    def one_inline(j: int):
        cand_is = random.choice("AB")
        a, b = (bundles["cand"], bundles["champ"]) if cand_is == "A" else (bundles["champ"], bundles["cand"])
        text = prompt("judge_inline", BRIEF=_read(task, "brief", "task"), RUBRIC=_read(task, "rubric", "judge"),
                      A=a, B=b)
        res = run_agent(task, state, role, f"{tag}-j{j+1}", text, shared, title=f"blind judge {tag}",
                        extra_args=["--tools", "", "--system-prompt", JUDGE_SYSTEM,
                                    "--json-schema", json.dumps(VERDICT_SCHEMA)], max_turns=3)
        v = res.report or {}
        s = _score(v, cand_is)
        v["_cand_is"] = cand_is
        return s, v

    def one(j: int):
        if bundles.get("champ") and bundles.get("cand"):
            return one_inline(j)
        cand_is = random.choice("AB")
        a, b = (cand_src, champ_src) if cand_is == "A" else (champ_src, cand_src)
        d = _blind_dir(task, a, b, trusted)
        try:
            res = run_agent(task, state, role, f"{tag}-j{j+1}",
                            prompt("judge", RUBRIC=Path(task.cfg["judge"]["rubric"]).name,
                                   BRIEF=Path(task.cfg["task"]["brief"]).name),
                            d, report_file=".arx_verdict.json", title=f"blind judge {tag}")
            v = res.report or {}
            s = _score(v, cand_is)
            v["_cand_is"] = cand_is
            return s, v
        finally:
            shutil.rmtree(d, ignore_errors=True)

    idx = list(range(start_index, start_index + panel))
    out = []
    if bundles.get("champ") and bundles.get("cand") and len(idx) > 1:
        out.append(one(idx.pop(0)))     # the first judge writes the cache; the rest read it
    with ThreadPoolExecutor(max(1, min(len(idx), 8))) as ex:
        out += list(ex.map(one, idx))
    samples = [s for s, _ in out if s is not None]
    return samples, [v for _, v in out]


def stats(task: Task, samples: list[float]) -> dict:
    e = task.cfg["eval"]
    z, min_gain = float(e["z"]), float(e["min_rel_gain"])
    if not samples:
        return {"verdict": "invalid", "mean": float("nan"), "se": float("inf"), "profiles": {}, "error": "no verdicts"}
    m = statistics.fmean(samples)
    se = statistics.stdev(samples) / math.sqrt(len(samples)) if len(samples) > 1 else float("inf")
    if se == 0:  # unanimous panel: treat as one notch of uncertainty, not certainty
        se = 1.0 / (len(samples) * 2)
    verdict = "win" if m - z * se > min_gain else "near_miss" if m > -se else "worse"
    if len(samples) == 1 and m <= -0.5:
        verdict = "worse"
    return {"verdict": verdict, "mean": m, "se": se, "error": "",
            "profiles": {"panel": {"mean": m, "se": se, "n": len(samples)}}}


def critique(task: Task, state: State, src) -> dict:
    """Absolute rubric scoring with actionable feedback (the agents' dev signal)."""
    from .orchestrator import prompt
    d = Path(tempfile.mkdtemp(prefix="critique-", dir=task.state_dir / "tmp"))
    try:
        m = materialize(task, src, task.state_dir / "tmp")
        shutil.move(str(m), d / "A")
        for f in (task.cfg["task"]["brief"], task.cfg["judge"]["rubric"]):
            if (task.root / f).exists():
                shutil.copy2(task.root / f, d / Path(f).name)
        res = run_agent(task, state, "devjudge", f"critic-{random.randint(1000, 9999)}",
                        prompt("critic", RUBRIC=Path(task.cfg["judge"]["rubric"]).name), d,
                        report_file=".arx_critique.json", title="critique")
        return res.report or {"error": res.error or "no critique"}
    finally:
        shutil.rmtree(d, ignore_errors=True)
