"""`arx` with no arguments: a full-screen front end for starting and watching runs.

The app never owns a run. It starts runs through the same detached daemon as `arx start`
(`cli.prepare_run` + `cli._spawn_daemon`) and reads all run state from `.arx/`, so quitting
it, or the terminal, leaves every run going.
"""
from __future__ import annotations

import os
from pathlib import Path

from textual.app import App
from textual.binding import Binding
from textual.theme import Theme

from ..ui import ACCENT, BAD, OK, WARN

DARK = Theme(name="arx-dark", primary=ACCENT, secondary="#8a8580", accent=ACCENT, warning=WARN, error=BAD,
             success=OK, foreground="#e8e6e3", background="#1b1a19", surface="#232220", panel="#2c2b28",
             dark=True, variables={"arx-border": "#4a4743", "footer-key-foreground": ACCENT,
                                   "block-cursor-background": ACCENT,
                                   "input-selection-background": f"{ACCENT} 35%"})
LIGHT = Theme(name="arx-light", primary=ACCENT, secondary="#6b6760", accent=ACCENT, warning="#b07d12",
              error="#c0392b", success="#4c8c3a", foreground="#1f1e1d", background="#faf9f5", surface="#f1efe8",
              panel="#e7e4da", dark=False, variables={"arx-border": "#c9c4b8", "footer-key-foreground": ACCENT,
                                                      "block-cursor-background": ACCENT,
                                                      "input-selection-background": f"{ACCENT} 30%"})


def _prefers_light() -> bool:
    """ARX_THEME=light|dark wins; otherwise COLORFGBG (set by many terminals) hints the background."""
    choice = os.environ.get("ARX_THEME", "").lower()
    if choice in ("light", "dark"):
        return choice == "light"
    bg = os.environ.get("COLORFGBG", "").split(";")[-1]
    return bg in ("7", "15")


class ArxApp(App):
    CSS_PATH = Path(__file__).with_name("arx.tcss")
    TITLE = "arx"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+q", "quit", "quit", show=False, priority=True)]

    def __init__(self, cwd: Path | None = None):
        super().__init__()
        self.cwd = Path(cwd or os.getcwd()).resolve()

    def get_theme_variable_defaults(self) -> dict[str, str]:
        return {"arx-border": "#4a4743"}

    def on_mount(self) -> None:
        self.register_theme(DARK)
        self.register_theme(LIGHT)
        self.theme = LIGHT.name if _prefers_light() else DARK.name
        from .screens.home import HomeScreen
        self.push_screen(HomeScreen())

    # ---------------------------------------------------------------- navigation
    def open_run(self, ws: Path) -> None:
        """Show a run's live screen on top of Home (q returns to Home)."""
        from .screens.home import HomeScreen
        from .screens.live import LiveScreen
        while not isinstance(self.screen, HomeScreen) and len(self.screen_stack) > 1:
            self.pop_screen()
        self.push_screen(LiveScreen(ws))


def run() -> None:
    ArxApp().run()
