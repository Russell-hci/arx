"""Task configuration (arx.toml) and path discovery."""
from __future__ import annotations

import copy
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_NAME = "arx.toml"
STATE_DIRNAME = ".arx"

DEFAULTS: dict = {
    "task": {
        "name": "",
        "brief": "TASK.md",            # the human-written program.md: goal, rules, hints
        "editable": ["solution/**"],    # only these paths are ever committed from agents
        "protected": [],                # always excluded, even if they match `editable`
        "engine": "metric",             # "metric": programmatic score | "judge": rubric + blind judge panel
        "direction": "maximize",        # or "minimize" (metric engine)
        "context": [],                  # extra files/URLs the ideator should read for inspiration
    },
    "eval": {
        # Shell command, run in a clean copy of the candidate. Placeholders:
        #   {seed} {n} {profile} {out}. Must print a JSON object as its last stdout
        #   line (or write it to {out}): {"score": float, "cases": [float, ...]?}
        "command": "",
        "profiles": {"default": 1.0},   # workload profile -> weight
        "dev_n": 20,                    # cases per profile for agents' own dev evals
        "gate_n": 50,                   # cases per profile per repeat at the promotion gate
        "gate_repeats": 2,              # independent seeds per profile at the gate
        "smoke_n": 3,                   # cascade stage 1: cheap crash check
        "timeout": 900,                 # seconds per eval invocation
        "parallel": 2,                  # concurrent eval invocations (1 for timing-sensitive tasks)
        "z": 2.0,                       # significance threshold (paired, in standard errors)
        "min_rel_gain": 0.0,            # required relative gain on top of significance
        "max_profile_regression": 0.02, # reject if any profile is significantly worse than this
        "confirm": True,                # re-test winners on a second fresh seed set (anti winner's curse)
    },
    "loop": {
        "profile": "",                  # frugal | balanced | thorough | max | custom ("" = your default)
        "workers": 4,
        "workers_min": 1,               # adaptive range: 1 while promoting, max after 2 stale gens
        "workers_max": 4,
        "lead": "always",               # research lead: always | first | first_and_stuck | every_2
        "generations": 0,               # 0 = run until stopped / patience / budget
        "patience": 10,                 # stop after N generations without promotion (0 = never)
        "explore_frac": 0.25,           # fraction of workers that branch from near-misses
        "ideator": True,
        "merge": True,
        "simplicity": True,             # promote equal-score candidates that delete code
        "max_total_usd": 0.0,           # 0 = unlimited (API-key users; subscriptions use the % caps)
        "max_five_hour_pct": 90,        # start no new agent above this share of the 5-hour window
        "max_seven_day_pct": 0,         # same for the weekly limit (0 = off)
        "auto_downshift": True,         # step down one preset while the 5-hour window is above 70%
        "max_hours": 0.0,
        "max_diagnostics": 6,           # diagnostics agents per generation
        "target": None,                 # stop once the champion's score reaches this (metric engine)
        "retrospective": True,          # distill a reusable skill into ~/.arx/library after the run
    },
    "agents": {
        "binary": "claude",
        "extra_args": [],
        "worker":  {"model": "", "max_turns": 150, "max_usd": 0.0, "timeout_min": 60},
        "planner": {"model": "", "max_turns": 12,  "max_usd": 0.0, "timeout_min": 10},
        "devjudge": {"model": "", "max_turns": 30, "max_usd": 0.0, "timeout_min": 15},
        "retro":   {"model": "", "max_turns": 40,  "max_usd": 0.0, "timeout_min": 20},
        "btw":     {"model": "", "max_turns": 12,  "max_usd": 0.0, "timeout_min": 10},
        "ideator": {"model": "", "max_turns": 40,  "max_usd": 0.0, "timeout_min": 20},
        "merger":  {"model": "", "max_turns": 100, "max_usd": 0.0, "timeout_min": 45},
        "redteam": {"model": "", "max_turns": 60,  "max_usd": 0.0, "timeout_min": 40},
        "intake":  {"model": "", "max_turns": 250, "max_usd": 0.0, "timeout_min": 90},
        "diagnostics": {"model": "", "max_turns": 80, "max_usd": 0.0, "timeout_min": 30},
        "judge":   {"model": "", "max_turns": 40,  "max_usd": 0.0, "timeout_min": 15},
        "verifier": {"model": "", "max_turns": 60, "max_usd": 0.0, "timeout_min": 20},
        # v3 pipelines: the lead (plans, then wakes on events) and pipeline nodes
        "lead":    {"model": "opus", "effort": "medium", "max_turns": 30, "max_usd": 0.0, "timeout_min": 20},
        "node":    {"model": "sonnet", "max_turns": 120, "max_usd": 0.0, "timeout_min": 60},
        "skills": [],                   # library skills chosen for this task (copied to .claude/skills)
        "plugins": [],                  # library plugins chosen for this task (--plugin-dir)
        # Harness-owned context management (see agents.py). Peak context stays <= ceiling.
        "compaction": {"context_window": 200000, "soft": 0.35, "hard": 0.45, "ceiling": 0.60,
                       "max_compactions": 6},
    },
    "judge": {
        "rubric": "RUBRIC.md",          # weighted, anchored criteria + hard requirements + probes
        "panel": 0,                     # blind judges per gate (0 = from the preset and judging complexity)
        "dev_panel": 0,                 # judges behind an agent's `arx compare` (0 = from the preset)
        "complexity": 0,                # judging complexity 1-3 (0 = intake's rating, else 2)
    },
    "env": {
        "setup": "",                    # idempotent command that (re)builds the runtime env;
                                        # run at start and before gating any candidate that
                                        # changed deps_file. $ARX_WORKSPACE = workspace root.
        "deps_file": "",                # dependency manifest agents may extend (auto-editable)
        "infra": ["tools/**", ".claude/**", "RESEARCH.md"],  # shared paths the ideator may update
    },
    "setup": {
        "redteam": "auto",              # off | auto (only if intake flags a gameable goal) | on
        "redteam_rounds": 1,            # red-team -> harden cycles when red-team runs
        "redteam_depth": "agent",       # scripted (doctor only) | agent
        "intake_attempts": 3,           # intake retries when `doctor` still fails
        "target_rel_se": 0.005,         # calibration target: SE of the relative gate delta
        "gate_budget_s": 900,           # calibration cap: wall-clock seconds per candidate at the gate
    },
    "metacog": {                        # arx 2.0 metacognition (see PRINCIPLES.md, "Metacognition")
        "enabled": True,
        "detect": True,                 # stream detectors over every agent's tool calls
        "hooks": "auto",                # auto | off: deliver notes and gates through Claude Code hooks
        "stop_gate": True,              # cheap in-session Stop preconditions (replaces the post-exit nudge)
        "protect": True,                # intent, contracts and done-check files are write-protected
        "verify": "auto",               # off | final | auto | always: independent node verifier
        "verify_tier": "auto",          # auto (one tier away from the actor) | light | standard | strong
        "verify_service": "auto",       # auto (another model family if signed in) | same | a service id
        "stakes": "rules",              # off | rules: deny tier-3 actions (push, rm -rf outside, ...)
        "snapshots": True,              # git snapshot before each pipeline node (arx task undo)
        "predict": "pairing",           # off | pairing | require (deny `arx compare` without --expect)
        "shadow": ["repeat_exact", "repeat_error", "alternation", "near_loop", "monologue",
                   "no_progress", "budget_burn", "surprise"],   # detect + log only, never intervene
        "intent_wait_s": 600,           # unattended intent card auto-accepts after this
        "ledger": "off",                # off | insights (typed, evidence-checked INSIGHTS)
        "reground": False,              # experimental: restate-and-check after compaction
        "lessons": "quarantine",        # off | quarantine: new retro lessons start as candidates
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Task:
    root: Path          # directory containing arx.toml (main checkout)
    cfg: dict
    state_dir: Path

    @property
    def name(self) -> str:
        return self.cfg["task"]["name"] or self.root.name

    @property
    def judged(self) -> bool:
        return self.cfg["task"]["engine"] == "judge"

    @property
    def sign(self) -> float:
        return 1.0 if self.cfg["task"]["direction"].lower().startswith("max") else -1.0

    @property
    def profiles(self) -> dict[str, float]:
        p = self.cfg["eval"]["profiles"]
        if isinstance(p, list):
            return {str(x): 1.0 for x in p}
        return {str(k): float(v) for k, v in p.items()}

    def agent_cfg(self, role: str) -> dict:
        return self.cfg["agents"].get(role, self.cfg["agents"]["worker"])

    def brief_text(self, root: Path | None = None) -> str:
        p = (root or self.root) / self.cfg["task"]["brief"]
        return p.read_text() if p.exists() else "(no task brief found)"


def _drop_blank(d: dict) -> dict:
    """Empty strings in arx.toml mean "not set", so the preset's value stays."""
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out[k] = _drop_blank(v)
        elif not (isinstance(v, str) and v == "" and k in ("model", "effort", "advisor", "profile")):
            out[k] = v
    return out


def default_profile() -> str:
    from . import profile as prof
    return str(prof.load().get("profile") or "")


def load_config(path: Path, profile_name: str | None = None) -> dict:
    """DEFAULTS < preset < arx.toml. `profile_name` (a live override) beats arx.toml's [loop] profile."""
    from . import presets
    with open(path, "rb") as f:
        user = _drop_blank(tomllib.load(f))
    name = presets.normalize(profile_name or user.get("loop", {}).get("profile") or default_profile())
    if profile_name:
        user.setdefault("loop", {})["profile"] = name
    cfg = _merge(_merge(DEFAULTS, presets.overrides(name)), user)
    cfg["loop"]["profile"] = name
    for sect, key in (("eval", "profiles"),):   # maps that replace rather than merge
        if key in user.get(sect, {}):
            cfg[sect][key] = user[sect][key]
    if cfg["task"]["engine"] not in ("metric", "judge"):
        raise ValueError(f"{path}: task.engine must be 'metric' or 'judge'")
    if cfg["task"]["engine"] == "metric" and not cfg["eval"]["command"]:
        raise ValueError(f"{path}: [eval].command is required for the metric engine")
    if cfg["task"]["engine"] == "judge":
        cfg["task"]["direction"] = "maximize"
        cfg["eval"]["profiles"] = {"checks": 1.0}
    if isinstance(cfg["task"]["editable"], str):
        cfg["task"]["editable"] = [cfg["task"]["editable"]]
    deps = cfg["env"].get("deps_file")
    if deps and deps not in cfg["task"]["editable"]:
        cfg["task"]["editable"] = list(cfg["task"]["editable"]) + [deps]
    return cfg


def default_task(root: Path, profile_name: str | None = None) -> "Task":
    """A Task for a workspace whose arx.toml doesn't exist yet (intake)."""
    from . import presets
    name = presets.normalize(profile_name or default_profile())
    cfg = _merge(DEFAULTS, presets.overrides(name))
    cfg["loop"]["profile"] = name
    cfg["eval"]["command"] = "true"
    return Task(root=root, cfg=cfg, state_dir=root / STATE_DIRNAME)


def _git(cwd: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    except FileNotFoundError:
        return None


def main_checkout(start: Path) -> Path | None:
    """For a path inside any worktree, return the main checkout's top-level dir."""
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None
    return Path(common).parent


def find_task(start: Path | None = None) -> Task:
    """Locate the task. Inside an agent worktree, config is read from the worktree,
    but the state dir always lives in the main checkout."""
    start = (start or Path.cwd()).resolve()
    if os.environ.get("ARX_TASK_ROOT"):
        root = Path(os.environ["ARX_TASK_ROOT"])
    else:
        root = None
        for d in [start, *start.parents]:
            if (d / CONFIG_NAME).exists():
                root = d
                break
        if root is None:
            raise FileNotFoundError(
                f"No {CONFIG_NAME} found in {start} or its parents. Run `arx start` first.")
        main = main_checkout(root)
        if main and (main / CONFIG_NAME).exists():
            root = main
    state = Path(os.environ.get("ARX_STATE_DIR", root / STATE_DIRNAME))
    cfg = load_config(root / CONFIG_NAME, live_profile(state))
    return Task(root=root, cfg=cfg, state_dir=state)


def live_profile(state_dir: Path) -> str | None:
    """The preset chosen for this run (arx start --profile, the TUI dial), if any. The
    daemon's auto-downshift writes `effective_profile`, which wins while it lasts."""
    import json
    try:
        ov = json.loads((Path(state_dir) / "overrides.json").read_text())
    except (OSError, ValueError):
        return None
    return ov.get("effective_profile") or ov.get("profile") or None


# ---------------------------------------------------------------- glob matching
_glob_cache: dict[str, re.Pattern] = {}


def _norm(p: str) -> str:
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _glob_to_re(pat: str) -> re.Pattern:
    if pat in _glob_cache:
        return _glob_cache[pat]
    p = _norm(pat.strip())
    if p.endswith("/"):
        p += "**"
    i, out = 0, ""
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out += "(?:.*/)?"; i += 3; continue
        if p.startswith("**", i):
            out += ".*"; i += 2; continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        else:
            out += re.escape(c)
        i += 1
    rx = re.compile("^" + out + "$")
    _glob_cache[pat] = rx
    return rx


def matches(relpath: str, patterns: list[str]) -> bool:
    rp = _norm(relpath.replace(os.sep, "/"))
    return any(_glob_to_re(p).match(rp) for p in patterns)


ALWAYS_PROTECTED = [CONFIG_NAME, ".arx_*", STATE_DIRNAME + "/**", ".git/**"]


def protected_patterns(cfg: dict) -> list[str]:
    return list(cfg["task"].get("protected", [])) + ALWAYS_PROTECTED


def is_editable(task_cfg: dict, relpath: str) -> bool:
    return matches(relpath, task_cfg["task"]["editable"]) and not matches(relpath, protected_patterns(task_cfg))
