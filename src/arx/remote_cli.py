"""`arx ls`, `arx notify`, `arx serve`, `arx remote`: tasks at a glance and from your phone."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import notify, remote
from .config import STATE_DIRNAME

con = Console()
notify_app = typer.Typer(help="Phone pushes through ntfy for questions, finished tasks and budget warnings.",
                         no_args_is_help=True)


def ls() -> None:
    """Your tasks, newest first, with their state."""
    from . import cli, pipeline
    from .state import State
    try:
        items = [Path(p) for p in json.loads(cli.REGISTRY.read_text())]
    except (OSError, ValueError):
        items = []
    t = Table(box=None, pad_edge=False)
    for c in ("task", "state", "nodes", "updated", "workspace"):
        t.add_column(c)
    for ws in items:
        sd = ws / STATE_DIRNAME
        if not sd.exists():
            continue
        st = State(sd)
        phase = ("running" if st.running_pid() else st["phase"] or "?")
        p = pipeline.load(sd)
        nodes = ""
        if p:
            s = st["nodes"] or {}
            done = sum(1 for n in p["nodes"] if s.get(n["id"]) == "done")
            nodes = f"{done}/{len(p['nodes'])} done"
        ev = sd / "events.jsonl"
        upd = time.strftime("%b %d %H:%M", time.localtime(ev.stat().st_mtime)) if ev.exists() else ""
        t.add_row(ws.name, phase, nodes, upd, str(ws))
    con.print(t if t.row_count else "[dim]No tasks yet.")


@notify_app.command("set")
def notify_set(topic: Optional[str] = typer.Argument(None, help="ntfy topic (default: a new random one)."),
               server: Optional[str] = typer.Option(None, "--server", help=f"default {notify.DEFAULT_SERVER}"),
               serve_url: Optional[str] = typer.Option(None, "--serve-url",
                                                       help="where your phone reaches `arx serve`, e.g. "
                                                            "http://my-mac.tailnet.ts.net:8765")):
    """Turn pushes on. Subscribe to the same topic in the ntfy app on your phone."""
    c = notify.configure(topic or notify.settings()["topic"] or notify.random_topic(), server, serve_url)
    con.print(f"[green]✓[/] pushes go to [bold]{c['server']}/{c['topic']}[/]. Subscribe to that topic in the ntfy app.")
    if not c["serve_url"]:
        con.print("[dim]Answer buttons need `arx serve` reachable from your phone; set --serve-url to add them.")


@notify_app.command("off")
def notify_off():
    """Stop pushes."""
    notify.configure(topic="")
    con.print("pushes are off")


@notify_app.command("test")
def notify_test():
    """Send one test push."""
    ok = notify.push("arx test", "pushes work", wait=True)
    con.print("[green]✓[/] sent" if ok else "[red]✗ not sent (no topic set, or the server refused)")


def serve(host: str = typer.Option("127.0.0.1", "--host", help="use your Tailscale address to reach it from your phone"),
          port: int = typer.Option(8765, "--port")):
    """Answer links for the buttons on ntfy pushes (signed; nothing else is reachable)."""
    remote.serve(host, port)


def remote_cmd(name: str = typer.Option("arx", "--name", help="the session's name in the Claude app"),
               folder: Optional[Path] = typer.Option(None, "--dir", help="where the session runs (default: cwd)")):
    """A Remote Control session on your Claude login that can run arx commands, for your phone."""
    con.print("[dim]Starting Claude Code with Remote Control. Open it in the Claude app under Code.")
    remote.run_bridge((folder or Path.cwd()).resolve(), name)
