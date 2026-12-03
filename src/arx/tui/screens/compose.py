"""Compose the prompt, tweak options, review, launch (through `cli.prepare_run` + `cli._spawn_daemon`)."""
from __future__ import annotations

import tomllib
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import Screen
from textual.suggester import SuggestFromList
from textual.widgets import Collapsible, Input, Label, RadioButton, RadioSet, Select, Static, TextArea
from textual.worker import get_current_worker

from ... import cli, pipeline, presets, providers, usage
from ... import profile as prof
from ...config import CONFIG_NAME, DEFAULTS, STATE_DIRNAME
from ...ui import ACCENT, OK
from .. import data
from .dialogs import FilePickerModal, MaterialsModal, PromptModal, ReviewModal, screen_footer

MODELS = ["opus", "sonnet", "haiku", "fable", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
          "claude-fable-5-2"]
PLACEHOLDER = """\
What do you want? Messy is fine. For example:

  make our TSP solver find shorter tours, 1s limit, pure python, don't touch the tests
  accuracy on @data/val.csv is stuck at 81%; try anything that keeps inference under 50 ms
  rewrite the onboarding docs so a new hire can ship on day one (judge on clarity)

Type @ to mention a file."""


class MentionArea(TextArea):
    """TextArea that asks for a file picker when `@` starts a word."""

    class Mention(Message):
        pass

    async def _on_key(self, event) -> None:
        await super()._on_key(event)
        if event.character == "@" and not self.read_only:
            row, col = self.cursor_location
            before = self.document.get_line(row)[:max(0, col - 1)]
            if not before or before[-1].isspace() or before[-1] in "([\"'`":
                self.post_message(self.Mention())


class ComposeScreen(Screen):
    BINDINGS = [Binding("ctrl+enter,ctrl+s", "review", "review & launch", priority=True),
                Binding("ctrl+o", "options", "options", priority=True),
                Binding("ctrl+t", "materials", "materials", priority=True),
                Binding("ctrl+k", "set_key", "API key", priority=True),
                Binding("escape", "back", "back")]

    def __init__(self, folder: Path, estimate: data.Estimate | None = None):
        super().__init__()
        self.folder, self.estimate = folder, estimate
        self.materials: list[str] | None = None       # None = the whole folder
        self.files: list[str] = []
        self.ws_edited = False
        loop = dict(DEFAULTS["loop"])
        try:
            loop.update(tomllib.loads((folder / CONFIG_NAME).read_text()).get("loop", {}))
        except (OSError, ValueError):
            pass
        self.provider = providers.last_used()
        self.preset = presets.normalize(loop.get("profile") or prof.load().get("profile"))
        self.defaults = {"workers": int(loop.get("workers") if "workers" in loop and loop.get("workers") != 4
                                        else presets.overrides(self.preset)["loop"].get("workers", 2)),
                         "hours": float(loop.get("max_hours") or 0),
                         "budget": float(loop.get("max_total_usd") or 0),
                         "model": prof.load().get("model") or ""}

    def compose(self) -> ComposeResult:
        d = self.defaults
        with Vertical(id="compose"):
            yield Static(self._title(), id="compose-title", classes="screen-title")
            yield MentionArea(id="prompt", soft_wrap=True, show_line_numbers=False, tab_behavior="focus",
                              placeholder=PLACEHOLDER)
            with Horizontal(id="service-row"):
                yield Label("AI service", classes="opt-label")
                with RadioSet(id="service"):
                    for pid in providers.order():
                        yield RadioButton(providers.get(pid).label, value=(pid == self.provider),
                                          id=f"svc-{pid}")
            yield Static(self._service_note(), id="service-note", classes="muted")
            with Collapsible(title=self._suite_title(), collapsed=True, id="suite"):
                suite = providers.overrides_from_config(providers.get(self.provider))
                for tier in providers.TIERS:
                    with Horizontal(classes="opts"):
                        yield Label(f"{providers.TIER_LABELS[tier]} ({tier})", classes="opt-label suite-label")
                        yield Input(suite.models.get(tier, ""), id=f"suite-model-{tier}", classes="suite-model",
                                    suggester=SuggestFromList(providers.SUGGESTED[suite.kind], case_sensitive=False))
                        yield Select([("preset effort", "")] + [(e, e) for e in providers.EFFORT_CHOICES[1:]],
                                     value=suite.efforts.get(tier, ""), allow_blank=False,
                                     id=f"suite-effort-{tier}", classes="suite-effort")
                yield Static("Agents ask for a tier (the efficiency preset picks one per role); this sets the real "
                             "model and effort each tier uses on this service. Saved as your default.",
                             classes="muted")
            with Horizontal(id="dial-row"):
                yield Label("efficiency", classes="opt-label")
                with RadioSet(id="dial"):
                    for p in presets.ORDER:
                        yield RadioButton(presets.LABELS[p], value=(p == self.preset), id=f"dial-{p}")
            yield Static(self._dial_note(), id="dial-note", classes="muted")
            with Horizontal(id="lead-row", classes="opts"):
                yield Label("input agent", classes="opt-label")
                yield Select([(f"{t} tier", t) for t in pipeline.TIERS], value="strong", allow_blank=False,
                             id="lead-tier")
                yield Select([("default effort", "")] + [(e, e) for e in pipeline.EFFORTS[1:]], value="",
                             allow_blank=False, id="lead-effort")
                yield Static("plans the pipeline with you, then leads it", classes="muted")
            with Collapsible(title=self._options_title(), collapsed=True, id="options"):
                with Horizontal(classes="opts"):
                    yield Label("workers", classes="opt-label")
                    yield Input(placeholder=str(d["workers"]), type="integer", id="workers", classes="opt-num")
                    yield Label("hours", classes="opt-label")
                    yield Input(placeholder=f"{d['hours']:g}" if d["hours"] else "no limit", type="number",
                                id="hours", classes="opt-num")
                    yield Label("$ cap (API key)", classes="opt-label")
                    yield Input(placeholder=f"{d['budget']:g}" if d["budget"] else "no limit", type="number",
                                id="budget", classes="opt-num")
                with Horizontal(classes="opts"):
                    yield Label("model", classes="opt-label")
                    yield Input(placeholder=d["model"] or "per role, from the preset (set one to override all)", id="model",
                                suggester=SuggestFromList(MODELS, case_sensitive=False))
                with Horizontal(classes="opts"):
                    yield Label("red-team", classes="opt-label")
                    yield Select([("auto: only if intake flags a gameable goal", "auto"), ("on", "on"), ("off", "off")],
                                 value="auto", allow_blank=False, id="redteam")
                with Horizontal(classes="opts"):
                    yield Label("workspace", classes="opt-label")
                    yield Input(data.tilde(data.default_workspace(self.folder, "")), id="workspace")
                yield Static(id="opt-notes", classes="muted")
        yield from screen_footer()

    def on_mount(self) -> None:
        self.query_one("#prompt").focus()
        self._refresh_notes()
        self.load_files()

    # ---------------------------------------------------------------- text
    def _title(self) -> Text:
        t = Text.assemble(("◆ ", ACCENT), ("New task", "bold"), ("  in  ", "dim"), (data.tilde(self.folder), "bold"))
        if self.materials is not None:
            t.append(f"  ·  {len(self.materials)} selected item(s)", style="dim")
        elif self.estimate:
            t.append(f"  ·  {self.estimate.describe()}", style="dim")
        if data.has_config(self.folder):
            t.append("  ·  arx.toml found, intake skipped", style=OK)
        return t

    def _options(self) -> dict:
        def val(wid: str, cast):
            raw = self.query_one(f"#{wid}", Input).value.strip()
            try:
                v = cast(raw) if raw else None
            except ValueError:
                return None
            return v if v is None or not isinstance(v, (int, float)) or v > 0 else None
        rt = self.query_one("#redteam", Select).value
        return {"workers": val("workers", int), "hours": val("hours", float), "budget": val("budget", float),
                "model": val("model", str), "profile": self.preset, "provider": self.provider,
                "suite": self._suite() if self.provider != providers.DEFAULT or self._suite_changed_from_default()
                else None,
                "redteam": rt if rt in ("on", "off") else None,
                **({} if data.has_config(self.folder) else
                   {"mode": "pipeline", "lead_tier": self.query_one("#lead-tier", Select).value,
                    "lead_effort": self.query_one("#lead-effort", Select).value or None})}

    def _service_note(self) -> Text:
        p = providers.get(self.provider)
        ok, why = providers.ready(self.provider)
        t = Text(p.note, style="dim")
        if ok:
            t.append("  ·  ready", style=OK)
        else:
            t.append(f"  ·  {why}", style="bold yellow")
            if p.needs_key:
                t.append("  ·  ctrl+k to add a key", style="dim")
        return t

    def _suite(self) -> dict:
        if not self.is_mounted:
            p = providers.overrides_from_config(providers.get(self.provider))
            return {"models": dict(p.models), "efforts": dict(p.efforts)}
        models = {t: self.query_one(f"#suite-model-{t}", Input).value.strip() for t in providers.TIERS}
        efforts = {t: self.query_one(f"#suite-effort-{t}", Select).value or "" for t in providers.TIERS}
        return {"models": {k: v for k, v in models.items() if v}, "efforts": {k: v for k, v in efforts.items() if v}}

    def _suite_changed_from_default(self) -> bool:
        p = providers.get(self.provider)
        su = self._suite()
        return su["models"] != {k: v for k, v in p.models.items() if k in providers.TIERS} or bool(su["efforts"])

    def _suite_title(self) -> str:
        su = self._suite()
        parts = [su["models"].get(t, "?") + (f" ({su['efforts'][t]})" if su["efforts"].get(t) else "")
                 for t in providers.TIERS]
        return "Model suite · " + " / ".join(parts)

    @on(Input.Changed, ".suite-model")
    @on(Select.Changed, ".suite-effort")
    def _suite_changed(self) -> None:
        self.query_one("#suite", Collapsible).title = self._suite_title()

    @on(RadioSet.Changed, "#service")
    def _service(self, ev: RadioSet.Changed) -> None:
        self.provider = (ev.pressed.id or "").removeprefix("svc-") or self.provider
        self.query_one("#service-note", Static).update(self._service_note())
        p = providers.overrides_from_config(providers.get(self.provider))
        for t in providers.TIERS:
            inp = self.query_one(f"#suite-model-{t}", Input)
            inp.value = p.models.get(t, "")
            inp.suggester = SuggestFromList(providers.SUGGESTED[p.kind], case_sensitive=False)
            self.query_one(f"#suite-effort-{t}", Select).value = p.efforts.get(t, "")
        self.query_one("#suite", Collapsible).title = self._suite_title()
        self.query_one("#dial-note", Static).update(self._dial_note())

    def action_set_key(self) -> None:
        p = providers.get(self.provider)
        if not p.needs_key:
            self.notify("Claude account uses your Claude Code login; pick an API service to add a key, or run `arx auth add` for a new one.")
            return

        def save(key: str | None) -> None:
            if not key:
                return
            try:
                providers.set_key(p.id, key)
            except (ValueError, RuntimeError) as e:
                self.notify(str(e), severity="error")
                return
            self.notify(f"Saved the {p.label} key to the Keychain.")
            self.query_one("#service-note", Static).update(self._service_note())
        self.app.push_screen(PromptModal(f"API key for {p.label}", "sk-…", password=True,
                                         help="stored in the macOS Keychain · enter to save · esc to cancel"), save)

    def _dial_note(self) -> str:
        if self.provider != providers.DEFAULT:
            return presets.summary(self.preset).split(" · ", 1)[-1] + "  ·  billed per token by the service  ·  ←/→ to change"
        r = usage.read()
        p5 = usage.pct(r)
        now = f" · you are at {p5:.0f}% now" if p5 is not None else ""
        return presets.summary(self.preset) + now + "  ·  ←/→ to change"

    @on(RadioSet.Changed, "#dial")
    def _dial(self, ev: RadioSet.Changed) -> None:
        self.preset = (ev.pressed.id or "").removeprefix("dial-") or self.preset
        self.defaults["workers"] = presets.overrides(self.preset)["loop"].get("workers", self.defaults["workers"])
        self.query_one("#dial-note", Static).update(self._dial_note())
        self.query_one("#workers", Input).placeholder = str(self.defaults["workers"])
        self.query_one("#options", Collapsible).title = self._options_title()

    def _options_title(self) -> str:
        if not self.is_mounted:
            o = {"workers": None, "hours": None, "budget": None, "model": None, "profile": self.preset}
        else:
            o = self._options()
        d = self.defaults
        w = o["workers"] or d["workers"]
        h = o["hours"] or d["hours"]
        b = o["budget"] or d["budget"]
        m = o["model"] or d["model"] or "models from the preset"
        mats = "all materials" if self.materials is None else f"{len(self.materials)} item(s)"
        return (f"Options · {presets.LABELS[self.preset]} · {w} workers · {f'{h:g}h' if h else 'no time limit'} · "
                f"{f'${b:g} cap · ' if b else ''}{m} · {mats}")

    def _refresh_notes(self) -> None:
        mode = prof.load().get("mode") or "not set up yet"
        self.query_one("#opt-notes", Static).update(
            f"autonomy: {mode} (change it in setup)  ·  ctrl+t picks materials")

    @on(Input.Changed)
    def _opt_changed(self, ev: Input.Changed) -> None:
        if ev.input.id == "workspace":
            self.ws_edited = self.ws_edited or ev.input.has_focus
        self.query_one("#options", Collapsible).title = self._options_title()

    @on(TextArea.Changed, "#prompt")
    def _prompt_changed(self) -> None:
        if not self.ws_edited:
            ws = self.query_one("#workspace", Input)
            ws.value = data.tilde(data.default_workspace(self.folder, self.query_one("#prompt", TextArea).text))

    # ---------------------------------------------------------------- @ mentions
    @work(thread=True, exclusive=True, group="files")
    def load_files(self) -> None:
        worker = get_current_worker()
        files = data.list_files(self.folder, cancelled=lambda: worker.is_cancelled)
        self.files = files

    @on(MentionArea.Mention)
    def _mention(self) -> None:
        def chosen(rel: str | None) -> None:
            ta = self.query_one("#prompt", TextArea)
            if rel:
                ta.insert(rel + " ")
            ta.focus()
        self.app.push_screen(FilePickerModal(self.files), chosen)

    # ---------------------------------------------------------------- actions
    def action_back(self) -> None:
        self.app.pop_screen()

    def action_options(self) -> None:
        c = self.query_one("#options", Collapsible)
        c.collapsed = not c.collapsed
        if not c.collapsed:
            self.query_one("#workers", Input).focus()
        else:
            self.query_one("#prompt").focus()

    def action_materials(self) -> None:
        entries = [(n, d) for n, d in data.top_level(self.folder, limit=500)[0]
                   if n not in cli.SKIP_DIRS and not n.startswith("arx-")]

        def chosen(items: list[str] | None) -> None:
            if items is None:
                return
            self.materials = None if set(items) == {n for n, _ in entries} else items
            self.query_one("#compose-title", Static).update(self._title())
            self.query_one("#options", Collapsible).title = self._options_title()
        self.app.push_screen(MaterialsModal(entries, None if self.materials is None else set(self.materials)), chosen)

    def action_review(self) -> None:
        request = self.query_one("#prompt", TextArea).text.strip()
        if not request:
            self.notify("Write what you want first.", severity="warning")
            self.query_one("#prompt").focus()
            return
        ws = Path(self.query_one("#workspace", Input).value.strip() or
                  data.default_workspace(self.folder, request)).expanduser().resolve()
        if (ws / STATE_DIRNAME).exists():
            self.notify(f"{data.tilde(ws)} is already a workspace; pick another path (ctrl+o).", severity="error")
            return
        ok, why = providers.ready(self.provider)
        if not ok:
            self.notify(f"{providers.get(self.provider).label}: {why}."
                        + (" Press ctrl+k to add the key." if providers.get(self.provider).needs_key else ""),
                        severity="error")
            return
        if providers.get(self.provider).kind == "claude" and data.claude_missing():
            self.notify("`claude` isn't on PATH. Install Claude Code and log in first (https://code.claude.com).",
                        severity="error")
            return
        if not data.config_exists():
            from .setup import SetupScreen
            self.notify("First, a one-time setup.")
            self.app.push_screen(SetupScreen(), lambda ok: ok and self.action_review())
            return
        self._review(request, ws)

    def _review(self, request: str, ws: Path) -> None:
        o, d = self._options(), self.defaults
        self._suite_snapshot = self._suite()
        first = request.splitlines()[0]
        lines = request.count("\n") + 1
        mats = "everything" if self.materials is None else ", ".join(self.materials)
        if self.estimate and self.materials is None:
            mats += f"  ({self.estimate.describe()})"
        rows = [("directory", data.tilde(self.folder)), ("materials", mats),
                ("prompt", (first[:48] + ("…" if len(first) > 48 else "")) + (f"  (+{lines - 1} lines)" if lines > 1 else "")),
                ("AI service", providers.get(self.provider).label),
                ("model suite", self._suite_title().removeprefix("Model suite · ")),
                ("efficiency", presets.LABELS[self.preset] + "  (" + presets.summary(self.preset) + ")"),
                ("workers", str(o["workers"] or d["workers"])),
                ("red-team", o.get("redteam") or "auto (only if the goal can be gamed)"),
                ("hours", f"{o['hours'] or d['hours']:g}" if (o["hours"] or d["hours"]) else "no limit"),
                ("usage cap", "no new agent above 90% of your 5-hour window" if self.provider == providers.DEFAULT
                 else "none (pay per token; set a $ cap in options)"),
                ("model", o["model"] or d["model"] or "per role, from the preset"),
                ("autonomy", prof.load().get("mode", "standard")),
                ("input agent", f"{o['lead_tier']} tier" + (f" · {o['lead_effort']}" if o.get("lead_effort") else "")
                 + "  (drafts a pipeline you can edit before it starts)") if o.get("mode") == "pipeline"
                else ("mode", "arx.toml loop (v2)"),
                ("workspace", data.tilde(ws))]
        warnings = []
        if data.has_config(self.folder):
            warnings.append("arx.toml found: intake is skipped and its evaluator is used as is.")

        def go(ok: bool | None) -> None:
            if ok:
                self.launch(request, ws, o)
        self.app.push_screen(ReviewModal(rows, warnings), go)

    @work(thread=True, exclusive=True, group="launch")
    def launch(self, request: str, ws: Path, overrides: dict) -> None:
        self.app.call_from_thread(self.notify, "Building the workspace…", timeout=3)
        paths = [self.folder] if self.materials is None else [self.folder / m for m in self.materials]
        try:
            data.remember_dir(self.folder)
            providers.remember(self.provider)
            su = self._suite_snapshot
            providers.save_suite(self.provider, su["models"], su["efforts"])
            ws = cli.prepare_run(request, paths, ws, overrides)
            if overrides.get("mode") == "pipeline":
                from .pipeline_editor import PipelineEditorScreen
                self.app.call_from_thread(self.app.push_screen, PipelineEditorScreen(ws, request, draft=True))
                return
            cli._spawn_daemon(ws, ["--setup"])
        except BaseException as e:   # typer.Exit, OSError, git errors: report, stay on this screen
            msg = str(e) or type(e).__name__
            self.app.call_from_thread(self.notify, f"Launch failed: {msg}", severity="error", timeout=8)
            return
        self.app.call_from_thread(self.app.open_run, ws)
