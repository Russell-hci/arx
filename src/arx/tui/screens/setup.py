"""`arx setup` as a screen. The choices are made here; validating, saving, building the lean
agent profile and testing auth all run through the same `profile` functions as the CLI."""
from __future__ import annotations

import shutil
import subprocess

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Input, RadioButton, RadioSet, RichLog, SelectionList, Static, Switch

from ... import profile as prof
from ...ui import ACCENT
from .. import data
from .dialogs import screen_footer

MODE_HELP = {
    "sandboxed": "hands-off; bash runs without prompts inside an OS sandbox (writes only in the workspace, "
                 "network only to package registries)",
    "bypass": "hands-off, no limits at all. Only on a VM, container or spare machine",
    "standard": "edits plus allow-listed tools; anything else is denied",
}


class SetupScreen(Screen[bool]):
    BINDINGS = [Binding("escape", "back", "back"), Binding("ctrl+s", "save", "save", priority=True)]

    def compose(self) -> ComposeResult:
        cfg = prof.load()
        sb = prof.sandbox_available()
        current = cfg.get("mode") or ("sandboxed" if sb else "standard")
        with VerticalScroll(id="setup"):
            yield Static(Text.assemble(("◆ ", ACCENT), ("arx setup", "bold")), classes="screen-title")
            checks = Text()
            for binary in ("claude", "git"):
                ok = shutil.which(binary)
                checks.append("✓ " if ok else "✗ ", style="green" if ok else "red")
                checks.append(binary + ("" if ok else "  (not found on PATH)") + "   ")
            yield Static(checks, id="checks")
            yield Static("Autonomy: how freely may agents act?", classes="section")
            with RadioSet(id="mode"):
                for m in prof.MODES:
                    note = "" if m != "sandboxed" or sb else "  (needs bubblewrap + socat)"
                    yield RadioButton(f"{m}  ·  {MODE_HELP[m]}{note}", value=m == current, name=m)
            yield Static("Share skills with the harness", classes="section")
            yield Static("Shared items form a library; each task's intake enables only the relevant ones.",
                         classes="muted")
            yield SelectionList[str](id="skills", classes="lib")
            yield Static("", id="skills-none", classes="muted")
            yield Static("Share plugins", classes="section")
            yield SelectionList[str](id="plugins", classes="lib")
            yield Static("", id="plugins-none", classes="muted")
            yield Static("Agent login", classes="section")
            yield Static("", id="auth", classes="muted")
            with Horizontal(id="token-row"):
                yield Button("Get a token (claude setup-token)", id="get-token", compact=True)
                yield Input(placeholder="paste the token here", password=True, id="token")
            yield Static("AI services", classes="section")
            yield Static("", id="services", classes="muted")
            with Horizontal(id="test-row"):
                yield Switch(value=True, id="test")
                yield Static("verify agent login with a tiny live call", classes="muted")
            with Horizontal(classes="buttons left"):
                yield Button("Save  ctrl+s", id="save", variant="primary")
                yield Button("Back", id="back")
            yield RichLog(id="setup-log", markup=True, wrap=True, auto_scroll=True)
        yield from screen_footer()

    @staticmethod
    def _services_text() -> Text:
        from ... import providers
        t = Text()
        for pid, p in providers.services().items():
            ok, why = providers.ready(pid)
            t.append("✓ " if ok else "· ", style="green" if ok else "yellow")
            t.append(f"{p.label}", style="bold")
            t.append(f"  {'ready' if ok else why}\n", style="dim")
        t.append("Add a key per task with ctrl+k on the new-task screen, or in a terminal: "
                 "`arx auth set <id>`; add any Anthropic- or OpenAI-compatible endpoint with `arx auth add`.",
                 style="dim")
        return t

    def on_mount(self) -> None:
        self.query_one("#setup-log").display = False
        for wid in ("#skills", "#plugins"):
            self.query_one(wid).display = False
        have = prof.has_agent_auth()
        self.query_one("#auth", Static).update(
            "✓ credentials found; agents get a clean, isolated profile." if have else
            "No token yet. Agents run in a clean Claude Code profile and need one "
            "(your own login lives in the system keychain).")
        self.query_one("#token-row").display = not have
        self.query_one("#services", Static).update(self._services_text())
        self.discover()

    @work(thread=True)
    def discover(self) -> None:
        cfg = prof.load().get("library", {})
        skills, plugins = prof.discover_skills(), prof.discover_plugins()
        self.app.call_from_thread(self._fill, skills, plugins, cfg)

    def _fill(self, skills: list[dict], plugins: list[dict], cfg: dict) -> None:
        for wid, found, chosen in (("#skills", skills, cfg.get("skills", [])),
                                   ("#plugins", plugins, cfg.get("plugins", []))):
            sl = self.query_one(wid, SelectionList)
            for f in found:
                sl.add_option((f"{f['name']}  " + (f["description"][:70] or ""), f["path"], f["path"] in chosen))
            sl.display = bool(found)
            self.query_one(wid + "-none", Static).update("" if found else f"none found in {data.tilde(prof.USER_CLAUDE)}")

    @on(Button.Pressed)
    def _button(self, ev: Button.Pressed) -> None:
        if ev.button.id == "save":
            self.action_save()
        elif ev.button.id == "back":
            self.action_back()
        elif ev.button.id == "get-token":
            with self.app.suspend():   # `claude setup-token` is interactive: hand it the real terminal
                subprocess.run(["claude", "setup-token"])
            self.query_one("#token", Input).focus()

    def action_back(self) -> None:
        self.dismiss(False)

    def action_save(self) -> None:
        rs = self.query_one(RadioSet)
        mode = rs.pressed_button.name if rs.pressed_button else "standard"
        skills = [p for p in self.query_one("#skills", SelectionList).selected if p]
        plugins = [p for p in self.query_one("#plugins", SelectionList).selected if p]
        token = self.query_one("#token", Input).value.strip()
        log = self.query_one("#setup-log", RichLog)
        log.display = True
        log.clear()
        self.query_one("#save", Button).disabled = True
        self.save(mode, skills, plugins, token, self.query_one("#test", Switch).value)

    @work(thread=True, exclusive=True)
    def save(self, mode: str, skills: list[str], plugins: list[str], token: str, test: bool) -> None:
        log = self.query_one("#setup-log", RichLog)

        def say(msg: str) -> None:
            self.app.call_from_thread(log.write, msg.strip("\n"))
        try:
            if token:
                prof.save_token(token)
            mode = prof.resolve_mode(mode, say=say)
            if test:
                say("[dim]testing agent login…")
            prof.finish_setup(prof.load(), mode, skills, plugins, prof.has_agent_auth(), test=test, say=say)
        except Exception as e:   # surface anything (bad token file, IO) instead of crashing the app
            say(f"[red]✗ {e}")
            self.app.call_from_thread(setattr, self.query_one("#save", Button), "disabled", False)
            return
        self.app.call_from_thread(self._saved)

    def _saved(self) -> None:
        self.notify("Setup saved.")
        self.set_timer(0.8, lambda: self.dismiss(True))
