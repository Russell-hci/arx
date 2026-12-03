"""Live run: `arx watch` as Textual widgets. `ui.Dashboard` folds the event log exactly as the
Rich dashboard does; this screen applies only what changed (cells, new rows, new log lines)."""
from __future__ import annotations

import math
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import DataTable, RichLog, Static
from textual.worker import get_current_worker

from ... import cli, pipeline
from ...config import STATE_DIRNAME
from ...evaluator import fmt_delta
from ...ui import ACCENT, BAD, DIM, OK, SPIN, VERDICT, WARN, Dashboard, _ctx_bar, _dur
from .. import data
from .dialogs import ConfirmModal, DirSuggester, PromptModal, TranscriptScreen, screen_footer
from .side import SidePanel

AGENT_COLS = [("icon", "", 1), ("agent", "agent", 9), ("title", "working on", 0), ("model", "model · effort", 18),
              ("ctx", "context", 16),
              ("turns", "steps", 5), ("time", "time", 7), ("text", "last action", 0)]


def _fit(s: str, w: int) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= w else s[:max(0, w - 1)] + "…"


class LiveScreen(Screen):
    BINDINGS = [Binding("c", "chat", "chat"), Binding("comma", "settings", "settings"),
                Binding("s", "steer", "steer", show=False), Binding("b", "btw", "btw", show=False),
                Binding("l", "log", "log"),
                Binding("x", "stop", "stop"), Binding("X", "stop_now", "stop now"),
                Binding("r", "resume", "resume"), Binding("e", "export", "export"),
                Binding("g", "toggle_gates", "gates"), Binding("v", "both", "chat+settings"),
                Binding("1", "pane('workflow')", "workflow", show=False),
                Binding("2", "pane('agents')", "agents", show=False),
                Binding("3", "pane('gates')", "gates", show=False),
                Binding("4", "pane('events')", "events", show=False),
                Binding("left_square_bracket", "side_width(-6)", "narrower", show=False),
                Binding("right_square_bracket", "side_width(6)", "wider", show=False),
                Binding("minus", "agents_height(-3)", "shorter", show=False),
                Binding("equals_sign", "agents_height(3)", "taller", show=False),
                Binding("q,escape", "back", "back")]

    def __init__(self, ws: Path):
        super().__init__()
        self.ws = ws
        self.dash: Dashboard | None = None
        self.new_logs: list[tuple[float, Text]] = []
        self.promotions: list[dict] = []
        self.gates_dirty = True
        self.rows: dict[str, tuple] = {}
        self.order: list[str] = []
        self.primed = False
        self.widths = (0, 0)

    def compose(self) -> ComposeResult:
        with Horizontal(id="split"):
            with Vertical(id="live"):
                yield Static("", id="needs-human")
                yield Static("", id="head")
                yield DataTable(id="workflow", cursor_type="row", zebra_stripes=False)
                yield DataTable(id="agents", cursor_type="row", zebra_stripes=False)
                with Horizontal(id="bottom"):
                    yield DataTable(id="gates", cursor_type="none")
                    yield RichLog(id="events", wrap=True, markup=False, max_lines=600, min_width=20)
            yield SidePanel(self.ws, id="side")
        yield from screen_footer()

    @property
    def binary(self) -> str:
        try:
            from ...config import CONFIG_NAME, load_config
            return load_config(self.ws / CONFIG_NAME)["agents"]["binary"]
        except Exception:
            return "claude"

    def on_mount(self) -> None:
        self.query_one("#side").display = False
        self.query_one("#needs-human").display = False
        self.side_w, self.flow_at, self.flow_sig = 50, 0.0, None
        wf = self.query_one("#workflow", DataTable)
        for c in ("node", "type", "status", "model · effort", "needs", "spend", "what"):
            wf.add_column(c, key=c)
        wf.display = pipeline.load(self.ws / STATE_DIRNAME) is not None
        for wid, title in (("#workflow", "workflow · 1-4 hide panes · [ ] - = resize"), ("#agents", "agents"),
                           ("#gates", "gates"), ("#events", "events")):
            self.query_one(wid).border_title = title
        gates = self.query_one("#gates", DataTable)
        for c in ("cand", "gate", "Δ vs champion", "verdict", "idea"):
            gates.add_column(c, key=c)
        self._layout()
        self.query_one("#agents").focus()
        self.poll()

    # ---------------------------------------------------------------- polling (one worker, no overlap)
    @work(thread=True, exclusive=True, group="poll")
    def poll(self) -> None:
        worker = get_current_worker()
        dash = Dashboard(self.ws / STATE_DIRNAME, on_event=self._on_event,
                         on_log=lambda t, txt: self.new_logs.append((t, txt)))
        self.dash = dash
        human_at = 0.0
        while not worker.is_cancelled:
            dash.tick += 1
            dash.consume()
            head = dash.header_grid()
            human = None
            if time.time() - human_at > 2:
                human_at = time.time()
                human = dash.state.read_text("NEEDS_HUMAN.md").strip()
                ask = dash.state.read_text("INTENT_ASK").strip()
                if ask:      # unattended start: the intent card waits for an ok, then auto-accepts
                    human = (human + "\n" if human else "") + "intent card awaiting review: answer ok or a " \
                        "correction in Steer (s)\n" + ask
            if worker.is_cancelled:
                return
            self.app.call_from_thread(self._apply, head, human)   # blocks until applied: no shared-state races
            self.primed = True
            time.sleep(0.25)

    def _on_event(self, e: dict) -> None:
        if e["kind"] == "gate":
            self.gates_dirty = True
        elif e["kind"] == "promote" and self.primed:
            self.promotions.append(e)

    # ---------------------------------------------------------------- apply (UI thread)
    def _apply(self, head, human: str | None) -> None:
        self.query_one("#head", Static).update(head)
        if human is not None:
            banner = self.query_one("#needs-human", Static)
            banner.display = bool(human)
            if human:
                lines = human.splitlines()
                body = "\n".join(lines[:8]) + (f"\n… ({len(lines) - 8} more lines in .arx/NEEDS_HUMAN.md)"
                                               if len(lines) > 8 else "")
                banner.update(Text.assemble(("⚠ needs you  ", f"bold {WARN}"), body))
        self._apply_agents()
        if time.time() - self.flow_at > 1:
            self.flow_at = time.time()
            self._apply_workflow()
        if self.gates_dirty:
            self.gates_dirty = False
            self._apply_gates()
        if self.new_logs:
            log = self.query_one("#events", RichLog)
            for t, txt in self.new_logs:
                log.write(Text.assemble((time.strftime("%H:%M ", time.localtime(t)), DIM), txt))
            self.new_logs.clear()
        side = self.query_one("#side", SidePanel)
        if side.display and self.dash:
            side.refresh_data(self.dash.state)
        for e in self.promotions:
            self.app.bell()
            self.notify(f"g{e['gen']} {e['cand']}  {fmt_delta(e['mean'], e['se'])}  {e.get('title', '')}",
                        title="★ new champion", timeout=8)
        self.promotions.clear()

    def _agent_cells(self, aid: str, a: dict, now: float) -> tuple:
        wt, wa = self.widths
        if a["status"] == "run":
            icon = Text(SPIN[self.dash.tick % len(SPIN)], style=ACCENT)
        else:
            icon = (Text("✓", style=OK) if a["status"] == "ok" else Text("⏸", style=WARN)
                    if a["status"] == "limited" else Text("✗", style=BAD))
        ctx = _ctx_bar(a["ctx"])
        if a.get("compactions"):
            ctx.append(f" ⟲{a['compactions']}", style="#61afef")
        if a.get("mc"):
            ctx.append(f" {a['mc'].split()[0]}", style=WARN)
        me = _fit((a.get("model") or "").removeprefix("claude-") + (f" · {a['effort']}" if a.get("effort") else ""), 18)
        return (icon, Text(aid, style="bold"), _fit(a.get("title") or a.get("role") or "", wt), Text(me, style=DIM), ctx,
                str(a.get("turns", 0)), Text(_dur((a.get("t1") or now) - a["t0"]), style=DIM),
                Text(_fit(a.get("text", ""), wa), style=DIM))

    def _apply_agents(self) -> None:
        table = self.query_one("#agents", DataTable)
        now = time.time()
        agents = self.dash.agents
        order = [aid for aid, _ in sorted(agents.items(), key=lambda kv: (kv[1]["status"] != "run", -kv[1]["t0"]))][:12]
        cells = {aid: self._agent_cells(aid, agents[aid], now) for aid in order}
        if order != self.order:                       # roster changed: rebuild rows (rare)
            keep = table.cursor_row
            table.clear()
            for aid in order:
                table.add_row(*cells[aid], key=aid)
            if not order:
                table.add_row("", Text("no agents yet", style=DIM), "", "", "", "", "", "", key="_none")
            self.order, self.rows = order, dict(cells)
            if order:
                table.move_cursor(row=min(keep, len(order) - 1))
            return
        for aid in order:                             # otherwise: only cells that changed
            old = self.rows.get(aid, ())
            for (key, _, _), new, prev in zip(AGENT_COLS, cells[aid], old):
                if str(new) != str(prev) or getattr(new, "style", None) != getattr(prev, "style", None):
                    table.update_cell(aid, key, new)
            self.rows[aid] = cells[aid]

    def _apply_gates(self) -> None:
        t = self.query_one("#gates", DataTable)
        t.clear()
        for e in list(self.dash.gates)[:10]:
            v = e["verdict"].split(":")[0]
            color, label = VERDICT.get(v, (WARN, v))
            mean = e.get("mean")
            dcol = OK if (mean or 0) > 0 and math.isfinite(mean or float("nan")) else BAD if (mean or 0) < 0 else ""
            t.add_row(Text(e["cand"], style="bold"), Text(e["gate"], style=DIM),
                      Text(fmt_delta(mean, e.get("se")), style=dcol), Text(label, style=color),
                      Text(_fit(e.get("title", ""), max(8, t.size.width - 44)), style=DIM))
        if not self.dash.gates:
            t.add_row(Text("no evaluations yet", style=DIM), "", "", "", "")

    # ---------------------------------------------------------------- layout
    def on_resize(self) -> None:
        self._layout()

    def _layout(self) -> None:
        w, h = self.size.width or self.app.size.width, self.size.height or self.app.size.height
        narrow = w < 110
        if narrow != self.has_class("narrow"):
            self.set_class(narrow, "narrow")
            self.refresh_bindings()
        self.set_class(h < 30, "short")
        if self.has_class("side-open") and not narrow:
            w -= getattr(self, "side_w", 50)                                    # the chat/settings column
        fixed = sum(width + 2 for _, _, width in AGENT_COLS if width) + 4 + 4 + 4
        flex = max(16, w - fixed)
        widths = (max(8, flex * 2 // 5), max(8, flex - flex * 2 // 5))
        table = self.query_one("#agents", DataTable)
        if widths != self.widths or not table.columns:
            self.widths = widths
            table.clear(columns=True)
            flex_w = iter(widths)
            for key, label, width in AGENT_COLS:
                table.add_column(label, key=key, width=width or next(flex_w))
            self.order = []   # rows are rebuilt at the new width on the next tick
            if self.dash:
                self._apply_agents()

    def _apply_workflow(self) -> None:
        wf = self.query_one("#workflow", DataTable)
        p = pipeline.load(self.ws / STATE_DIRNAME)
        if not p:
            return
        st = (self.state["nodes"] if self.state else None) or {}
        costs = (self.state["node_costs"] if self.state else None) or {}
        sig = (p.get("version"), tuple(sorted(st.items())), tuple(sorted(costs.items())))
        if sig == self.flow_sig:
            return
        self.flow_sig = sig
        if not wf.display and not self.has_class("hide-workflow"):
            wf.display = True
        keep = wf.cursor_row
        wf.clear()
        style = {"done": OK, "failed": BAD, "running": ACCENT, "stopped": WARN, "skipped": DIM}
        for n in p["nodes"]:
            s = st.get(n["id"], "pending")
            if n["type"] == "trigger":
                s = f"armed ×{(self.state['trigger_fired'] or {}).get(n['id'], 0)}" if self.state else "armed"
            icon = SPIN[self.dash.tick % len(SPIN)] if s == "running" and self.dash else "·"
            te = (n.get("tier") or "standard") + (f" · {n['effort']}" if n.get("effort") else "")
            wf.add_row(Text(n["id"], style="bold"), n["type"], Text(f"{icon} {s}", style=style.get(s, DIM)), te,
                       ",".join(n.get("needs") or []) or "-",
                       f"${costs[n['id']]:.2f}" if n["id"] in costs else "", _fit(n.get("title", ""), 50), key=n["id"])
        if p["nodes"]:
            wf.move_cursor(row=min(max(keep, 0), len(p["nodes"]) - 1))
        wf.border_title = f"workflow v{p.get('version', '?')} · 1-4 hide panes · [ ] - = resize"

    def action_pane(self, which: str) -> None:
        """Hide or show one pane (1 workflow, 2 agents, 3 gates, 4 events)."""
        w = self.query_one(f"#{which}")
        w.display = not w.display
        self.set_class(not w.display, f"hide-{which}")
        self.query_one("#bottom").display = self.query_one("#gates").display or self.query_one("#events").display

    def action_side_width(self, delta: int) -> None:
        self.side_w = max(36, min(110, self.side_w + delta))
        self.query_one("#side").styles.width = self.side_w
        self._layout()

    def action_agents_height(self, delta: int) -> None:
        self.agents_pct = max(15, min(85, getattr(self, "agents_pct", 45) + delta * 3))
        self.query_one("#agents", DataTable).styles.max_height = f"{self.agents_pct}%"

    def action_both(self) -> None:
        if self.side_w < 70:
            self.action_side_width(70 - self.side_w)
        self._side("both")

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "toggle_gates":
            return self.has_class("narrow")
        return True

    def action_toggle_gates(self) -> None:
        self.toggle_class("show-gates")

    # ---------------------------------------------------------------- actions
    @property
    def state(self):
        return self.dash.state if self.dash else None

    def action_back(self) -> None:
        side = self.query_one("#side", SidePanel)
        if side.display and self.focused is not None and side in self.focused.ancestors:
            self.query_one("#agents").focus()          # esc leaves the chat input first
            return
        if side.display:
            self._side(None)
            return
        self.app.pop_screen()

    # ---------------------------------------------------------------- chat and settings column
    def _side(self, which: str | None) -> None:
        """Open the right column on `which` ("chat" | "settings"), or close it (None / same key again)."""
        side = self.query_one("#side", SidePanel)
        cur = getattr(side, "mode", None) if side.display else None
        if which is None or (side.display and cur == which):
            side.display = False
            self.set_class(False, "side-open")
            self.query_one("#agents").focus()
        else:
            side.display = True
            self.set_class(True, "side-open")
            side.show(which)
            if self.dash:
                side.refresh_data(self.dash.state)
        self._layout()

    def action_chat(self) -> None:
        self._side("chat")

    def action_settings(self) -> None:
        self._side("settings")

    def action_steer(self) -> None:
        self._side("chat") if not self.query_one("#side").display else None
        self.query_one("#side", SidePanel).focus_input("steer")

    def action_btw(self) -> None:
        self._side("chat") if not self.query_one("#side").display else None
        self.query_one("#side", SidePanel).focus_input("btw")

    def action_log(self) -> None:
        agents_dir = self.ws / STATE_DIRNAME / "agents"
        table = self.query_one("#agents", DataTable)
        aid = None
        if self.order and table.cursor_row is not None and table.cursor_row < len(self.order):
            aid = self.order[table.cursor_row]
        path = agents_dir / f"{aid}.jsonl" if aid else None
        if not path or not path.exists():
            recent = sorted(agents_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
            path = recent[-1] if recent else None
        if not path:
            self.notify("No transcripts yet.", severity="warning")
            return
        self.app.push_screen(TranscriptScreen(path))

    def _stop(self, now: bool) -> None:
        if not self.state or not self.state.running_pid():
            self.notify("Not running.", severity="warning")
            return
        body = ("Kill the agents now? Work in progress this generation is lost; the champion is kept."
                if now else "Let the current generation finish, then stop. The champion is kept.")

        def done(ok: bool | None) -> None:
            if ok:
                msg = cli.stop_run(self.state, now)
                self.notify(Text.from_markup(msg).plain, severity="warning")
        self.app.push_screen(ConfirmModal("Stop now?" if now else "Stop after this generation?", body,
                                          yes="Stop now" if now else "Stop after this generation", danger=now), done)

    def action_stop(self) -> None:
        self._stop(False)

    def action_stop_now(self) -> None:
        self._stop(True)

    def action_resume(self) -> None:
        if self.state and self.state.running_pid():
            self.notify("Already running.")
            return
        self.notify("Resuming…")
        self.resume()

    @work(thread=True, exclusive=True, group="resume")
    def resume(self) -> None:
        if pipeline.load(self.ws / STATE_DIRNAME):
            from ...task_cli import spawn
            spawn(self.ws)
            return
        _, args = cli.resume_args(self.state)
        cli._spawn_daemon(self.ws, args)

    def action_export(self) -> None:
        if not self.state or not self.state["champion"]:
            self.notify("No champion yet.", severity="warning")
            return

        def done(dest: str | None) -> None:
            if dest:
                self.export(Path(dest).expanduser())
        self.app.push_screen(PromptModal("Export the champion to", "a new or empty folder",
                                         value=data.tilde(self.ws.parent / f"{self.ws.name}-result"),
                                         suggester=DirSuggester()), done)

    @work(thread=True, group="export")
    def export(self, dest: Path) -> None:
        try:
            msg = cli.export_champion(self.ws, dest.resolve())
            self.app.call_from_thread(self.notify, Text.from_markup(msg).plain, timeout=8)
        except Exception as e:
            self.app.call_from_thread(self.notify, f"Export failed: {e}", severity="error")

    @on(DataTable.RowSelected, "#agents")
    def _agent_selected(self) -> None:
        self.action_log()
