"""The live screen's right-hand column: Chat (Steer and Btw) and Settings (Run, Models, Account).

Steer changes the run: each message is queued in .arx/steer.jsonl (and STEER.md) and delivered
to the next generation's planner or lead and its workers; `/preset`, `/stop` and red-team y/n
answers also go through it. It runs no model of its own.

Btw never touches the run: questions go to a separate read-only Claude Code session (btw.py).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (ContentSwitcher, DataTable, Input, Label, RadioButton, RadioSet, RichLog,
                             Static, Switch, TabbedContent, TabPane)

from ... import btw, presets, profile, providers, usage
from ...ui import ACCENT, BAD, DIM, OK, WARN

ROLE_ORDER = ["intake", "redteam", "ideator", "planner", "worker", "merger", "diagnostics", "judge",
              "devjudge", "retro", "btw"]
ROLE_LABEL = {"ideator": "research lead", "devjudge": "dev judge", "judge": "gate judge", "retro": "retrospective"}


def _bar(pct: float | None, width: int = 20) -> Text:
    if pct is None:
        return Text("no reading yet", style=DIM)
    f = int(round(min(100.0, pct) / 100 * width))
    color = OK if pct < 70 else WARN if pct < 90 else BAD
    return Text.assemble(("━" * f, color), ("━" * (width - f), DIM), (f" {pct:.0f}%", "bold"))


def read_overrides(state_dir: Path) -> dict:
    try:
        return json.loads((state_dir / "overrides.json").read_text())
    except (OSError, ValueError):
        return {}


def write_overrides(state_dir: Path, **kw) -> dict:
    ov = read_overrides(state_dir)
    for k, v in kw.items():
        if v is None:
            ov.pop(k, None)
        else:
            ov[k] = v
    (state_dir / "overrides.json").write_text(json.dumps(ov))
    return ov


class SidePanel(Vertical):
    """Both tabs share one column; `show("chat"|"settings")` picks one."""

    def __init__(self, ws: Path, **kw):
        super().__init__(**kw)
        self.ws = ws
        self.sd = ws / ".arx"
        self.btw_model = btw.DEFAULT_MODEL
        self._steer_sig = None
        self._btw_n = -1
        self._acct_at = 0.0

    def compose(self) -> ComposeResult:
        with ContentSwitcher(initial="chat", id="side-switch"):
            with TabbedContent("Steer", "Btw", id="chat"):
                with TabPane("Steer", id="tab-steer"):
                    yield Static("", id="steer-ask")
                    yield RichLog(id="steer-log", wrap=True, markup=False, min_width=10)
                    yield Input(placeholder="steer the next generation · /preset max · /stop", id="steer-in")
                with TabPane("Btw", id="tab-btw"):
                    yield RichLog(id="btw-log", wrap=True, markup=False, min_width=10)
                    yield Input(placeholder="ask about the run (never affects it) · /model sonnet", id="btw-in")
            with TabbedContent("Run", "Models", "Account", id="settings"):
                with TabPane("Run", id="tab-run"):
                    with VerticalScroll():
                        yield Label("Efficiency vs performance", classes="side-label")
                        with RadioSet(id="preset"):
                            for p in presets.ORDER:
                                yield RadioButton(presets.LABELS[p], id=f"preset-{p}")
                        yield Static("", id="preset-note", classes="muted")
                        with Horizontal(classes="side-row"):
                            yield Switch(value=True, id="downshift")
                            yield Label("auto-downshift above 70% of the 5-hour window", classes="side-switch-label")
                        yield Static("", id="run-facts", classes="muted")
                with TabPane("Models", id="tab-models"):
                    yield DataTable(id="models", cursor_type="none", zebra_stripes=True)
                    yield Static("Set per-role models with [loop] profile = \"custom\" and [agents.<role>] in "
                                 "arx.toml. A change applies from the next generation.", classes="muted")
                with TabPane("Account", id="tab-account"):
                    yield Static("", id="account")

    def on_mount(self) -> None:
        self.border_title = "chat"
        t = self.query_one("#models", DataTable)
        for c in ("role", "model", "effort", "advisor"):
            t.add_column(c, key=c)
        self.query_one("#btw-log", RichLog).write(Text(
            "Ask anything about this run. Btw reads the journal, events and transcripts in its own "
            "session and never changes the run.", style=DIM))
        for rec in btw.history(self.sd)[-20:]:
            self._btw_line(rec["who"], rec["text"])
        self._btw_n = len(btw.history(self.sd))
        self._sync_settings()

    # ---------------------------------------------------------------- switching
    def show(self, which: str) -> None:
        """"chat", "settings", or "both" (chat above settings, each half the column)."""
        self.mode = which
        self.query_one("#side-switch", ContentSwitcher).current = "chat" if which == "both" else which
        self.query_one("#chat").display = which in ("chat", "both")
        self.query_one("#settings").display = which in ("settings", "both")
        self.set_class(which == "both", "both")
        self.border_title = "chat · settings" if which == "both" else which
        if which != "chat":
            self._sync_settings()

    def focus_input(self, tab: str) -> None:
        if getattr(self, "mode", "chat") != "both":
            self.show("chat")
        self.query_one("#chat", TabbedContent).active = f"tab-{tab}"
        self.query_one(f"#{tab}-in", Input).focus()

    # ---------------------------------------------------------------- periodic refresh (UI thread)
    def refresh_data(self, state) -> None:
        if not self.display:
            return
        notes = state.steer_queue()
        ask = state.read_text("REDTEAM_ASK").strip()
        intent = state.read_text("INTENT_ASK").strip()
        sig = (len(notes), tuple(n["delivered_gen"] for n in notes), ask, intent)
        if sig != self._steer_sig:
            self._steer_sig = sig
            log = self.query_one("#steer-log", RichLog)
            log.clear()
            if not notes:
                log.write(Text("Notes you send here reach the next generation's planner and workers.", style=DIM))
            for n in notes[-40:]:
                status = (Text(f"delivered to gen {n['delivered_gen']}", style=OK) if n["delivered_gen"]
                          else Text("queued", style=WARN))
                log.write(Text.assemble((time.strftime("%H:%M ", time.localtime(n["t"])), DIM), n["text"], "  ", status))
            box = self.query_one("#steer-ask", Static)
            box.display = bool(ask or intent)
            if intent:
                box.update(Text.assemble(("Intent card\n", f"bold {WARN}"), intent,
                                         ("\nType ok to accept, or a correction to keep with it.", DIM)))
            elif ask:
                box.update(Text.assemble(("Red-team? ", f"bold {WARN}"), ask,
                                         ("\nType y to run it or n to skip (runs in 10 min if no answer).", DIM)))
        if time.time() - self._acct_at > 2:
            self._acct_at = time.time()
            self._account(state)
            self._run_facts(state)

    # ---------------------------------------------------------------- steer
    @on(Input.Submitted, "#steer-in")
    def _steer(self, ev: Input.Submitted) -> None:
        text = ev.value.strip()
        ev.input.value = ""
        if not text:
            return
        screen = self.screen
        state = getattr(screen, "state", None)
        if state is None:
            self.notify("The run's state isn't loaded yet.", severity="warning")
            return
        low = text.lower()
        if (self.sd / "INTENT_ASK").exists() and not low.startswith("/"):
            state.write_text("INTENT_ANSWER", text)
            self.notify("Intent card " + ("accepted." if low in ("ok", "y", "yes") else "accepted with your correction."))
            return
        if (self.sd / "REDTEAM_ASK").exists() and low in ("y", "yes", "n", "no"):
            state.write_text("REDTEAM_ANSWER", low)
            self.notify("Red-team " + ("will run." if low.startswith("y") else "skipped."))
            return
        if low.startswith("/preset"):
            name = low.split(maxsplit=1)[1] if " " in low else ""
            if name not in presets.ORDER:
                self.notify("Use /preset frugal | balanced | thorough | max", severity="warning")
                return
            self._confirm(f"Switch to {presets.LABELS[name]}?", "It applies from the next generation; running agents "
                          "keep their model.", lambda: self.set_preset(name))
            return
        if low in ("/stop", "/stop now"):
            screen._stop(low.endswith("now"))
            return
        self._confirm("Send this to the run?", text, lambda: (state.steer(text),
                                                              self.notify("Queued for the next generation.")))

    def _confirm(self, title: str, body: str, then) -> None:
        from .dialogs import ConfirmModal
        self.app.push_screen(ConfirmModal(title, body, yes="Send" if title.startswith("Send") else "Yes"),
                             lambda ok: ok and then())

    # ---------------------------------------------------------------- btw
    def _btw_line(self, who: str, text: str) -> None:
        log = self.query_one("#btw-log", RichLog)
        if who == "you":
            log.write(Text.assemble(("you  ", f"bold {ACCENT}"), text))
        else:
            log.write(Text.assemble(("btw  ", "bold"), text))

    @on(Input.Submitted, "#btw-in")
    def _btw(self, ev: Input.Submitted) -> None:
        q = ev.value.strip()
        ev.input.value = ""
        if not q:
            return
        self.btw_model, q = btw.parse_model(q, self.btw_model)
        if not q:
            self.notify(f"Btw now uses {self.btw_model}.")
            return
        self._btw_line("you", q)
        self.query_one("#btw-log", RichLog).write(Text(f"… thinking ({self.btw_model})", style=DIM))
        self.ask_btw(q, self.btw_model)

    @work(thread=True, group="btw")
    def ask_btw(self, q: str, model: str) -> None:
        binary = getattr(self.screen, "binary", "claude")
        res = btw.ask(self.ws, q, model, binary=binary)
        text = res["answer"] or f"(could not answer: {res['error']})"
        self.app.call_from_thread(self._btw_line, "btw", text)

    # ---------------------------------------------------------------- settings
    def current_preset(self) -> str:
        ov = read_overrides(self.sd)
        try:
            st = json.loads((self.sd / "state.json").read_text())
        except (OSError, ValueError):
            st = {}
        return presets.normalize(ov.get("profile") or st.get("profile"))

    def set_preset(self, name: str) -> None:
        write_overrides(self.sd, profile=name)
        self.notify(f"{presets.LABELS[name]} from the next generation.")
        self._sync_settings()

    def _sync_settings(self) -> None:
        cur = self.current_preset()
        rs = self.query_one("#preset", RadioSet)
        btn = self.query_one(f"#preset-{cur}", RadioButton)
        if not btn.value:
            with rs.prevent(RadioSet.Changed):
                btn.value = True
        self.query_one("#preset-note", Static).update(presets.summary(cur) + "\napplies from the next generation")
        ov = read_overrides(self.sd)
        sw = self.query_one("#downshift", Switch)
        with sw.prevent(Switch.Changed):
            sw.value = ov.get("auto_downshift", True) is not False
        self._models(cur)

    @on(RadioSet.Changed, "#preset")
    def _preset_changed(self, ev: RadioSet.Changed) -> None:
        name = (ev.pressed.id or "").removeprefix("preset-")
        if name in presets.ORDER and name != self.current_preset():
            self.set_preset(name)

    @on(Switch.Changed, "#downshift")
    def _downshift(self, ev: Switch.Changed) -> None:
        write_overrides(self.sd, auto_downshift=bool(ev.value))
        self.notify("Auto-downshift " + ("on." if ev.value else "off."))

    def _models(self, name: str) -> None:
        cfg = None
        try:
            from ...config import CONFIG_NAME, load_config
            if (self.ws / CONFIG_NAME).exists():
                cfg = load_config(self.ws / CONFIG_NAME, name)
        except Exception:
            cfg = None
        agents = (cfg or {}).get("agents") or presets.overrides(name).get("agents", {})
        t = self.query_one("#models", DataTable)
        t.clear()
        for role in ROLE_ORDER:
            a = agents.get(role) or {}
            t.add_row(ROLE_LABEL.get(role, role), a.get("model") or "default", a.get("effort") or "—",
                      a.get("advisor") or "—")

    def _run_facts(self, state) -> None:
        ov = read_overrides(self.sd)
        eff = ov.get("effective_profile")
        lines = []
        if eff:
            lines.append(f"running {presets.LABELS.get(eff, eff)} for now (auto-downshift)")
        rt = ov.get("redteam") or "auto"
        lines.append({"auto": "red-team: only if intake flags a gameable goal",
                      "on": "red-team: on", "off": "red-team: off"}.get(rt, f"red-team: {rt}"))
        prov = providers.for_state(self.sd)
        lines.insert(0, f"AI service: {prov.label}")
        lines.append("caps: no new agent above 90% of the 5-hour window" if prov.id == providers.DEFAULT
                     else "caps: none from a usage window (pay per token)")
        self.query_one("#run-facts", Static).update("\n".join(lines))

    def _account(self, state) -> None:
        r = usage.read(self.sd)
        f, w = r.get("five_hour") or {}, r.get("seven_day") or {}
        t = Table.grid(padding=(0, 1))
        t.add_column(style=DIM, no_wrap=True)
        t.add_column()
        t.add_row("5-hour", _bar(f.get("pct")))
        if f.get("resets_at"):
            t.add_row("", Text(f"resets {usage.fmt_reset(f['resets_at'])}", style=DIM))
        t.add_row("weekly", _bar(w.get("pct")))
        if w.get("resets_at"):
            t.add_row("", Text("resets " + time.strftime("%a %-I:%M %p", time.localtime(w["resets_at"])).lower(),
                               style=DIM))
        tot = state.usage_totals()
        t.add_row("", "")
        t.add_row("this run", Text(f"~{tot['window_pct']:.0f}% of a 5-hour window", style="bold"))
        for m, u in sorted(tot["models"].items()):
            total_in = u["input"] + u["cache_read"] + u["cache_write"]
            t.add_row(Text(m[:22], style=DIM),
                      Text(f"{total_in / 1e6:.2f}M in ({u['cache_read'] / max(total_in, 1):.0%} cached) · "
                           f"{u['output'] / 1e3:.0f}k out", style=DIM))
        t.add_row("", "")
        lean = "isolated lean profile" if profile.isolated() else "your config, lean switches on"
        t.add_row("agents", Text(lean, style=DIM))
        t.add_row("sign in", Text("run `claude` and type /login if agents report an auth error", style=DIM))
        self.query_one("#account", Static).update(t)
