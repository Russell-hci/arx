"""`arx task`: v3 tasks run as pipelines a lead plans with you.

  arx task new "make a hard ML CTF challenge" ./materials --dial frugal
  arx task show            the graph, each node's state, tier and spend
  arx task edit            change the draft in $EDITOR (checked before it's saved)
  arx task run             start or continue the pipeline in the background
  arx task answer ID TEXT  answer a human node
  arx task save NAME       keep this pipeline for reuse (finished tasks are kept automatically)
  arx task templates       saved pipelines; `arx task new --from NAME` starts from one
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.table import Table

from . import pipeline
from .metacog import guard
from .config import CONFIG_NAME, STATE_DIRNAME, default_task, find_task
from .state import State

task_app = typer.Typer(help="Tasks: a pipeline of agents planned by a lead, which you can edit before it runs.",
                       no_args_is_help=True)
con = Console()


def _task(ws: Path, state: State):
    from .cli import _apply_overrides
    from .config import live_profile
    ov = json.loads(state.read_text("overrides.json") or "{}")
    task = find_task(ws) if (ws / CONFIG_NAME).exists() else default_task(ws, live_profile(state.dir))
    _apply_overrides(task, ov)
    return task


def show_graph(state: State) -> None:
    p = pipeline.load(state.dir)
    if not p:
        con.print("[yellow]No pipeline yet.")
        return
    status, costs = state["nodes"] or {}, state["node_costs"] or {}
    t = Table(box=None, pad_edge=False, title=f"pipeline v{p.get('version', '?')}", title_justify="left")
    for c in ("node", "type", "status", "model · effort", "needs", "spend", "what · why"):
        t.add_column(c, overflow="fold")
    for n in p["nodes"]:
        te = n.get("tier", "standard") + (f" · {n['effort']}" if n.get("effort") else "")
        t.add_row(n["id"], n["type"], status.get(n["id"], "pending"), te, ",".join(n.get("needs") or []) or "-",
                  f"${costs[n['id']]:.2f}" if n["id"] in costs else "",
                  f"{n.get('title', '')}\n[dim]{n.get('why', '')}")
    if p.get("summary"):
        con.print(f"[bold]{p['summary']}")
    con.print(t)
    for q in p.get("questions") or []:
        con.print(f"[yellow]? {q}")


@task_app.command("new")
def new(
    request: str = typer.Argument(..., help="What you want. Use @file.md to read it from a file."),
    paths: List[Path] = typer.Argument(None, help="Materials (default: cwd)."),
    workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
    dial: Optional[str] = typer.Option(None, "--dial", "--profile", "-p",
                                       help="Efficiency dial: frugal | balanced | thorough | max."),
    provider: Optional[str] = typer.Option(None, "--service", "--provider",
                                           help="AI service id (see `arx auth`)"),
    lead_tier: Optional[str] = typer.Option(None, "--lead-tier", help="Input agent / lead tier (default strong)."),
    lead_effort: Optional[str] = typer.Option(None, "--lead-effort", help="low | medium | high | xhigh"),
    budget: Optional[float] = typer.Option(None, "--budget", help="Task cap in USD (API services)."),
    from_saved: Optional[str] = typer.Option(None, "--from", help="Start from a saved pipeline (no drafting)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Start without asking (accepts the intent card)."),
    intent: str = typer.Option("ask", "--intent", help="auto: accept the intent card without asking."),
    foreground: bool = typer.Option(False, "--foreground", help="Run in this terminal."),
):
    """Draft a pipeline for a request, show it, and start it once you agree."""
    from . import lead
    from . import providers as provs
    from .cli import _check_claude, prepare_run
    provider = provider or provs.last_used()
    ok, why = provs.ready(provider) if provider in provs.services() else (False, "unknown service")
    if not ok:
        con.print(f"[red]✗ {provider}: {why}. See `arx auth`.")
        raise typer.Exit(1)
    if provs.get(provider).kind == "claude":
        _check_claude()
    if lead_tier and lead_tier not in pipeline.TIERS:
        con.print(f"[red]--lead-tier must be one of {', '.join(pipeline.TIERS)}")
        raise typer.Exit(2)
    if request.startswith("@"):
        request = Path(request[1:]).read_text()
    ws = prepare_run(request, paths or [Path.cwd()], workspace,
                     {"profile": dial, "provider": provider, "budget": budget, "mode": "pipeline",
                      "lead_tier": lead_tier, "lead_effort": lead_effort,
                      "intent": intent if intent == "auto" else None})
    provs.remember(provider)
    state = State(ws / STATE_DIRNAME)
    state["request"] = request
    task = _task(ws, state)
    if from_saved:
        from . import library
        tpl = library.load(from_saved)
        p, err = ({"task": request, "summary": tpl.get("summary", ""), "questions": [], "nodes": tpl["nodes"]}, "") \
            if tpl else (None, f"no saved pipeline {from_saved!r} (see `arx task templates`)")
    else:
        with con.status("the input agent is reading the workspace and drafting a pipeline…"):
            lt = {"model": pipeline.model_for(lead_tier) if lead_tier else None, "effort": lead_effort}
            p, err = lead.draft(task, state, request, lt)
    if not p:
        con.print(f"[red]✗ no valid pipeline: {err}")
        raise typer.Exit(1)
    pipeline.save(state.dir, p, note="first draft")
    show_graph(state)
    it = guard.load(state.dir) or guard.save(state.dir, guard.draft(request))
    con.print(guard.card(it))
    if yes:
        guard.confirm(state.dir, "flag")
    elif sys.stdin.isatty():
        ans = typer.prompt("start it? [y]es / [e]dit / [n]o", default="y").strip().lower()
        if ans.startswith("e"):
            edit(workspace=ws)
            ans = typer.prompt("start it now? [y/n]", default="y").strip().lower()
        if not ans.startswith("y"):
            con.print(f"saved. Start later with: [bold]arx task run -w {ws}")
            return
        guard.confirm(state.dir, "user")
    run(workspace=ws, foreground=foreground)


@task_app.command("show")
def show(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """The pipeline: each node's state, tier and effort, the lead's reason, and spend."""
    from .cli import locate
    show_graph(State(locate(workspace) / STATE_DIRNAME))


@task_app.command("edit")
def edit(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Edit the pipeline in $EDITOR. It's checked before it's saved; nodes that already ran can't change."""
    from .cli import locate
    state = State(locate(workspace) / STATE_DIRNAME)
    p = pipeline.load(state.dir)
    if not p:
        con.print("[yellow]No pipeline yet.")
        raise typer.Exit(1)
    tmp = state.dir / "tmp" / "pipeline-edit.json"
    tmp.parent.mkdir(exist_ok=True)
    keep = {k: p[k] for k in ("task", "summary", "questions") if k in p}
    tmp.write_text(json.dumps({"nodes": p["nodes"]}, indent=2, ensure_ascii=False))
    while True:
        subprocess.call([os.environ.get("EDITOR", "vi"), str(tmp)])
        try:
            q = {**keep, **json.loads(tmp.read_text())}
        except ValueError as e:
            con.print(f"[red]not valid JSON: {e}")
        else:
            status = state["nodes"] or {}
            changed = [n for n in q["nodes"] if status.get(n.get("id"), "pending") != "pending"
                       and n != pipeline.nodes(p).get(n.get("id"))]
            errs = pipeline.validate(q) + [f"{n['id']} already ran; add a new node instead" for n in changed]
            if not errs:
                v = pipeline.save(state.dir, q, note="edited by you")
                con.print(f"[green]✓[/] saved pipeline v{v}")
                return
            con.print("[red]" + "\n".join(errs))
        if not typer.confirm("edit again?", default=True):
            return


@task_app.command("run")
def run(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
        foreground: bool = typer.Option(False, "--foreground"),
        no_watch: bool = typer.Option(False, "--no-watch")):
    """Start or continue the pipeline in the background. A v2 task (arx.toml, no pipeline)
    opens as a one-loop pipeline."""
    from .cli import _plain_log, locate
    ws = locate(workspace)
    state = State(ws / STATE_DIRNAME)
    if not pipeline.load(state.dir):
        if not (ws / CONFIG_NAME).exists():
            con.print("[red]No pipeline and no arx.toml here. Use `arx task new`.")
            raise typer.Exit(1)
        pipeline.save(state.dir, pipeline.from_v2(state["request"] or ""), note="opened a v2 task")
    if state.running_pid():
        con.print("[yellow]Already running.")
    elif foreground:
        _plain_log(ws)
        _task_daemon(workspace=ws)
        time.sleep(1.0)
        return
    else:
        spawn(ws)
        con.print("[dim]running in the background. `arx task show` for the graph, `arx steer` to talk to the lead.")
    if not no_watch and not foreground:
        from .ui import watch as _watch
        _watch(ws / STATE_DIRNAME)


@task_app.command("save")
def save_cmd(name: str, workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Keep this task's pipeline for reuse: whole (`arx task new --from NAME`) or as a subgraph node."""
    from . import library
    from .cli import locate
    state = State(locate(workspace) / STATE_DIRNAME)
    p = pipeline.load(state.dir)
    if not p:
        con.print("[yellow]No pipeline yet.")
        raise typer.Exit(1)
    out = library.save(name, p, state["request"] or "")
    con.print(f"[green]✓[/] saved as [bold]{out.stem}[/] ({len(p['nodes'])} nodes)")


@task_app.command("templates")
def templates_cmd():
    """Saved pipelines, newest first (auto = kept by the retro after a task that worked)."""
    from . import library
    rows = library.listing()
    if not rows:
        con.print("[dim]No saved pipelines yet.")
        return
    t = Table(box=None, pad_edge=False)
    for c in ("name", "nodes", "kept", "summary"):
        t.add_column(c, overflow="fold")
    for r in rows:
        t.add_row(r["name"], str(r["nodes"]), "auto" if r["auto"] else "you", r["summary"] or r["request"][:80])
    con.print(t)


@task_app.command("undo")
def undo(node: Optional[str] = typer.Argument(None, help="Node id (default: list the snapshots)."),
         workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Put the workspace back as it was before a node ran (from its snapshot)."""
    from .cli import locate
    ws = locate(workspace)
    snaps = guard.snapshots(ws)
    match = [x for x in snaps if node and (x == node or x.rsplit("-", 1)[0] == node)]
    if not match:
        con.print("snapshots: " + (", ".join(snaps) or "none") if not node else f"[red]no snapshot for {node}")
        raise typer.Exit(0 if not node else 1)
    if State(ws / STATE_DIRNAME).running_pid():
        con.print("[red]stop the task first (arx stop)")
        raise typer.Exit(1)
    changed = guard.restore(ws, f"refs/arx/snap/{sorted(match)[-1]}")
    con.print(f"[green]✓[/] restored {len(changed)} file(s) to before {node}")


@task_app.command("answer")
def answer_cmd(node: str, text: str, workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Answer a human node's question, or `intent` / `redteam` (ok or a correction)."""
    from . import taskrun
    from .cli import locate
    taskrun.answer(locate(workspace) / STATE_DIRNAME, node, text)
    con.print(f"[green]✓[/] answered {node}")


def spawn(ws: Path) -> None:
    """Start the pipeline daemon detached (shared with the TUI) and wait for its lock."""
    state = State(ws / STATE_DIRNAME)
    log = open(state.dir / "daemon.log", "a")
    subprocess.Popen([sys.executable, "-m", "arx", "_task_daemon", "-w", str(ws)], cwd=ws, stdout=log,
                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(40):
        if state.running_pid():
            break
        time.sleep(0.1)


def _task_daemon(workspace: Path = typer.Option(..., "--workspace", "-w")):
    from . import agents
    from .taskrun import TaskRunner
    ws = workspace.resolve()
    state = State(ws / STATE_DIRNAME)
    if not state.acquire_lock():
        print("another run holds the lock", file=sys.stderr)
        raise typer.Exit(1)

    def _term(*_):
        agents.kill_all()
        state.emit("phase", phase="stopped", detail="killed")
        state["phase"] = "stopped"
        state.release_lock()
        os._exit(1)
    signal.signal(signal.SIGTERM, _term)
    try:
        why = TaskRunner(_task(ws, state), state).run()
        print(f"pipeline ended: {why}")
    except Exception as e:
        import traceback
        traceback.print_exc()
        state.emit("warn", text=f"task crashed: {e} (see .arx/daemon.log; `arx task run`)")
        state["phase"] = "crashed"
    finally:
        state.release_lock()
