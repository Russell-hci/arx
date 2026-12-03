"""One Engine per agent run: feeds the detectors, applies the escalation ladder and delivers
interventions through hooks (mailbox, checkpoint gate) or, without hooks, by interrupt + resume.

Ladder per trigger family (a repeat of the same family climbs one level; progress resets it):
  L1 note       a factual observation in the agent's mailbox
  L2 checkpoint non-read tools are denied until `arx note checkpoint --expect … --next …` (≤ 2 per run)
  L4 reset      compact with the anchor, then resume with "pivot or stop" (≤ 1 per run)
  L5 end        stop the agent: a worker ends as `stuck`, a node wakes the lead
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from ..config import _glob_to_re, matches
from . import append, conf, incident, mdir, note
from .detect import FAMILY, Step, Window, finish_step, key_of, make_step, run_all
from .hook import WRITE_TOOLS, tier, write_targets

LADDER = {"loop": [1, 2, 4, 5], "stall": [1, 2, 4], "surprise": [1], "proxy": [1]}
GRACE = 3          # steps an agent gets to react before the same family can fire (and climb) again
L4_PIVOT = ("[harness] Your context was reset because {why}. Before any further change, write down "
            "what you have learned, then either take a substantially different approach or stop and "
            "write the hand-off file with your best result. Do not repeat the approach that stalled.")
L2_TEXT = ("{why}. Before the next change, record a checkpoint: what you expected, what you observed, "
           "and what you will do next (arx note checkpoint --expect \"…\" --next \"…\").")
NUDGE = ("You stopped after very little measurement. Agents give up too early far more often than "
         "ideas are truly dead. Before concluding: inspect the worst cases of your last run, try at "
         "least two substantially different variants of the idea, and measure each with `arx compare`. "
         "Then rewrite the hand-off file.")


class Engine:
    def __init__(self, runner):
        r = runner
        self.state, self.id, self.role, self.cwd = r.state, r.id, r.role, Path(r.cwd)
        self.mc = conf(r.task.cfg)
        self.on = bool(self.mc.get("detect", True))
        self.shadow = set(self.mc.get("shadow") or [])
        self.dir = mdir(r.state.dir)
        self.w = Window(role=self.role, max_turns=int(r.a.get("max_turns", 100)))
        self.pending: dict[str, Step] = {}
        self.count: dict[str, int] = {}          # family -> times fired (non-shadow)
        self.fired: set[tuple[str, object]] = set()
        self.last: dict[tuple, int] = {}         # (family, shadow) -> step it last fired
        self.n = 0                               # tool results seen
        self.l2 = self.l4 = 0
        self.level = 0                           # highest ladder level used
        self.want: tuple[str, str] | None = None  # ("resume"|"compact"|"end", message) for the runner
        self.queued: list[str] = []              # notes for agents without hooks (sent on next resume)
        self.editable = list(r.task.cfg["task"].get("editable") or [])
        self.root = str(r.task.root)
        self.file = self.dir / "agents" / f"{self.id}.json"
        self.agent = {"role": self.role, "cwd": str(self.cwd), "root": self.root, "measurements": 0,
                      "turns": 0, "max_turns": self.w.max_turns,
                      "stakes": self.mc.get("stakes", "rules") != "off",
                      "predict_require": self.mc.get("predict") == "require", "stop_gate": False,
                      "protect": [], "require_files": [], "anchor": ""}
        (self.dir / "hb" / f"{self.id}.json").unlink(missing_ok=True)
        (self.dir / "ckpt" / self.id).unlink(missing_ok=True)

    # ------------------------------------------------------------------ setup from the caller
    def configure(self, report_file: str | None = None, **kw) -> None:
        """protect=[globs], protect_files=[exact paths], require_files=[..], anchor=str, nudge=bool."""
        a = self.agent
        if self.mc.get("stop_gate", True):
            a["stop_gate"] = True
            a["require_files"] = [report_file] if report_file else list(kw.get("require_files") or [])
            if kw.get("nudge"):
                a["nudge"] = NUDGE
        if self.mc.get("protect", True):
            a["protect"] = ([_glob_to_re(g).pattern for g in kw.get("protect") or []]
                            + ["^" + re.escape(f) + "$" for f in kw.get("protect_files") or []])
        a["anchor"] = kw.get("anchor") or a["anchor"]
        self._save()

    def _save(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.agent))
        os.replace(tmp, self.file)

    @property
    def hooked(self) -> bool:
        return (self.dir / "hb" / f"{self.id}.json").exists()

    # ------------------------------------------------------------------ stream input
    def turn(self, turns: int) -> None:
        self.w.turns = turns

    def text(self) -> None:
        self.w.talk += 1
        if self.on and self.w.steps:
            self._detect()

    def tool_use(self, blk: dict) -> None:
        self.w.talk = 0
        name, inp = blk.get("name", ""), blk.get("input") or {}
        targets = write_targets(name, inp, str(self.cwd))
        step = make_step(name, inp, key_of(name, inp), bool(targets) or name in WRITE_TOOLS)
        self.pending[blk.get("id", "")] = step
        if not self.on:
            return
        t, why = tier(name, inp, str(self.cwd), self.root, str(self.cwd))
        if t >= 2:
            self.event("mc_trigger", "stakes", f"tier {t}: {why}", level=0, shadow=True)
        if self.role == "worker" and self.editable:
            bad = [os.path.relpath(p, self.cwd) for p in targets
                   if p.startswith(str(self.cwd) + "/") and os.path.exists(p)]   # existing files only
            bad = [p for p in bad if not matches(p, self.editable) and not p.startswith(".arx_")
                   and ("proxy_touch", p) not in self.fired]
            if bad:
                self.fired.add(("proxy_touch", bad[0]))
                self._fire("proxy_touch", f"{bad[0]} is not an editable file in this task, so arx will "
                                          f"drop that change when it commits your work")

    def tool_result(self, blk: dict) -> None:
        step = self.pending.pop(blk.get("tool_use_id", ""), None)
        if step is None:
            return
        out = blk.get("content")
        if isinstance(out, list):
            out = "\n".join(str(c.get("text", "")) for c in out if isinstance(c, dict))
        prev_best = self.w.best
        finish_step(self.w, step, str(out or ""), bool(blk.get("is_error")))
        self.n += 1
        self.w.steps.append(step)
        self.w.steps = self.w.steps[-40:]
        if step.measure:
            self.agent["measurements"] = self.w.measurements
            self.agent["turns"] = self.w.turns
            self._save()
            if self.w.best is not None and self.w.best != prev_best:
                self.count.pop("stall", None)       # real progress resets the ladder
                self.count.pop("loop", None)
            append(self.dir / "predictions.jsonl", {"t": time.time(), "agent": self.id, "role": self.role,
                                                    "expect": step.expect, "delta": step.measure[0],
                                                    "se": step.measure[1], "kind": "dev"})
        elif self.w.turns - self.agent["turns"] >= 5:
            self.agent["turns"] = self.w.turns
            self._save()
        if self.on:
            self._detect()

    # ------------------------------------------------------------------ decisions
    def _detect(self) -> None:
        for name, detail in run_all(self.w):
            fam, key = (FAMILY.get(name, "loop"), name in self.shadow), (name, self.n)
            if key in self.fired or self.n - self.last.get(fam, -GRACE) < GRACE:
                continue                         # one firing per family per grace window
            self.fired.add(key)
            self.last[fam] = self.n
            self._fire(name, detail)

    def _fire(self, name: str, detail: str) -> None:
        if name in self.shadow:
            self.event("mc_trigger", name, detail, level=0, shadow=True)
            return
        fam = FAMILY.get(name, "loop")
        n = self.count[fam] = self.count.get(fam, 0) + 1
        level = LADDER[fam][min(n, len(LADDER[fam])) - 1]
        if level == 2 and self.l2 >= 2:
            level = 1
        elif level == 4 and self.l4 >= 1:
            level = 5
        self.event("mc_trigger", name, detail, level=level)
        self.intervene(level, name, detail)

    def intervene(self, level: int, trigger: str, detail: str) -> None:
        why = detail[:1].upper() + detail[1:]
        self.level = max(self.level, level)
        if level == 1:
            self.deliver(f"{why}. State what you expected, what you observed, and whether to change approach.")
        elif level == 2:
            self.l2 += 1
            if self.hooked:                      # the PreToolUse hook enforces it; otherwise it is advice
                (self.dir / "ckpt").mkdir(parents=True, exist_ok=True)
                (self.dir / "ckpt" / self.id).write_text(detail)
            self.deliver(L2_TEXT.format(why=why))
        elif level == 4:
            self.l4 += 1
            incident(self.state, "reset", self.id, detail, trigger=trigger, role=self.role)
            self.want = ("compact", L4_PIVOT.format(why=detail))
        else:
            incident(self.state, "stuck", self.id, detail, trigger=trigger, role=self.role)
            self.want = ("end", detail)
        self.event("mc_intervene", trigger, detail, level=level, channel="hook" if self.hooked else "resume")

    def deliver(self, text: str) -> None:
        if self.hooked:
            note(self.state.dir, self.id, text)
        else:                                    # no hooks here (e.g. Codex): interrupt and resume
            self.queued.append(text)
            if not self.want:
                self.want = ("resume", "")

    def resume_message(self, base: str = "") -> str:
        notes, self.queued = self.queued, []
        parts = [base] if base else []
        parts += ["[harness] " + n for n in notes]
        if not base:
            parts.append("[harness] Continue the task from where you left off.")
        return "\n\n".join(parts)

    def event(self, kind: str, trigger: str, detail: str, **kw) -> None:
        self.state.emit(kind, agent=self.id, role=self.role, trigger=trigger, detail=detail[:300],
                        step=self.n, turns=self.w.turns, **kw)
