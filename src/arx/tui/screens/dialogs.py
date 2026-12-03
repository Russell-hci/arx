"""Small reusable pieces: the footer hint, modals (confirm, prompt, pickers) and the transcript view."""
from __future__ import annotations

import asyncio
from pathlib import Path

from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.suggester import Suggester
from textual.widgets import Button, Footer, Input, OptionList, RichLog, SelectionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from ...ui import ACCENT, DIM, transcript
from .. import data

RUNS_KEEP_GOING = "◆ tasks run in the background · closing arx never stops one"


class Hint(Static):
    """One dim line above the key bindings; says that closing the app never stops a run."""

    def __init__(self, text: str = RUNS_KEEP_GOING, **kw):
        super().__init__(text, classes="hint", **kw)


def screen_footer() -> ComposeResult:
    yield Hint()
    yield Footer()


def highlight(text: str, positions: list[int], base: str = "") -> Text:
    t = Text(text, style=base, no_wrap=True, overflow="ellipsis")
    for i in positions:
        if i < len(text):
            t.stylize(f"bold {ACCENT}", i, i + 1)
    return t


class DirSuggester(Suggester):
    """Inline completion for typed directory paths."""

    def __init__(self):
        super().__init__(use_cache=False, case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        if not data.looks_like_path(value) or value.endswith("/"):
            return None
        hits = await asyncio.to_thread(data.complete_path, value, 2)
        for p in hits:
            shown = data.tilde(p) if value.startswith("~") else str(p)
            if shown.startswith(value) and shown != value:
                return shown + "/"
        return None


# ------------------------------------------------------------------ modals
class ConfirmModal(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "cancel"), Binding("y", "yes", "yes", show=False)]

    def __init__(self, title: str, body: str, yes: str = "Confirm", danger: bool = False):
        super().__init__()
        self.title_text, self.body, self.yes_label, self.danger = title, body, yes, danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog" + (" danger" if self.danger else "")):
            yield Static(self.title_text, classes="dialog-title")
            yield Static(self.body, classes="dialog-body")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="no")
                yield Button(self.yes_label, id="yes", variant="error" if self.danger else "primary")

    def on_mount(self) -> None:
        self.query_one("#no" if self.danger else "#yes").focus()

    def action_yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed)
    def _pressed(self, ev: Button.Pressed) -> None:
        self.dismiss(ev.button.id == "yes")


class PromptModal(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(self, title: str, placeholder: str = "", value: str = "", help: str = "",
                 suggester: Suggester | None = None, password: bool = False):
        super().__init__()
        self.title_text, self.placeholder, self.value, self.help = title, placeholder, value, help
        self.suggester, self.password = suggester, password

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.title_text, classes="dialog-title")
            yield Input(self.value, placeholder=self.placeholder, suggester=self.suggester, password=self.password,
                        id="answer")
            yield Static(self.help or "enter to confirm · esc to cancel", classes="dialog-help")

    @on(Input.Submitted)
    def _submit(self, ev: Input.Submitted) -> None:
        self.dismiss(ev.value.strip() or None)


class ChoiceModal(ModalScreen[str | None]):
    """A short vertical menu: [(id, label)]."""
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel")]

    def __init__(self, title: str, body: str, choices: list[tuple[str, str]]):
        super().__init__()
        self.title_text, self.body, self.choices = title, body, choices

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.title_text, classes="dialog-title")
            if self.body:
                yield Static(self.body, classes="dialog-body")
            yield OptionList(*[Option(label, id=cid) for cid, label in self.choices], classes="menu")

    @on(OptionList.OptionSelected)
    def _chosen(self, ev: OptionList.OptionSelected) -> None:
        self.dismiss(ev.option.id)


class FilePickerModal(ModalScreen[str | None]):
    """Fuzzy file picker behind `@` in the prompt editor."""
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel"),
                Binding("down", "move(1)", show=False), Binding("up", "move(-1)", show=False)]

    def __init__(self, files: list[str]):
        super().__init__()
        self.files = files

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static("@ mention a file", classes="dialog-title")
            yield Input(placeholder="type to filter", id="filter")
            yield OptionList(id="files", classes="picker")
            yield Static("enter to insert · esc to keep a plain @", classes="dialog-help")

    def on_mount(self) -> None:
        self._refilter("")

    @on(Input.Changed)
    def _changed(self, ev: Input.Changed) -> None:
        self._refilter(ev.value)

    def _refilter(self, q: str) -> None:
        scored = []
        for f in self.files:
            m = data.fuzzy(q, f)
            if m:
                scored.append((m[0], f, m[1]))
        scored.sort(key=lambda x: -x[0])
        ol = self.query_one("#files", OptionList)
        ol.set_options([Option(highlight(f, pos), id=f) for _, f, pos in scored[:200]])
        if scored:
            ol.highlighted = 0
        elif not self.files:
            ol.set_options([Option(Text("no files in this folder", style="dim"), disabled=True)])

    def action_move(self, d: int) -> None:
        ol = self.query_one("#files", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min(ol.option_count - 1, (ol.highlighted or 0) + d))

    @on(Input.Submitted)
    def _submit(self) -> None:
        ol = self.query_one("#files", OptionList)
        opt = ol.highlighted_option
        self.dismiss(opt.id if opt and not opt.disabled else None)

    @on(OptionList.OptionSelected)
    def _chosen(self, ev: OptionList.OptionSelected) -> None:
        self.dismiss(ev.option.id)


class MaterialsModal(ModalScreen[list[str] | None]):
    """Tick which top-level items of the folder become the run's materials."""
    BINDINGS = [Binding("escape", "dismiss(None)", "cancel"), Binding("a", "all", "all"),
                Binding("n", "none", "none"), Binding("ctrl+s", "done", "done", priority=True)]

    def __init__(self, entries: list[tuple[str, bool]], selected: set[str] | None):
        super().__init__()
        self.entries, self.selected = entries, selected

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static("Materials", classes="dialog-title")
            yield Static("Space toggles an item. Everything is included by default; ignored and "
                         "virtual-env folders are skipped either way.", classes="dialog-body")
            yield SelectionList[str](*[(("▸ " if d else "  ") + n + ("/" if d else ""), n,
                                        self.selected is None or n in self.selected) for n, d in self.entries],
                                     id="items", classes="picker")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Use these", id="ok", variant="primary")

    def action_all(self) -> None:
        self.query_one(SelectionList).select_all()

    def action_none(self) -> None:
        self.query_one(SelectionList).deselect_all()

    def action_done(self) -> None:
        chosen = list(self.query_one(SelectionList).selected)
        if not chosen:
            self.notify("Pick at least one item.", severity="warning")
            return
        self.dismiss(chosen)

    @on(Button.Pressed)
    def _pressed(self, ev: Button.Pressed) -> None:
        if ev.button.id == "ok":
            self.action_done()
        else:
            self.dismiss(None)


class ReviewModal(ModalScreen[bool]):
    """Everything a launch will do, one last time."""
    BINDINGS = [Binding("escape", "dismiss(False)", "back"),
                Binding("ctrl+enter,ctrl+s", "launch", "launch", priority=True)]

    def __init__(self, rows: list[tuple[str, str]], warnings: list[str]):
        super().__init__()
        self.rows, self.warnings = rows, warnings

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog wide"):
            yield Static("Ready to launch", classes="dialog-title")
            grid = Table.grid(padding=(0, 2))
            grid.add_column(style="dim", no_wrap=True)
            grid.add_column(overflow="fold")
            for k, v in self.rows:
                grid.add_row(k, v)
            yield Static(grid, classes="dialog-body review")
            for warn in self.warnings:
                yield Static(Text(f"! {warn}"), classes="dialog-warn")
            with Horizontal(classes="buttons"):
                yield Button("Back", id="back")
                yield Button("Launch  ↵", id="launch", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#launch").focus()

    def action_launch(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed)
    def _pressed(self, ev: Button.Pressed) -> None:
        self.dismiss(ev.button.id == "launch")


# ------------------------------------------------------------------ transcript
class TranscriptScreen(Screen):
    """`arx log <agent>` in a scrollable view (same formatting, via `ui.transcript`)."""
    BINDINGS = [Binding("escape,q", "app.pop_screen", "back"), Binding("f", "full", "full results"),
                Binding("g", "top", "top"), Binding("G", "bottom", "bottom")]

    def __init__(self, path: Path):
        super().__init__()
        self.path, self.full = path, False

    def compose(self) -> ComposeResult:
        yield Static(Text.assemble(("◆ ", ACCENT), ("transcript ", "bold"), (self.path.stem, f"bold {ACCENT}")),
                     classes="screen-title")
        yield RichLog(id="transcript", wrap=True, markup=False, highlight=False, auto_scroll=False, min_width=20)
        yield from screen_footer()

    def on_mount(self) -> None:
        self.query_one(RichLog).focus()
        self.call_after_refresh(self.load)      # after layout, so lines wrap at the real width

    @work(thread=True, exclusive=True)
    def load(self) -> None:
        worker = get_current_worker()
        log = self.query_one(RichLog)
        self.app.call_from_thread(log.clear)
        batch, n = [], 0
        for item in transcript(self.path, self.full, rule_style=DIM):
            if worker.is_cancelled:
                return
            batch.append(item)
            n += 1
            if len(batch) >= 200:
                self.app.call_from_thread(self._write, batch)
                batch = []
        self.app.call_from_thread(self._write, batch if n else [Text("(empty transcript)", style="dim")])

    def _write(self, items: list) -> None:
        log = self.query_one(RichLog)
        for it in items:
            log.write(it, expand=True)

    def action_full(self) -> None:
        self.full = not self.full
        self.load()

    def action_top(self) -> None:
        self.query_one(RichLog).scroll_home(animate=False)

    def action_bottom(self) -> None:
        self.query_one(RichLog).scroll_end(animate=False)
