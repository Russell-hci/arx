"""Mechanical checks of a task + automatic gate calibration.

`doctor` is run by the intake agent (as its done-condition) and again by the
harness, which never takes the agent's word for it.
"""
from __future__ import annotations

import math
import shutil
import statistics
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .config import Task, is_editable
from .evaluator import fresh_seed, materialize, run_eval


@dataclass
class Check:
    name: str
    status: str   # ok | warn | fail
    detail: str = ""


def _tracked(root: Path) -> list[str]:
    try:
        out = gitops.git(root, "ls-files", "--cached", "--others", "--exclude-standard")
        return [l for l in out.splitlines() if l]
    except gitops.GitError:
        return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]


def _metacog_line(task: Task) -> str:
    """The capability line: what metacognition can do on this task's service."""
    from . import providers
    from .metacog import conf
    m = conf(task.cfg)
    if not m.get("enabled", True):
        return "off"
    if providers.for_state(task.state_dir).kind == "codex" or m.get("hooks") == "off":
        return "detect-only on this service: notes arrive by interrupt + resume, protection by hash check"
    return f"hooks (notes, checkpoints, protection, Stop gate) · verifier {m.get('verify')} · " \
           f"{len(m.get('shadow') or [])} detector(s) in shadow"


def doctor(task: Task, quick: bool = False) -> list[Check]:
    c: list[Check] = []
    cfg = task.cfg
    c.append(Check("git", "ok" if shutil.which("git") else "fail", "" if shutil.which("git") else "git not on PATH"))
    binary = cfg["agents"]["binary"]
    if shutil.which(binary):
        try:
            v = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:
            v = "?"
        c.append(Check("claude CLI", "ok", v))
    else:
        c.append(Check("claude CLI", "fail", f"`{binary}` not on PATH (install Claude Code)"))
    c.append(Check("metacognition", "ok", _metacog_line(task)))

    brief = task.root / cfg["task"]["brief"]
    c.append(Check("task brief", "ok" if brief.exists() and brief.stat().st_size > 200 else "fail",
                   str(brief.name) if brief.exists() else f"missing {cfg['task']['brief']}"))
    if cfg["task"]["direction"].lower()[:3] not in ("max", "min"):
        c.append(Check("direction", "fail", "task.direction must be maximize|minimize"))

    files = _tracked(task.root)
    editable = [f for f in files if is_editable(cfg, f)]
    if not editable:
        c.append(Check("editable paths", "fail", f"no files match {cfg['task']['editable']}"))
    else:
        c.append(Check("editable paths", "ok", f"{len(editable)} file(s): " + ", ".join(editable[:5])))
    cmd_tokens = cfg["eval"]["command"].split()
    entry = next((t for t in cmd_tokens if (task.root / t).is_file()), None)  # the evaluator script
    leaked = [entry] if entry and is_editable(cfg, entry) else []
    evalish = [f for f in editable if f.split("/")[0] in ("eval", "evals", "evaluation", "grader")]
    if leaked or evalish:
        c.append(Check("evaluator protected", "fail",
                       "evaluator files are editable by agents: " + ", ".join((leaked + evalish)[:5])))
    else:
        c.append(Check("evaluator protected", "ok"))
    if task.judged:
        rub = task.root / cfg["judge"]["rubric"]
        c.append(Check("rubric", "ok" if rub.exists() and rub.stat().st_size > 300 else "fail",
                       rub.name if rub.exists() else f"missing {cfg['judge']['rubric']} (judge engine)"))
        if not cfg["eval"]["command"]:
            c.append(Check("hard checks", "warn", "no [eval].command: nothing mechanical gates candidates"))
            return c
    if not task.profiles:
        c.append(Check("profiles", "fail", "eval.profiles is empty"))
        return c
    if any(x.status == "fail" for x in c) and quick:
        return c

    # ---- run the evaluator on the current working tree
    n = max(2, int(cfg["eval"]["smoke_n"]))
    code = materialize(task, task.root)
    try:
        timings = []
        for prof in task.profiles:
            s1, s2 = fresh_seed(), fresh_seed()
            r1 = run_eval(task, code, prof, s1, n)
            if not r1.ok:
                c.append(Check(f"eval:{prof}", "fail",
                               f"{r1.error}\nstdout: {r1.stdout_tail[-800:]}\nstderr: {r1.stderr_tail[-800:]}"))
                continue
            timings.append(r1.seconds)
            detail = f"score={r1.score:.6g} in {r1.seconds:.1f}s"
            if r1.cases and len(r1.cases) != n:
                c.append(Check(f"eval:{prof} n", "warn", f"asked n={n}, got {len(r1.cases)} cases"))
            if r1.cases and abs(statistics.fmean(r1.cases) - r1.score) > 1e-6 * max(1, abs(r1.score)):
                c.append(Check(f"eval:{prof} cases", "warn",
                               "score != mean(cases); paired stats will fall back to run level"))
            if not r1.cases:
                c.append(Check(f"eval:{prof} cases", "warn",
                               "no per-case scores; gates need more repeats (emit \"cases\")"))
            c.append(Check(f"eval:{prof}", "ok", detail))
            if quick or task.judged:
                continue
            r1b = run_eval(task, code, prof, s1, n)
            r2 = run_eval(task, code, prof, s2, n)
            if r1b.ok and r1b.score != r1.score:
                c.append(Check(f"eval:{prof} determinism", "warn",
                               f"same seed gave {r1.score:.6g} vs {r1b.score:.6g} (timing-based metric?)"))
            if r2.ok and r2.score == r1.score and r2.cases == r1.cases:
                c.append(Check(f"eval:{prof} seed", "fail",
                               "different seeds give identical results: the evaluator ignores {seed}, "
                               "so agents can overfit a fixed test set"))
        if timings and max(timings) > 300:
            c.append(Check("eval speed", "warn", f"slowest smoke run took {max(timings):.0f}s; loops will be slow"))
    finally:
        shutil.rmtree(code, ignore_errors=True)
    return c


def calibrate(task: Task, on_progress=None) -> dict:
    """Pick gate_n / gate_repeats so the gate's standard error hits a target within
    a wall-clock budget. Heuristic: paired deltas have ~half the spread of raw case
    scores (positively correlated programs)."""
    e, s = task.cfg["eval"], task.cfg["setup"]
    if task.judged:
        return {"engine": "judge", "gate_n": int(task.cfg["judge"]["panel"]), "gate_repeats": 1,
                "est_rel_se": 0.0, "sec_per_candidate": 0.0, "deterministic": False, "profiles": {}}
    n = int(e["dev_n"])
    code = materialize(task, task.root)
    per_prof, nondet = {}, False
    try:
        for prof in task.profiles:
            s1 = fresh_seed()
            runs = [run_eval(task, code, prof, s1, n), run_eval(task, code, prof, s1, n),
                    run_eval(task, code, prof, fresh_seed(), n)]
            if on_progress:
                on_progress(prof)
            ok = [r for r in runs if r.ok]
            if len(ok) < 3:
                raise RuntimeError(f"calibration eval failed on profile {prof}: "
                                   + next((r.error for r in runs if not r.ok), ""))
            nondet |= ok[0].score != ok[1].score
            mean = abs(statistics.fmean([r.score for r in ok])) or 1e-12
            if ok[0].cases and len(ok[0].cases) > 1:
                rel_sd = statistics.stdev(ok[0].cases + ok[2].cases) / mean
                per_case_s = statistics.fmean([r.seconds for r in ok]) / n
                unit = 1  # per case
            else:  # run-level only
                rel_sd = statistics.stdev([ok[0].score, ok[2].score]) / mean * math.sqrt(n)
                per_case_s = statistics.fmean([r.seconds for r in ok]) / n
                unit = 1
            per_prof[prof] = {"rel_sd": rel_sd, "sec_per_case": per_case_s, "unit": unit}
    finally:
        shutil.rmtree(code, ignore_errors=True)

    W = sum(task.profiles.values())
    k = sum((w * 0.5 * per_prof[p]["rel_sd"]) ** 2 for p, w in task.profiles.items())
    target = float(s["target_rel_se"])
    need_total = max(10.0, k / (W * W * target * target))            # cases per profile
    sec_per_case_all = sum(v["sec_per_case"] for v in per_prof.values())
    parallel = max(1, int(e["parallel"]))
    budget_cases = float(s["gate_budget_s"]) * parallel / max(sec_per_case_all, 1e-6)
    total = int(min(need_total, max(10.0, budget_cases)))
    repeats = 3 if nondet else 2
    gate_n = max(int(e["smoke_n"]) + 1, math.ceil(total / repeats))
    est_se = math.sqrt(k / (gate_n * repeats)) / W
    return {"gate_n": gate_n, "gate_repeats": repeats, "est_rel_se": est_se,
            "sec_per_candidate": sec_per_case_all * gate_n * repeats / parallel,
            "deterministic": not nondet, "profiles": per_prof,
            "budget_limited": need_total > budget_cases}
