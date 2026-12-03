"""Home: brand, the two primary actions and recent runs."""
from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DataTable, Static

from ... import __version__, cli
from ...config import STATE_DIRNAME
from ...state import State
from ...ui import ACCENT, BAD, DIM, OK
from .. import data
from .dialogs import ChoiceModal, DirSuggester, PromptModal, screen_footer

class SetupNotice(Static):
    def on_click(self) -> None:
        self.screen.action_setup()


STATUS = {"running": ("●", OK), "stopped": ("○", DIM), "crashed": ("✗", BAD)}


class HomeScreen(Screen):
    BINDINGS = [Binding("n", "new", "new task"), Binding("o", "open", "open a task"),
                Binding("S", "setup", "setup"), Binding("q", "app.quit", "quit")]

    def compose(self) -> ComposeResult:
        with Vertical(id="home"):
            yield Static(Text.assemble(("◆ arx", f"bold {ACCENT}"), "   ",
                                       ("autoresearch on Claude Code", ""),
                                       "   ", (f"v{__version__}", "dim")), id="brand")
            yield SetupNotice(Text.assemble(("! ", "bold"), "arx isn't set up yet. Press ", ("S", "bold"),
                                            " to choose how freely agents may act (takes a minute)."),
                              id="setup-notice")
            with Horizontal(id="actions"):
                yield Button(Text.assemble(("＋ ", ""), "New task", ("  n", "dim")), id="new", variant="primary")
                yield Button(Text.assemble(("› ", ""), "Open a task", ("  o", "dim")), id="open")
            yield Static("Recent tasks", classes="section")
            yield DataTable(id="runs", cursor_type="row", show_header=True)
            yield Static("No tasks yet. Press n to start one.", id="empty", classes="muted")
        yield from screen_footer()

    def on_mount(self) -> None:
        t = self.query_one("#runs", DataTable)
        t.add_column("", key="st", width=1)
        t.add_column("task", key="run")
        t.add_column("phase", key="phase")
        t.add_column("gain", key="gain")
        t.add_column("last activity", key="last")
        t.display = False
        self.query_one("#empty").display = False
        self.query_one("#setup-notice").display = False
        self.refresh_runs()
        self.set_interval(4, self.refresh_runs)

    def on_screen_resume(self) -> None:
        self.refresh_runs()

    @work(thread=True, exclusive=True, group="runs")
    def refresh_runs(self) -> None:
        runs, configured = data.recent_runs(), data.config_exists()
        self.app.call_from_thread(self._fill, runs, configured)

    def _fill(self, runs: list[data.RunInfo], configured: bool) -> None:
        self.query_one("#setup-notice").display = not configured
        sig = [(r.path, r.status, r.phase, r.gain, data.ago(r.last)) for r in runs] + [self.size.width]
        if sig == getattr(self, "_sig", None):
            return
        self._sig = sig
        t = self.query_one("#runs", DataTable)
        keep = t.cursor_row
        t.clear()
        width = max(30, self.size.width - 50)
        for r in runs:
            glyph, color = STATUS.get(r.status, ("○", DIM))
            path = data.tilde(r.path.parent)
            if len(path) > width:
                path = "…" + path[-(width - 1):]
            name = Text.assemble((r.name, "bold"), "\n", (path, "dim"))
            phase = Text.assemble((r.status, color), "\n", (r.phase if r.phase != r.status else "", "dim"))
            gain = Text(r.gain, style=OK if r.gain.startswith("+") else "")
            t.add_row(Text(glyph, style=color), name, phase, gain, Text(data.ago(r.last), style="dim"),
                      key=str(r.path), height=2)
        t.display = bool(runs)
        self.query_one("#empty").display = not runs
        if runs:
            t.move_cursor(row=min(keep, len(runs) - 1))

    # ---------------------------------------------------------------- actions
    def action_new(self) -> None:
        from .picker import PickerScreen
        self.app.push_screen(PickerScreen())

    def action_open(self) -> None:
        here = next((d for d in [self.app.cwd, *self.app.cwd.parents] if (d / STATE_DIRNAME).is_dir()), None)

        def done(value: str | None) -> None:
            if not value:
                return
            ws = Path(value).expanduser().resolve()
            if not (ws / STATE_DIRNAME).is_dir():
                self.notify(f"{data.tilde(ws)} is not an arx workspace (no .arx/ folder).", severity="error")
                return
            self.open_workspace(ws)
        self.app.push_screen(PromptModal("Open a task", "path to a workspace, e.g. ~/proj/arx-make-tsp-faster",
                                         value=data.tilde(here) if here else "", suggester=DirSuggester()), done)

    def action_setup(self) -> None:
        from .setup import SetupScreen
        self.app.push_screen(SetupScreen(), lambda _: self.refresh_runs())

    @on(Button.Pressed)
    def _button(self, ev: Button.Pressed) -> None:
        {"new": self.action_new, "open": self.action_open}[ev.button.id]()

    @on(DataTable.RowSelected, "#runs")
    def _row(self, ev: DataTable.RowSelected) -> None:
        self.open_workspace(Path(ev.row_key.value))

    def open_workspace(self, ws: Path) -> None:
        info = data.run_info(ws)
        if not info or info.status == "running":
            self.app.open_run(ws)
            return
        word = "crashed" if info.status == "crashed" else "is stopped"

        def chosen(c: str | None) -> None:
            if c == "resume":
                self.resume(ws)
            elif c == "view":
                self.app.open_run(ws)
        self.app.push_screen(ChoiceModal(info.name, f"This run {word} (phase: {info.phase}).",
                                         [("resume", "Resume it and watch"), ("view", "Just look"),
                                          ("cancel", "Cancel")]), chosen)

    @work(thread=True, group="resume")
    def resume(self, ws: Path) -> None:
        state = State(ws / STATE_DIRNAME)
        if not state.running_pid():
            _, args = cli.resume_args(state)
            cli._spawn_daemon(ws, args)
        self.app.call_from_thread(self.app.open_run, ws)
