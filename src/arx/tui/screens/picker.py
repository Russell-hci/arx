"""Choose a directory: fuzzy search over recent folders, git repos under ~ and typed paths,
a browse mode (DirectoryTree), and a live preview of what a run would copy."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Iterable

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import ContentSwitcher, DirectoryTree, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from ...ui import ACCENT, DIM, OK, SPIN, WARN
from .. import data
from .dialogs import ConfirmModal, highlight, screen_footer

KIND = {"cwd": ("●", "current folder"), "recent": ("○", "recent"), "repo": ("◇", "git repo"),
        "path": ("›", "")}


class BrowseTree(DirectoryTree):
    """DirectoryTree that hides dot-folders by default, shows only folders and walks up with ←/backspace."""
    BINDINGS = [Binding("enter", "choose", "use folder"), Binding("space", "toggle_node", "expand"),
                Binding("backspace,left", "parent", "parent"), Binding(".", "dots", "dot-folders"),
                Binding("tab", "screen.toggle_mode", "search")]
    ICON_NODE, ICON_NODE_EXPANDED, ICON_FILE = "▸ ", "▾ ", "  "     # plain glyphs, no emoji
    show_hidden = False

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        return [p for p in paths if (self.show_hidden or not p.name.startswith(".")) and _is_dir(p)]

    def action_choose(self) -> None:
        node = self.cursor_node
        if node and node.data:
            self.screen.choose(Path(node.data.path))

    def action_parent(self) -> None:
        node = self.cursor_node
        if node is not None and node.parent is not None and node.parent is not self.root and node.is_collapsed:
            self.move_cursor(node.parent)
            return
        here = Path(self.path).resolve()
        if here.parent != here:
            self.path = here.parent

    def action_dots(self) -> None:
        self.show_hidden = not self.show_hidden
        self.reload()
        self.notify(("showing" if self.show_hidden else "hiding") + " dot-folders", timeout=1.5)


def _is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


class PickerScreen(Screen):
    BINDINGS = [Binding("tab", "toggle_mode", "browse"),
                Binding("escape", "back", "back"),
                Binding("down", "move(1)", show=False), Binding("up", "move(-1)", show=False),
                Binding("pagedown", "move(8)", show=False), Binding("pageup", "move(-8)", show=False)]

    def __init__(self):
        super().__init__()
        self.recent: list[Path] = []
        self.repos: list[Path] = []
        self.paths: list[Path] = []          # path completions for the current query
        self.scanning = False
        self.estimates: dict[Path, data.Estimate] = {}
        self.preview_for: Path | None = None
        self.tick = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(Text.assemble(("◆ ", ACCENT), ("Choose a directory", "bold"),
                                       ("   its files become the run's materials", "dim")), classes="screen-title")
            with Horizontal(id="search-row"):
                yield Input(placeholder="search folders and repos, or type a path  ~/  ./  /", id="q")
                yield Static("", id="scan")
            with Horizontal(id="picker-body"):
                with ContentSwitcher(initial="results", id="switch"):
                    yield OptionList(id="results")
                    yield BrowseTree(self.app.cwd, id="tree")
                with Vertical(id="preview"):
                    yield Static("", id="pv-title")
                    yield Static("", id="pv-body")
        yield from screen_footer()

    def on_resize(self) -> None:
        self.preview_for = None      # re-render the preview at the new width
        self.call_after_refresh(self.refilter, self.query_one("#q", Input).value, True, False)

    def on_mount(self) -> None:
        self.query_one("#preview").border_title = "preview"
        self.query_one("#q", Input).focus()
        self.recent = [p for p in data.recent_dirs() if p != self.app.cwd.resolve()]
        self.repos, fresh = data.cached_repos()
        self.refilter("")
        self.set_interval(0.1, self._spin)
        if not fresh:
            self.scan()

    # ---------------------------------------------------------------- discovery (workers)
    @work(thread=True, exclusive=True, group="scan")
    def scan(self) -> None:
        worker = get_current_worker()
        self.scanning = True
        found: list[Path] = []

        def on_found(p: Path) -> None:
            found.append(p)
            if len(found) % 10 == 0:
                self.app.call_from_thread(self._repos_found, list(found), False)
        try:
            repos = data.scan_repos(cancelled=lambda: worker.is_cancelled, on_found=on_found)
        finally:
            self.scanning = False
        if not worker.is_cancelled:
            self.app.call_from_thread(self._repos_found, repos, True)

    def _repos_found(self, repos: list[Path], done: bool) -> None:
        known = set(self.repos)
        self.repos = repos if done else self.repos + [r for r in repos if r not in known]
        self.refilter(self.query_one("#q", Input).value, keep=True)

    def _spin(self) -> None:
        self.tick += 1
        scan = self.query_one("#scan", Static)
        if self.scanning:
            scan.update(Text.assemble((SPIN[self.tick % len(SPIN)] + " ", ACCENT), ("scanning ~ for repos", "dim")))
        else:
            scan.update(Text(f"{len(self.repos)} repos", style="dim"))

    @work(thread=True, exclusive=True, group="complete")
    def complete(self, q: str) -> None:
        paths = data.complete_path(q)
        if not get_current_worker().is_cancelled:
            self.app.call_from_thread(self._completed, q, paths)

    def _completed(self, q: str, paths: list[Path]) -> None:
        if self.query_one("#q", Input).value == q:
            self.paths = paths
            self.refilter(q, complete=False)

    # ---------------------------------------------------------------- results list
    @on(Input.Changed, "#q")
    def _query(self, ev: Input.Changed) -> None:
        self.refilter(ev.value)

    def refilter(self, q: str, keep: bool = False, complete: bool = True) -> None:
        q = q.strip()
        is_path = data.looks_like_path(q)
        if is_path and complete:
            self.complete(q)
        cands: list[tuple[str, Path]] = []
        if is_path:
            cands += [("path", p) for p in self.paths]
        else:
            self.paths = []
        cands += [("cwd", self.app.cwd)] + [("recent", p) for p in self.recent] + [("repo", p) for p in self.repos]
        seen, rows = set(), []
        for kind, p in cands:
            if p in seen:
                continue
            seen.add(p)
            shown = data.tilde(p)
            if kind == "path" or not q:
                score, pos = (10 ** 9 - len(rows), []) if kind == "path" else (0, [])
            else:
                m = data.fuzzy(q, shown)
                if not m:
                    continue
                score, pos = m
                score += {"cwd": 400, "recent": 250, "repo": 0}[kind]
            rows.append((score, kind, p, shown, pos))
        if q:
            rows.sort(key=lambda r: -r[0])
        ol = self.query_one("#results", OptionList)
        prev = ol.highlighted_option.id if keep and ol.highlighted_option else None
        opts = [self._option(kind, p, shown, pos) for _, kind, p, shown, pos in rows[:300]]
        ol.set_options(opts or [Option(Text("no matches · type a path like ~/code/project", style="dim"),
                                       disabled=True)])
        ids = [o.id for o in opts]
        ol.highlighted = ids.index(prev) if prev in ids else 0 if opts else None
        if opts:
            self.show_preview(Path(ol.highlighted_option.id))

    def _option(self, kind: str, p: Path, shown: str, pos: list[int]) -> Option:
        glyph, tag = KIND[kind]
        room = max(20, (self.query_one("#results").size.width or 70) - len(tag) - 8)
        if len(shown) > room:                     # keep the folder name visible: trim the middle
            cut = len(shown) - room + 1
            mid = max(2, shown.rfind("/") - cut)
            shown, pos = shown[:mid] + "…" + shown[mid + cut:], [i if i < mid else i - cut + 1 for i in pos
                                                                  if i < mid or i >= mid + cut]
        t = Text.assemble((f" {glyph} ", ACCENT if kind == "cwd" else DIM), no_wrap=True, overflow="ellipsis")
        t.append_text(highlight(shown, pos))
        if tag:
            t.append(f"  {tag}", style="dim italic")
        return Option(t, id=str(p))

    def action_move(self, d: int) -> None:
        if self.query_one("#switch", ContentSwitcher).current != "results":
            return
        ol = self.query_one("#results", OptionList)
        if ol.option_count:
            ol.highlighted = max(0, min(ol.option_count - 1, (ol.highlighted or 0) + d))

    @on(OptionList.OptionHighlighted, "#results")
    def _highlighted(self, ev: OptionList.OptionHighlighted) -> None:
        if ev.option.id:
            self.show_preview(Path(ev.option.id))

    @on(OptionList.OptionSelected, "#results")
    def _selected(self, ev: OptionList.OptionSelected) -> None:
        if ev.option.id:
            self.choose(Path(ev.option.id))

    @on(Input.Submitted, "#q")
    def _submit(self) -> None:
        opt = self.query_one("#results", OptionList).highlighted_option
        if opt and opt.id:
            self.choose(Path(opt.id))

    # ---------------------------------------------------------------- browse mode
    def action_toggle_mode(self) -> None:
        sw = self.query_one("#switch", ContentSwitcher)
        if sw.current == "results":
            sw.current = "tree"
            self.query_one("#q", Input).disabled = True
            tree = self.query_one(BrowseTree)
            tree.focus()
            if tree.cursor_node and tree.cursor_node.data:
                self.show_preview(Path(tree.cursor_node.data.path))
        else:
            sw.current = "results"
            q = self.query_one("#q", Input)
            q.disabled = False
            q.focus()

    @on(DirectoryTree.NodeHighlighted, "#tree")
    def _tree_highlight(self, ev: DirectoryTree.NodeHighlighted) -> None:
        if ev.node.data:
            self.show_preview(Path(ev.node.data.path))

    @on(DirectoryTree.DirectorySelected, "#tree")
    def _tree_click(self, ev: DirectoryTree.DirectorySelected) -> None:
        ev.stop()   # a click only expands/highlights; Enter chooses

    def action_back(self) -> None:
        if self.query_one("#switch", ContentSwitcher).current == "tree":
            self.action_toggle_mode()
        else:
            self.app.pop_screen()

    # ---------------------------------------------------------------- preview
    def show_preview(self, path: Path) -> None:
        if path == self.preview_for:
            return
        self.preview_for = path
        width = self.query_one("#preview").size.width - 4
        width = width if width > 10 else 60
        self.query_one("#pv-title", Static).update(Text(data.shorten(data.tilde(path), width),
                                                        style=f"bold {ACCENT}", no_wrap=True))
        self.query_one("#pv-body", Static).update(Text("…", style="dim"))
        self.preview(path)

    @work(thread=True, exclusive=True, group="preview")
    def preview(self, path: Path) -> None:
        worker = get_current_worker()
        time.sleep(0.12)                          # debounce fast scrolling
        if worker.is_cancelled:
            return
        info = {"git": data.git_summary(path), "top": data.top_level(path), "toml": data.has_config(path),
                "risky": data.is_risky_root(path)}
        if worker.is_cancelled:
            return
        est = self.estimates.get(path)
        self.app.call_from_thread(self._render_preview, path, info, est)
        if est and est.done:
            return

        def progress(e: data.Estimate) -> None:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._render_preview, path, info, e)
        est = data.estimate([path], cancelled=lambda: worker.is_cancelled, progress=progress)
        if est.done:
            self.estimates[path] = est
        if not worker.is_cancelled:
            self.app.call_from_thread(self._render_preview, path, info, est)

    def _render_preview(self, path: Path, info: dict, est: data.Estimate | None) -> None:
        if path != self.preview_for:
            return
        facts = Table.grid(padding=(0, 1))
        facts.add_column(style="dim", no_wrap=True)
        facts.add_column(overflow="fold")
        facts.add_row("git", info["git"])
        if est is None:
            facts.add_row("copy", Text("counting…", style="dim"))
        else:
            facts.add_row("copy", Text(est.describe() + ("" if est.done else "  counting…"),
                                       style=WARN if est.huge else ""))
        notes = Text()
        if info["toml"]:
            notes.append("✓ arx.toml found: intake will be skipped\n", style=OK)
        if info["risky"] or (est and est.huge):
            why = "home or root folder" if info["risky"] else "a lot to copy"
            notes.append(f"! {why}: you'll be asked to confirm\n", style=f"bold {WARN}")
        entries, total = info["top"]
        listing = Text(no_wrap=True, overflow="ellipsis")
        for name, is_dir in entries:
            listing.append("▸ " if is_dir else "  ", style=ACCENT if is_dir else DIM)
            listing.append(name + ("/" if is_dir else "") + "\n", style="dim" if name.startswith(".") else "")
        if total > len(entries):
            listing.append(f"  … {total - len(entries)} more\n", style="dim")
        if not entries:
            listing.append("(empty or unreadable)\n", style="dim")
        parts = [facts, Text("")] + ([notes] if notes else []) + [listing]
        self.query_one("#pv-body", Static).update(Group(*parts))

    # ---------------------------------------------------------------- choose
    def choose(self, path: Path) -> None:
        path = path.expanduser().resolve()
        if not _is_dir(path) or not os.access(path, os.R_OK):
            self.notify(f"Can't open {data.tilde(path)}.", severity="error")
            return
        if data.is_risky_root(path):
            self._confirm(path, None, "This is your home or root folder. arx would copy everything it can "
                                      "read from it into the workspace.")
            return
        est = self.estimates.get(path)
        if est and est.done:
            self._checked(path, est)
        else:
            self.notify("Checking size…", timeout=1.5)
            self.size_check(path)

    @work(thread=True, exclusive=True, group="choose")
    def size_check(self, path: Path) -> None:
        worker = get_current_worker()
        est = data.estimate([path], cancelled=lambda: worker.is_cancelled)
        if est.done and not worker.is_cancelled:
            self.estimates[path] = est
            self.app.call_from_thread(self._checked, path, est)

    def _checked(self, path: Path, est: data.Estimate) -> None:
        if est.huge:
            self._confirm(path, est, f"This would copy {est.describe()} into the workspace "
                                     f"(over {data.HUGE_FILES:,} files or ~2 GB).")
        else:
            self._go(path, est)

    def _confirm(self, path: Path, est: data.Estimate | None, why: str) -> None:
        def done(ok: bool | None) -> None:
            if ok:
                self._go(path, est)
        self.app.push_screen(ConfirmModal(f"Use {data.tilde(path)}?", why + "\n\nPick a smaller folder unless you "
                                          "really mean it.", yes="Use it anyway", danger=True), done)

    def _go(self, path: Path, est: data.Estimate | None) -> None:
        from .compose import ComposeScreen
        self.app.push_screen(ComposeScreen(path, est))
