"""Edit a task's pipeline before (and while) it runs: the graph by layer, an inspector for the
selected node, and a chat line to the lead. Every change is checked by `pipeline.validate` and
saved as a new version; nodes that already ran can't change (add a new node instead)."""
from __future__ import annotations

import json
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.screen import Screen
from textual.widgets import DataTable, Input, Label, Select, Static, TextArea

from ... import lead, library, pipeline
from ...config import STATE_DIRNAME
from ...metacog import guard
from ...state import State
from ...ui import ACCENT, BAD, OK, WARN
from .. import data
from .dialogs import ChoiceModal, ConfirmModal, PromptModal, screen_footer

TYPE_ICON = {"agent": "●", "fanout": "⫶", "loop": "↻", "branch": "◇", "human": "?", "trigger": "⚡", "subgraph": "▣"}
STATUS_STYLE = {"done": OK, "failed": BAD, "running": ACCENT, "skipped": "dim", "stopped": WARN}


class GraphTable(DataTable):
    """The graph list; dragging one node onto another makes the second wait for the first."""

    class Dragged(Message):
        def __init__(self, src: str, dst: str):
            super().__init__()
            self.src, self.dst = src, dst

    _drag_from: str | None = None

    def _key_at(self, ev) -> str | None:
        row = (ev.style.meta or {}).get("row") if ev.style else None
        if row is None or row < 0 or row >= self.row_count:
            return None
        return self.coordinate_to_cell_key(Coordinate(row, 0)).row_key.value

    def on_mouse_down(self, ev) -> None:
        self._drag_from = self._key_at(ev)

    def on_mouse_up(self, ev) -> None:
        src, dst, self._drag_from = self._drag_from, self._key_at(ev), None
        if src and dst and src != dst:
            self.post_message(self.Dragged(src, dst))


class PipelineEditorScreen(Screen):
    BINDINGS = [Binding("a", "add", "add node"), Binding("x", "remove", "delete"),
                Binding("c", "connect", "connect"), Binding("enter", "inspect", "inspect", show=False),
                Binding("ctrl+s", "save_node", "save node", priority=True),
                Binding("slash", "chat", "ask the lead"), Binding("m", "mermaid", "mermaid"),
                Binding("i", "insert", "insert saved"), Binding("S", "save_template", "save as template"),
                Binding("ctrl+r", "start", "start", priority=True), Binding("escape", "back", "back")]

    def __init__(self, ws: Path, request: str = "", draft: bool = False):
        super().__init__()
        self.ws, self.request, self.need_draft = ws, request, draft
        self.state = State(ws / STATE_DIRNAME)
        self.p: dict | None = pipeline.load(self.state.dir)
        self.sel: str | None = None
        self.busy = False

    # ---------------------------------------------------------------- layout
    def compose(self) -> ComposeResult:
        with Vertical(id="pe"):
            yield Static("", id="pe-title", classes="screen-title")
            yield Static("", id="pe-flow", classes="muted")
            yield Static("", id="pe-intent", classes="muted")
            with Horizontal(id="pe-body"):
                yield GraphTable(id="pe-graph", cursor_type="row", zebra_stripes=False)
                with VerticalScroll(id="pe-inspector"):
                    yield Static("", id="pe-node-head")
                    yield Label("title", classes="opt-label")
                    yield Input(id="pe-f-title")
                    yield Label("task", classes="opt-label")
                    yield TextArea(id="pe-f-task", soft_wrap=True, show_line_numbers=False, tab_behavior="focus")
                    with Horizontal(classes="opts"):
                        yield Label("tier", classes="opt-label")
                        yield Select([(t, t) for t in pipeline.TIERS], id="pe-f-tier", allow_blank=False,
                                     value="standard")
                        yield Label("effort", classes="opt-label")
                        yield Select([("default", "")] + [(e, e) for e in pipeline.EFFORTS[1:]], id="pe-f-effort",
                                     allow_blank=False, value="")
                    yield Label("needs (comma-separated ids)", classes="opt-label")
                    yield Input(id="pe-f-needs")
                    yield Label("outputs (files, comma-separated)", classes="opt-label")
                    yield Input(id="pe-f-outputs")
                    yield Label("done when this command passes", classes="opt-label")
                    yield Input(id="pe-f-done", placeholder="(optional) e.g. pytest -q tests/test_x.py")
                    yield Static("", id="pe-why", classes="muted")
            yield Static("", id="pe-lead", classes="muted")
            yield Input(id="pe-chat", placeholder="/ ask the lead to change the plan (e.g. \"add a security review before shipping\")")
        yield from screen_footer()

    def on_mount(self) -> None:
        t = self.query_one("#pe-graph", DataTable)
        for key, label in (("layer", "step"), ("id", "node"), ("type", "type"), ("st", "status"),
                           ("te", "model · effort"), ("needs", "needs"), ("est", "est."), ("title", "what")):
            t.add_column(label, key=key)
        self.refresh_all()
        if self.need_draft and not self.p:
            self.draft()
        else:
            t.focus()

    # ---------------------------------------------------------------- render
    def status(self) -> dict:
        return self.state["nodes"] or {}

    def refresh_all(self) -> None:
        self.p = pipeline.load(self.state.dir) or self.p
        t = self.query_one("#pe-graph", DataTable)
        keep = t.cursor_row
        t.clear()
        title = Text.assemble(("◆ ", ACCENT), ("Task pipeline", "bold"), ("  in  ", "dim"), (data.tilde(self.ws), "bold"))
        if not self.p:
            self.query_one("#pe-title", Static).update(title)
            self.query_one("#pe-flow", Static).update("the input agent is reading the workspace and drafting a "
                                                       "pipeline…" if self.busy else "No pipeline yet.")
            return
        st, depth = self.status(), pipeline.layers(self.p)
        total = 0.0
        rows = sorted(self.p["nodes"], key=lambda n: (depth.get(n["id"], 0), pipeline.order(self.p).index(n["id"])))
        for n in rows:
            est = lead.estimate(n)
            total += est if st.get(n["id"], "pending") == "pending" else 0
            s = st.get(n["id"], "pending") if n["type"] != "trigger" else "armed"
            te = (n.get("tier") or "standard") + (f" · {n['effort']}" if n.get("effort") else "")
            t.add_row(str(depth.get(n["id"], 0) + 1), Text(TYPE_ICON.get(n["type"], "·") + " " + n["id"], style="bold"),
                      n["type"], Text(s, style=STATUS_STYLE.get(s, "")), te, ",".join(n.get("needs") or []) or "-",
                      f"${est:.2f}" if est else "", n.get("title", ""), key=n["id"])
        if rows:
            ids = [n["id"] for n in rows]
            t.move_cursor(row=ids.index(self.sel) if self.sel in ids else min(max(keep, 0), len(rows) - 1))
        try:
            budget = lead.budget_text(self._arx_task(), self._prov())
        except Exception:
            budget = "?"
        title.append(f"  ·  v{self.p.get('version', '?')}  ·  {len(rows)} nodes  ·  est. ~${total:.2f} left"
                     f"  ·  budget {budget}", style="dim")
        self.query_one("#pe-title", Static).update(title)
        layers: dict[int, list[str]] = {}
        for n in rows:
            layers.setdefault(depth.get(n["id"], 0), []).append(n["id"])
        flow = "  →  ".join(", ".join(v) for _, v in sorted(layers.items()))
        summ = self.p.get("summary") or ""
        qs = "".join(f"\n? {q}" for q in self.p.get("questions") or [])
        self.query_one("#pe-flow", Static).update(Text(f"{summ}\n{flow}{qs}".strip()))
        self.show_intent()
        self.show_node(self.sel or (rows[0]["id"] if rows else None))

    def show_intent(self) -> None:
        """The intent card the run will be held to, and who verifies it; `/intent <correction>` edits it."""
        it = guard.load(self.state.dir)
        if not it:
            self.query_one("#pe-intent", Static).update("")
            return
        from ... import providers
        from ...config import CONFIG_NAME, default_task, find_task
        from ...metacog import conf, verify
        mc = conf((find_task(self.ws) if (self.ws / CONFIG_NAME).exists() else default_task(self.ws)).cfg)
        own = providers.for_state(self.state.dir)
        v = verify.service(own, mc.get("verify_service", "auto"))
        who = "you" if it.get("confirmed_by") == "user" else "not yet: starting accepts it"
        self.query_one("#pe-intent", Static).update(Text.assemble(
            (guard.card(it), ""), (f"\nVerifier: {v.label} ({mc.get('verify', 'auto')})"
                                   + (" · another model family" if v.id != own.id else ""), "dim"),
            (f"  ·  confirmed: {who}  ·  /intent <correction> to edit", "dim")))

    def show_node(self, nid: str | None) -> None:
        n = pipeline.nodes(self.p or {}).get(nid or "")
        self.sel = nid if n else None
        if not n:
            return
        s = self.status().get(nid, "pending")
        self.query_one("#pe-node-head", Static).update(Text.assemble(
            (f"{TYPE_ICON.get(n['type'], '·')} {nid}", "bold"), (f"  {n['type']} · {s}", "dim"),
            ("  (ran; read only)" if s != "pending" else "", WARN)))
        self.query_one("#pe-f-title", Input).value = n.get("title", "")
        task = n.get("task") or n.get("question") or json.dumps(n.get("jobs") or n.get("when") or "", indent=1)
        self.query_one("#pe-f-task", TextArea).text = task
        self.query_one("#pe-f-tier", Select).value = n.get("tier") or "standard"
        self.query_one("#pe-f-effort", Select).value = n.get("effort") or ""
        self.query_one("#pe-f-needs", Input).value = ", ".join(n.get("needs") or [])
        self.query_one("#pe-f-outputs", Input).value = ", ".join(n.get("outputs") or [])
        self.query_one("#pe-f-done", Input).value = (n.get("done") or {}).get("command", "")
        self.query_one("#pe-why", Static).update(f"why: {n.get('why', '')}" if n.get("why") else "")

    @on(DataTable.RowSelected, "#pe-graph")
    def _selected(self) -> None:
        self.action_inspect()

    @on(DataTable.RowHighlighted, "#pe-graph")
    def _highlight(self, ev: DataTable.RowHighlighted) -> None:
        if ev.row_key and ev.row_key.value:
            self.show_node(ev.row_key.value)

    # ---------------------------------------------------------------- edits
    def _arx_task(self):
        from ...task_cli import _task
        return _task(self.ws, self.state)

    def _prov(self):
        from ... import providers
        return providers.for_state(self.state.dir)

    def patch(self, ops: list[dict], note: str) -> bool:
        if not self.p:
            return False
        q, probs = pipeline.apply_patch(self.p, ops, self.status())
        if probs:
            self.notify("; ".join(probs), severity="error", timeout=8)
            return False
        v = pipeline.save(self.state.dir, q, note=note)
        self.notify(f"saved pipeline v{v}", timeout=2)
        self.refresh_all()
        return True

    def _split(self, wid: str) -> list[str]:
        return [x.strip() for x in self.query_one(wid, Input).value.split(",") if x.strip()]

    def action_save_node(self) -> None:
        n = pipeline.nodes(self.p or {}).get(self.sel or "")
        if not n:
            return
        body = self.query_one("#pe-f-task", TextArea).text.strip()
        cmd = self.query_one("#pe-f-done", Input).value.strip()
        s = {"title": self.query_one("#pe-f-title", Input).value.strip(),
             "tier": self.query_one("#pe-f-tier", Select).value, "effort": self.query_one("#pe-f-effort", Select).value,
             "needs": self._split("#pe-f-needs"), "outputs": self._split("#pe-f-outputs"), "pinned": True}
        if n["type"] in ("agent", "loop"):
            s["task"] = body
        elif n["type"] == "human":
            s["question"] = body
        if n["type"] == "agent":
            s["done"] = {**(n.get("done") or {}), "command": cmd} if cmd else {k: v for k, v in (n.get("done") or {}).items()
                                                                           if k != "command"}
        self.patch([{"op": "update", "id": n["id"], "set": s}], f"{n['id']} edited by you")

    def action_inspect(self) -> None:
        if self.sel:
            self.query_one("#pe-f-title", Input).focus()

    def action_add(self) -> None:
        if not self.p:
            return

        def made(text: str | None) -> None:
            if not text or not text.strip():
                return
            nid = pipeline.new_id(self.p, text)
            node = {"id": nid, "type": "agent", "title": text.strip()[:60], "task": text.strip(), "tier": "standard",
                    "effort": "", "why": "added by you", "needs": [self.sel] if self.sel else [], "pinned": True}
            if self.patch([{"op": "add", "node": node}], f"{nid} added by you"):
                self.sel = nid
                self.refresh_all()
        self.app.push_screen(PromptModal("New node", "what should this agent do?",
                                         help=f"runs after {self.sel or 'nothing'} · edit tier, effort and needs after"),
                             made)

    def action_remove(self) -> None:
        nid = self.sel
        if not nid:
            return

        def go(ok: bool | None) -> None:
            if ok and self.patch([{"op": "update", "id": nid, "set": {"pinned": False}}, {"op": "remove", "id": nid}],
                                 f"{nid} removed by you"):
                self.sel = None
                self.refresh_all()
        self.app.push_screen(ConfirmModal("Delete node", f"Delete {nid}? Nodes that needed it lose that input.",
                                          yes="Delete", danger=True), go)

    def action_connect(self) -> None:
        n = pipeline.nodes(self.p or {}).get(self.sel or "")
        if not n:
            return

        def done(text: str | None) -> None:
            if text is None:
                return
            needs = [x.strip() for x in text.split(",") if x.strip()]
            self.patch([{"op": "update", "id": n["id"], "set": {"needs": needs}}], f"{n['id']} rewired by you")
        others = ", ".join(i for i in pipeline.nodes(self.p) if i != n["id"])
        self.app.push_screen(PromptModal(f"{n['id']} runs after…", "ids, comma-separated",
                                         value=", ".join(n.get("needs") or []), help=f"nodes: {others}"), done)

    @on(GraphTable.Dragged)
    def _dragged(self, ev: GraphTable.Dragged) -> None:
        """Drop A on B: B now waits for A (drop again to undo)."""
        n = pipeline.nodes(self.p or {}).get(ev.dst)
        if not n:
            return
        needs = list(n.get("needs") or [])
        needs = [d for d in needs if d != ev.src] if ev.src in needs else needs + [ev.src]
        verb = "waits for" if ev.src in needs else "no longer waits for"
        if self.patch([{"op": "update", "id": ev.dst, "set": {"needs": needs}}], f"{ev.dst} {verb} {ev.src}"):
            self.notify(f"{ev.dst} {verb} {ev.src}", timeout=3)

    def action_insert(self) -> None:
        items = library.listing()
        if not self.p or not items:
            self.notify("No saved pipelines yet (S saves this one; finished tasks are saved too).")
            return

        def chosen(name: str | None) -> None:
            if not name:
                return
            nid = pipeline.new_id(self.p, name.removeprefix("auto-"))
            node = {"id": nid, "type": "subgraph", "use": name, "title": name, "why": "saved pipeline, added by you",
                    "needs": [self.sel] if self.sel else []}
            self.patch([{"op": "add", "node": node}], f"inserted saved pipeline {name}")
        self.app.push_screen(ChoiceModal("Insert a saved pipeline", f"after {self.sel or 'nothing'}",
                                         [(r["name"], f"{r['name']}  ·  {r['nodes']} nodes  ·  {r['summary'][:50]}")
                                          for r in items[:20]]), chosen)

    def action_save_template(self) -> None:
        if not self.p:
            return

        def named(name: str | None) -> None:
            if name and name.strip():
                out = library.save(name, self.p, self.state["request"] or self.request)
                self.notify(f"saved as {out.stem} (i inserts it into another task)")
        self.app.push_screen(PromptModal("Save this pipeline as", "a short name",
                                         value=library.slug(self.request or "pipeline", 24)), named)

    def action_mermaid(self) -> None:
        if not self.p:
            return
        out = self.state.dir / "pipeline.mmd"
        out.write_text(pipeline.mermaid(self.p, self.status()))
        self.notify(f"Mermaid saved to {data.tilde(out)}", timeout=6)

    # ---------------------------------------------------------------- the lead
    def action_chat(self) -> None:
        self.query_one("#pe-chat", Input).focus()

    @on(Input.Submitted, "#pe-chat")
    def _chat(self, ev: Input.Submitted) -> None:
        msg = ev.value.strip()
        if not msg or self.busy:
            return
        ev.input.value = ""
        if msg.lower().startswith("/intent ") and guard.load(self.state.dir):
            it = guard.load(self.state.dir)
            guard.save(self.state.dir, {**it, "user_notes": list(it.get("user_notes") or []) + [msg[8:].strip()]})
            self.show_intent()
            return
        if self.state.running_pid():   # the running lead owns its session: it hears this on its next wake
            self.state.steer(msg)
            self._say(f"sent to the running lead: {msg[:80]}")
            return
        self.revise(msg)

    def _say(self, text: str, style: str = "dim") -> None:
        self.query_one("#pe-lead", Static).update(Text(text, style=style))

    @work(thread=True, exclusive=True, group="lead")
    def draft(self) -> None:
        self.busy = True
        self.app.call_from_thread(self.refresh_all)
        self.app.call_from_thread(self._say, "lead: reading the workspace and drafting a pipeline…")
        try:
            ov = json.loads(self.state.read_text("overrides.json") or "{}")
            lt = {"model": pipeline.model_for(ov["lead_tier"]) if ov.get("lead_tier") else None,
                  "effort": ov.get("lead_effort")}
            self.state["request"] = self.request
            p, err = lead.draft(self._arx_task(), self.state, self.request, lt)
            if p:
                pipeline.save(self.state.dir, p, note="first draft")
        except Exception as e:   # surface it; the screen stays usable
            p, err = None, str(e) or type(e).__name__
        self.busy = False
        self.app.call_from_thread(self._say, f"lead: {p.get('summary', '')}" if p else f"✗ no valid pipeline: {err}",
                                  "" if p else BAD)
        self.app.call_from_thread(self.refresh_all)
        self.app.call_from_thread(self.query_one("#pe-graph", DataTable).focus)

    @work(thread=True, exclusive=True, group="lead")
    def revise(self, msg: str) -> None:
        self.busy = True
        self.app.call_from_thread(self._say, f"lead is revising: {msg[:80]}…")
        try:
            ov = json.loads(self.state.read_text("overrides.json") or "{}")
            lt = {"model": pipeline.model_for(ov["lead_tier"]) if ov.get("lead_tier") else None,
                  "effort": ov.get("lead_effort")}
            q, why = lead.revise(self._arx_task(), self.state, msg, lt)
            if q:
                q, probs = pipeline.apply_patch(self.p, _diff_ops(self.p, q, self.status()), self.status())
                if probs:
                    q, why = None, "; ".join(probs)
                else:
                    pipeline.save(self.state.dir, q, note=f"lead: {msg[:60]}")
        except Exception as e:
            q, why = None, str(e) or type(e).__name__
        self.busy = False
        self.app.call_from_thread(self._say, f"lead: {why}" if q else f"✗ {why}", "" if q else BAD)
        self.app.call_from_thread(self.refresh_all)

    # ---------------------------------------------------------------- run
    def action_start(self) -> None:
        if not self.p or self.busy:
            self.notify("No pipeline yet.", severity="warning")
            return
        errs = pipeline.validate(self.p)
        if errs:
            self.notify("; ".join(errs), severity="error")
            return
        if not self.state.running_pid():
            from ...task_cli import spawn
            it = guard.load(self.state.dir)
            if it and not it.get("confirmed_by"):
                guard.confirm(self.state.dir, "user")       # launching from the review screen confirms it
            spawn(self.ws)
        self.app.open_run(self.ws)

    def action_back(self) -> None:
        if self.focused and self.focused.id != "pe-graph":
            self.query_one("#pe-graph", DataTable).focus()
            return
        self.app.pop_screen()


def _diff_ops(before: dict, after: dict, status: dict[str, str]) -> list[dict]:
    """Turn a whole revised pipeline into patch ops. Nodes that ran and nodes you pinned are kept
    as they are, whatever the lead wrote for them."""
    old, new = pipeline.nodes(before), pipeline.nodes(after)
    fixed = {i for i, n in old.items() if status.get(i, "pending") != "pending" or n.get("pinned")}
    ops: list[dict] = [{"op": "remove", "id": i} for i in old if i not in new and i not in fixed]
    for i, n in new.items():
        if i not in old:
            ops.append({"op": "add", "node": n})
        elif n != old[i] and i not in fixed:
            ops.append({"op": "update", "id": i, "set": {k: v for k, v in n.items() if k != "id"}})
    return ops
