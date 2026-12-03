"""The efficiency vs performance dial.

One setting, `[loop] profile`, picks a preset: Frugal, Balanced (default), Thorough or Max.
A preset is a table of overrides merged *between* arx's defaults and the task's arx.toml,
so anything set explicitly in arx.toml still wins. `custom` applies no preset at all.

Models are Claude Code aliases (opus / sonnet / haiku), which resolve to the current
Opus 5.5 / Sonnet 5.5 / Haiku 5.5. An agent keeps one model for its whole life, because a
model switch rebuilds the prompt cache; a preset change applies from the next generation.
"""
from __future__ import annotations

ORDER = ("frugal", "balanced", "thorough", "max")
DEFAULT = "balanced"
LABELS = {"frugal": "Frugal", "balanced": "Balanced", "thorough": "Thorough", "max": "Max", "custom": "Custom"}

# Expected share of the 5-hour window per generation on a metric task (estimates from the
# krillion run's calibration; arx refines them from your own runs, see usage.py).
EST_WINDOW_PCT = {"frugal": 6, "balanced": 18, "thorough": 30, "max": 50}

# role -> (model, effort[, advisor])
_ROLES = {
    "frugal": {
        "intake": ("opus", "medium"), "redteam": ("sonnet", "low"), "ideator": ("sonnet", "medium"),
        "planner": ("haiku", ""), "worker": ("sonnet", "low"), "merger": ("sonnet", "low"),
        "diagnostics": ("haiku", ""), "judge": ("haiku", ""), "devjudge": ("haiku", ""),
        "retro": ("haiku", ""), "btw": ("haiku", ""),
    },
    "balanced": {
        "intake": ("opus", "medium"), "redteam": ("sonnet", "medium"), "ideator": ("opus", "medium"),
        "planner": ("haiku", ""), "worker": ("sonnet", "medium", "opus"), "merger": ("sonnet", "medium"),
        "diagnostics": ("haiku", ""), "judge": ("sonnet", "low"), "devjudge": ("haiku", ""),
        "retro": ("sonnet", "low"), "btw": ("haiku", ""),
    },
    "thorough": {
        "intake": ("opus", "high"), "redteam": ("opus", "medium"), "ideator": ("opus", "high"),
        "planner": ("sonnet", "low"), "worker": ("sonnet", "high", "opus"), "merger": ("sonnet", "high"),
        "diagnostics": ("sonnet", "medium"), "judge": ("sonnet", "medium"), "devjudge": ("haiku", ""),
        "retro": ("sonnet", "medium"), "btw": ("haiku", ""),
    },
    "max": {
        "intake": ("opus", "high"), "redteam": ("opus", "high"), "ideator": ("opus", "high"),
        "planner": ("opus", "medium"), "worker": ("opus", "high"), "merger": ("opus", "high"),
        "diagnostics": ("opus", "medium"), "judge": ("opus", "medium"), "devjudge": ("sonnet", "low"),
        "retro": ("opus", "medium"), "btw": ("haiku", ""),
    },
}

_LOOP = {
    #            workers range   research lead policy          diagnostics  merge rule
    "frugal":   {"patience": 3, "workers": 1, "workers_min": 1, "workers_max": 2, "lead": "first", "max_diagnostics": 1,
                 "merge": False},
    "balanced": {"patience": 4, "workers": 2, "workers_min": 1, "workers_max": 4, "lead": "first_and_stuck",
                 "max_diagnostics": 2, "merge": True},
    "thorough": {"patience": 6, "workers": 3, "workers_min": 2, "workers_max": 4, "lead": "every_2", "max_diagnostics": 4,
                 "merge": True},
    "max":      {"patience": 10, "workers": 4, "workers_min": 4, "workers_max": 4, "lead": "always", "max_diagnostics": 6,
                 "merge": True},
}

# Red-team depth once it is on (it is off by default in every preset; see orchestrator.setup):
#   scripted = mechanical checks only (doctor), no agent; sonnet/opus = one capped agent pass.
REDTEAM_DEPTH = {"frugal": "scripted", "balanced": "agent", "thorough": "agent", "max": "agent"}
REDTEAM_ROUNDS = {"frugal": 0, "balanced": 1, "thorough": 1, "max": 2}

# Judge panels: (gate start, gate max, dev compare) by judging complexity 1..3.
# "start→max" = start with `start` judges and add 2 at a time only while the verdict could flip.
JUDGE_PANELS = {
    # v3: start with one single-shot judge; add two only when it isn't a clear rejection.
    "frugal":   {1: (1, 3, 1), 2: (1, 3, 1), 3: (1, 5, 1)},
    "balanced": {1: (1, 3, 1), 2: (1, 3, 1), 3: (3, 5, 1)},
    "thorough": {1: (1, 3, 1), 2: (3, 5, 1), 3: (3, 7, 2)},
    "max":      {1: (3, 5, 1), 2: (3, 5, 2), 3: (5, 7, 2)},
}


def normalize(name: str | None) -> str:
    n = str(name or "").strip().lower()
    return n if n in ORDER or n == "custom" else DEFAULT


def step_down(name: str) -> str:
    n = normalize(name)
    if n not in ORDER:
        return n
    return ORDER[max(0, ORDER.index(n) - 1)]


VERIFY = {"frugal": "final", "balanced": "auto", "thorough": "auto", "max": "always"}


def overrides(name: str) -> dict:
    """Config overrides (same shape as arx.toml) for a preset."""
    n = normalize(name)
    if n == "custom":
        return {"loop": {"profile": "custom"}}
    agents: dict = {}
    for role, spec in _ROLES[n].items():
        model, effort = spec[0], spec[1]
        agents[role] = {"model": model, "effort": effort, "advisor": spec[2] if len(spec) > 2 else ""}
    return {"loop": {"profile": n, **_LOOP[n]}, "agents": agents,
            "setup": {"redteam_depth": REDTEAM_DEPTH[n], "redteam_rounds": REDTEAM_ROUNDS[n]},
            "metacog": {"verify": VERIFY[n]}}


def judge_panel(name: str, complexity: int) -> tuple[int, int, int]:
    n = normalize(name)
    table = JUDGE_PANELS.get(n, JUDGE_PANELS[DEFAULT])
    return table[min(3, max(1, int(complexity or 2)))]


def summary(name: str) -> str:
    """One line for the compose screen and settings: what the preset runs."""
    n = normalize(name)
    if n == "custom":
        return "your own per-role settings from arx.toml"
    lp, roles = _LOOP[n], _ROLES[n]
    w = roles["worker"]
    adv = f" + {w[2].title()} advisor" if len(w) > 2 and w[2] else ""
    k = f"{lp['workers']}" if lp["workers"] == lp["workers_max"] else f"{lp['workers']}→{lp['workers_max']}"
    return (f"~{EST_WINDOW_PCT[n]}% of your 5-hour window per generation · {k} workers, "
            f"{w[0].title()}{adv}")
