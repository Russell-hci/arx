"""Live terminal dashboard. Reads only the on-disk event log + state, so it can
attach/detach at any time (the loop runs in a detached background process)."""
from __future__ import annotations

import json
import math
import time
from collections import deque
from pathlib import Path

from rich import box
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .evaluator import fmt_delta
from .state import State

ACCENT = "#c96442"     # warm clay
DIM = "grey50"
OK, BAD, WARN, INFO = "#7fb069", "#e06c75", "#e5c07b", "#61afef"
MC_BADGES = {"loop": ("⟳", WARN), "surprise": ("◎", INFO), "protect": ("⛔", BAD), "proxy_touch": ("⛔", WARN),
             "pass": ("✓ verified", OK), "unsure": ("? verify", WARN), "fail": ("✗ verify", BAD),
             "no_progress": ("⟳ stall", WARN), "budget_burn": ("⟳ stall", WARN)}
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
BLOCKS = "▁▂▃▄▅▆▇█"
VERDICT = {"win": (OK, "▲ win"), "near_miss": (WARN, "≈ near"), "worse": (BAD, "▼ worse"),
           "crash": (BAD, "✗ crash"), "invalid": (BAD, "✗ invalid")}


def _dur(s: float) -> str:
    s = int(max(0, s))
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"


def _spark(vals: list[float], width: int = 40) -> str:
    if not vals:
        return ""
    vals = vals[-width:]
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-12:
        return BLOCKS[0] * len(vals)
    return "".join(BLOCKS[int((v - lo) / (hi - lo) * (len(BLOCKS) - 1))] for v in vals)


def _ctx_bar(ctx: float, width: int = 8) -> Text:
    ctx = max(0.0, min(1.0, ctx or 0.0))
    fill = int(round(ctx / 0.6 * width)) if ctx < 0.6 else width
    color = OK if ctx < 0.35 else WARN if ctx < 0.5 else BAD
    t = Text("▰" * fill, style=color)
    t.append("▱" * (width - fill), style=DIM)
    t.append(f" {ctx*100:2.0f}%", style=DIM)
    return t


class Dashboard:
    """Folds the event log into display state. `arx watch` renders it with Rich; the TUI's
    live screen reuses it and listens through `on_event` / `on_log` to update incrementally."""

    def __init__(self, state_dir: Path, on_event=None, on_log=None):
        self.state = State(state_dir)
        self.on_event, self.on_log = on_event, on_log
        self.pos = 0
        self.agents: dict[str, dict] = {}
        self.gates: deque = deque(maxlen=12)
        self.log: deque = deque(maxlen=14)
        self.progress = None
        self.tick = 0

    def consume(self) -> None:
        evs, self.pos = self.state.events(self.pos)
        for e in evs:
            self._fold(e)
            if self.on_event:
                self.on_event(e)

    def _add_log(self, t: float, txt: Text) -> None:
        self.log.appendleft((t, txt))
        if self.on_log:
            self.on_log(t, txt)

    def _fold(self, e: dict) -> None:
        k, t = e["kind"], e["t"]
        log = self._add_log
        if k == "agent_start":
            self.agents[e["agent"]] = {"role": e.get("role"), "title": e.get("title", ""), "t0": t,
                                       "model": e.get("model", ""), "effort": e.get("effort", ""),
                                       "status": "run", "text": "starting…", "turns": 0, "ctx": 0.0,
                                       "cost": 0.0, "compactions": 0}
            # keep the roster small: drop finished agents of older generations
            if len(self.agents) > 14:
                for aid in [a for a, v in self.agents.items() if v["status"] != "run"][: len(self.agents) - 14]:
                    self.agents.pop(aid, None)
        elif k == "agent_action" and e.get("agent") in self.agents:
            a = self.agents[e["agent"]]
            a["text"] = e.get("text", a["text"])
            a["turns"] = e.get("turns") or a["turns"]
            if e.get("ctx") is not None:
                a["ctx"] = e["ctx"]
        elif k == "agent_compact" and e.get("agent") in self.agents:
            self.agents[e["agent"]]["compactions"] = e.get("n", 0)
            self.agents[e["agent"]]["ctx"] = 0.0
        elif k == "agent_end" and e.get("agent") in self.agents:
            a = self.agents[e["agent"]]
            a.update(status=e.get("status"), cost=e.get("cost", 0.0), turns=e.get("turns", a["turns"]),
                     t1=t, window_pct=e.get("window_pct"),
                     text=(e.get("error") or "done") if e.get("status") != "ok" else
                     (f"done · {'<1' if e['window_pct'] < 1 else '~%.0f' % e['window_pct']}% of 5h"
                      if e.get("window_pct") else "done"))
        elif k == "gate":
            self.gates.appendleft(e)
        elif k == "eval_progress":
            self.progress = (e["gate"], e["done"], e["total"]) if e["done"] < e["total"] else None
        elif k == "promote":
            log(t, Text.assemble(("★ ", OK), (f"g{e['gen']} {e['cand']} promoted ", "bold"),
                                 (fmt_delta(e["mean"], e["se"]), OK), f"  {e.get('title', '')}"))
        elif k == "phase":
            log(t, Text.assemble(("● ", ACCENT), (e["phase"], "bold"), f"  {e.get('detail', '')}"))
        elif k in ("warn",):
            log(t, Text.assemble(("! ", WARN), e.get("text", "")))
        elif k == "infra":
            log(t, Text.assemble(("+ ", INFO), "shared infra: ", ", ".join(e.get("files", []))))
        elif k == "redteam":
            log(t, Text.assemble(("⚔ ", WARN), f"red-team: {e['exploits']} finding(s), {e['serious']} serious"))
        elif k == "doctor" and not e.get("ok"):
            log(t, Text.assemble(("✗ ", BAD), "doctor: ", e.get("text", "")[:160]))
        elif k == "calibrated":
            if e.get("engine") == "judge":
                log(t, Text.assemble(("◎ ", INFO), f"judge engine: {e['gate_n']} blind judges per gate"))
            else:
                log(t, Text.assemble(("◎ ", INFO), f"gate = {e['gate_n']}×{e['gate_repeats']} cases/profile, "
                                                   f"±{e['est_rel_se']*100:.2f}% SE, "
                                                   f"~{_dur(e['sec_per_candidate'])}/candidate"))
        elif k == "diagnosis":
            log(t, Text.assemble(("✚ ", INFO), f"diagnostics [{e.get('area')}] → {e.get('action')}: ",
                                 (e.get("text") or "", DIM)))
            if e.get("needs_human"):
                log(t, Text.assemble(("⚠ needs you: ", f"bold {WARN}"), e["needs_human"]))
        elif k == "steer":
            log(t, Text.assemble(("✎ ", INFO), "steer: ", e.get("text", "")))
        elif k == "log":
            log(t, Text.assemble(("· ", DIM), (e.get("text", ""), DIM)))
        elif k in ("usage_pause", "usage_resume"):
            log(t, Text.assemble(("⏸ " if k == "usage_pause" else "▶ ", WARN), e.get("text", "")))
        elif k in ("redteam_ask", "intent_ask"):
            log(t, Text.assemble(("? ", f"bold {WARN}"), "intent card awaiting your ok (Steer chat; auto-accepts "
                                 "in 10 min)" if k == "intent_ask" else e.get("text", "")))
        elif k in ("mc_trigger", "mc_verdict", "mc_block") and not e.get("shadow") and e.get("trigger") != "stakes":
            badge, style = MC_BADGES.get(e.get("verdict") or e.get("trigger"), MC_BADGES["loop"])
            if e.get("agent") in self.agents:
                self.agents[e["agent"]]["mc"] = badge
            log(t, Text.assemble((badge + " ", style), (f"{e.get('agent', '')} ", "bold"),
                                 (e.get("detail") or e.get("verdict") or "", DIM)))
        elif k == "mc_intervene" and e.get("level", 0) >= 2:
            log(t, Text.assemble((f"◆ L{e['level']} ", WARN), (f"{e.get('agent', '')} ", "bold"),
                                 ({2: "checkpoint", 4: "reset", 5: "ended"}.get(e["level"], ""), DIM)))
        elif k == "steer_delivered":
            log(t, Text.assemble(("✎ ", INFO), f"{e.get('n')} steer note(s) delivered to gen {e.get('gen')}"))
        elif k == "gen_start" and e.get("workers"):
            log(t, Text.assemble(("● ", ACCENT), (f"gen {e['gen']}", "bold"),
                                 (f"  {e['workers']} worker(s) · {e.get('profile') or ''}", DIM)))

    # ------------------------------------------------------------------ render
    def header(self) -> Panel:
        return Panel(self.header_grid(), box=box.ROUNDED, border_style=ACCENT, padding=(0, 1))

    def _usage_text(self, s: dict) -> Text:
        """Usage as a share of the subscription limits (never dollars), plus the preset."""
        from . import presets, usage
        r = usage.read(self.state.dir)
        txt = usage.header_text(r) or "usage: waiting for first reading"
        p5 = usage.pct(r)
        color = OK if p5 is None or p5 < 70 else WARN if p5 < 90 else BAD
        ov = {}
        try:
            ov = json.loads(self.state.read_text("overrides.json") or "{}")
        except ValueError:
            pass
        name = ov.get("effective_profile") or ov.get("profile") or s.get("profile")
        label = presets.LABELS.get(presets.normalize(name), "") if name else ""
        return Text.assemble((txt, color), (f"  ·  {label}" if label else "", f"bold {ACCENT}"))

    def header_grid(self) -> Table:
        self.state.data = self.state._load()
        s = self.state.data
        pid = self.state.running_pid()
        live = Text("● live", style=OK) if pid else Text("○ idle", style=DIM)
        elapsed = _dur(time.time() - s["started_at"]) if s.get("started_at") else "—"
        g = s.get("gate") or {}
        t = Table.grid(expand=True, padding=(0, 2))
        t.add_column(ratio=1, no_wrap=True, overflow="ellipsis"); t.add_column(justify="right", no_wrap=True)
        t.add_row(Text.assemble(("◆ arx ", f"bold {ACCENT}"), (Path(self.state.dir).parent.name, "bold"),
                                ("  ", DIM), self._usage_text(s)),
                  Text.assemble(live, ("  ·  ", DIM), (s.get("phase", "?"), "bold"),
                                ("  ·  gen ", DIM), str(s.get("generation", 0)),
                                ("  ·  ", DIM), elapsed))
        champ = Text.assemble(("champion ", DIM), ((s.get("champion") or "-------")[:7], f"bold {ACCENT}"),
                              "  ", (s.get("champion_title") or "", "italic"))
        gain = float(s.get("cum_gain") or 0)
        judged = s.get("engine") == "judge"
        right = Text.assemble(("engine ", DIM), ("judge  " if judged else "metric  ", "bold"),
                              ("" if judged else "gain ", DIM),
                              ("" if judged else f"{gain*100:+.2f}%", f"bold {OK if gain > 0 else 'default'}"),
                              ("  promotions ", DIM), str(s.get("promotions", 0)),
                              ("  stagnation ", DIM), str(s.get("stagnation", 0)))
        t.add_row(champ, right)
        curve = [(i + 1 if judged else h.get("cum_gain", 0)) for i, h in enumerate(s.get("history") or [])]
        spark = Text.assemble(("progress ", DIM), (_spark([0.0] + curve), OK))
        gate = Text.assemble(("gate ", DIM), f"{g.get('gate_n', '?')} judges" if judged else
                             f"{g.get('gate_n', '?')}×{g.get('gate_repeats', '?')}/profile",
                             (f"  ±{g['est_rel_se']*100:.2f}% SE" if g.get("est_rel_se") else "", DIM))
        if self.progress:
            tag, d, tot = self.progress
            w = 18
            f = int(d / max(tot, 1) * w)
            gate.append(f"   gate {tag} ", style=DIM)
            gate.append("━" * f, style=ACCENT); gate.append("━" * (w - f), style=DIM)
            gate.append(f" {d}/{tot}", style=DIM)
        t.add_row(spark, gate)
        return t

    def agents_panel(self) -> Panel:
        t = Table(box=None, expand=True, show_edge=False, padding=(0, 1), header_style=DIM)
        t.add_column("", width=1); t.add_column("agent", style="bold", no_wrap=True)
        t.add_column("working on", ratio=2, no_wrap=True, overflow="ellipsis")
        t.add_column("context", no_wrap=True); t.add_column("steps", justify="right")
        t.add_column("time", justify="right", style=DIM); t.add_column("last action", ratio=3, no_wrap=True,
                                                                        overflow="ellipsis", style=DIM)
        now = time.time()
        order = sorted(self.agents.items(), key=lambda kv: (kv[1]["status"] != "run", -kv[1]["t0"]))
        for aid, a in order[:12]:
            if a["status"] == "run":
                icon = Text(SPIN[self.tick % len(SPIN)], style=ACCENT)
            else:
                icon = Text("✓", style=OK) if a["status"] == "ok" else Text("✗", style=BAD)
            ctx = _ctx_bar(a["ctx"])
            if a.get("compactions"):
                ctx.append(f" ⟲{a['compactions']}", style=INFO)
            t.add_row(icon, aid, a.get("title") or a.get("role", ""), ctx, str(a.get("turns", 0)),
                      _dur((a.get("t1") or now) - a["t0"]), a.get("text", ""))
        if not self.agents:
            t.add_row("", Text("no agents yet", style=DIM), "", "", "", "", "")
        return Panel(t, title="[bold]agents", title_align="left", box=box.ROUNDED, border_style=DIM)

    def gates_panel(self) -> Panel:
        t = Table(box=None, expand=True, show_edge=False, padding=(0, 1), header_style=DIM)
        t.add_column("cand", style="bold", no_wrap=True); t.add_column("gate", style=DIM)
        t.add_column("Δ vs champion", justify="right", no_wrap=True); t.add_column("verdict", no_wrap=True)
        t.add_column("idea", ratio=1, no_wrap=True, overflow="ellipsis", style=DIM)
        for e in list(self.gates)[:10]:
            v = e["verdict"].split(":")[0]
            color, label = VERDICT.get(v, (WARN, v))
            mean = e.get("mean")
            dcol = OK if (mean or 0) > 0 and math.isfinite(mean or float("nan")) else BAD if (mean or 0) < 0 else "white"
            t.add_row(e["cand"], e["gate"], Text(fmt_delta(mean, e.get("se")), style=dcol),
                      Text(label, style=color), e.get("title", ""))
        if not self.gates:
            t.add_row(Text("no evaluations yet", style=DIM), "", "", "", "")
        return Panel(t, title="[bold]gates", title_align="left", box=box.ROUNDED, border_style=DIM)

    def log_panel(self) -> Panel:
        t = Table.grid(padding=(0, 1), expand=True)
        t.add_column(style=DIM, no_wrap=True); t.add_column(ratio=1, overflow="fold")
        for ts, txt in list(self.log)[:12]:
            t.add_row(time.strftime("%H:%M", time.localtime(ts)), txt)
        return Panel(t, title="[bold]events", title_align="left", box=box.ROUNDED, border_style=DIM)

    def render(self):
        self.tick += 1
        self.consume()
        layout = Layout()
        layout.split_column(Layout(self.header(), size=6), Layout(self.agents_panel(), ratio=3),
                            Layout(name="bottom", ratio=2),
                            Layout(Text(" ctrl-c detach (the run keeps going) · arx steer \"…\" · "
                                        "arx stop", style=DIM), size=1))
        layout["bottom"].split_row(Layout(self.gates_panel(), ratio=1), Layout(self.log_panel(), ratio=1))
        return layout


def transcript(path: Path, full: bool = False, rule_style: str = "rule.line"):
    """Yield the renderables of one agent transcript (`arx log`; the TUI's log view)."""
    for line in path.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        for blk in (ev.get("message", {}) or {}).get("content", []) or []:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "text" and t == "assistant":
                yield Text.assemble(("›", f"bold {ACCENT}"), " ", blk["text"].strip())
            elif blk.get("type") == "tool_use":
                inp = blk.get("input", {})
                arg = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("query") or inp.get("url") or ""
                yield Text.assemble((f"⚙ {blk.get('name')}", "bold"), " ", (str(arg)[:300], "dim"))
            elif blk.get("type") == "tool_result":
                c = blk.get("content")
                c = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
                c = c if full else (c[:400] + (" …" if len(c) > 400 else ""))
                yield Text(f"  ↳ {c}", style="dim")
        if t == "system" and ev.get("subtype") == "compact_boundary":
            yield Rule(Text("context compacted", style=INFO), style=rule_style)
        if t == "result":
            yield Rule(Text(f"result · {ev.get('num_turns')} turns · ${float(ev.get('total_cost_usd') or 0):.2f}",
                            style="dim"), style=rule_style)


def watch(state_dir: Path, exit_when_idle: bool = False) -> None:
    console = Console()
    dash = Dashboard(state_dir)
    try:
        with Live(dash.render(), console=console, screen=True, refresh_per_second=6) as live:
            idle = 0
            while True:
                time.sleep(0.25)
                live.update(dash.render())
                if exit_when_idle:
                    idle = 0 if dash.state.running_pid() else idle + 1
                    if idle > 12:
                        break
    except KeyboardInterrupt:
        pass
    status(state_dir, console)


def status(state_dir: Path, console: Console | None = None) -> None:
    console = console or Console()
    dash = Dashboard(state_dir)
    dash.consume()
    console.print(dash.header())
    s = dash.state.data
    if s.get("history"):
        t = Table(box=box.SIMPLE_HEAD, header_style=DIM, title="champion lineage", title_justify="left")
        for col in ("gen", "candidate", "kind", "Δ", "cumulative", "what"):
            t.add_column(col)
        for h in s["history"][-12:]:
            t.add_row(str(h["gen"]), h["id"], h["kind"], fmt_delta(h["delta"], h["se"]),
                      f"{h['cum_gain']*100:+.2f}%", h["title"])
        console.print(t)
    console.print(dash.gates_panel())
