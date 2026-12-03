"""`arx` CLI — a strong autoresearch loop on Claude Code.

Operator commands : start, resume, watch, status, steer, stop, export, doctor, log
Agent tools       : eval, compare, inspect   (used by agents inside their worktrees)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import List, Optional

import typer
from rich import box
from rich.console import Console
from rich.table import Table

from . import __version__, gitops
from .config import CONFIG_NAME, STATE_DIRNAME, Task, default_task, find_task
from .state import State

app = typer.Typer(add_completion=True, no_args_is_help=True, rich_markup_mode="rich",
                  help="◆ [bold]arx[/] — autoresearch on Claude Code. Hand it a task and walk away. Parallel Claude Code agents "
                       "hill-climb any verifiable task against an evaluator they cannot touch.")
con = Console()

from .auth_cli import auth_app  # noqa: E402
from .task_cli import _task_daemon, task_app  # noqa: E402
from .remote_cli import ls, notify_app, remote_cmd
from .remote_cli import serve as serve_cmd

app.add_typer(auth_app, name="auth")
app.add_typer(task_app, name="task")
app.add_typer(notify_app, name="notify")
metacog_app = typer.Typer(no_args_is_help=True, help="Metacognition telemetry: what fired, what it cost, how calibrated.")
app.add_typer(metacog_app, name="metacog")
app.command("ls")(ls)
app.command("serve")(serve_cmd)
app.command("remote")(remote_cmd)
app.command("_task_daemon", hidden=True)(_task_daemon)
HOME = Path(os.environ.get("ARX_HOME") or Path.home() / ".arx")
REGISTRY = HOME / "workspaces.json"
BIG_FILE = 20 * 1024 * 1024
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", STATE_DIRNAME, ".mypy_cache", ".pytest_cache"}


# ============================================================ workspace helpers
def _register(ws: Path) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    try:
        items = json.loads(REGISTRY.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        items = []
    items = [str(ws)] + [i for i in items if i != str(ws)]
    REGISTRY.write_text(json.dumps(items[:50], indent=2))


def locate(workspace: Optional[Path]) -> Path:
    """Explicit -w > the workspace containing cwd > the most recent workspace."""
    if workspace:
        return workspace.resolve()
    if os.environ.get("ARX_TASK_ROOT"):
        return Path(os.environ["ARX_TASK_ROOT"])
    from .config import main_checkout
    for d in [Path.cwd(), *Path.cwd().parents]:
        if (d / STATE_DIRNAME).is_dir() or (d / CONFIG_NAME).exists():
            return main_checkout(d) or d
    try:
        for i in json.loads(REGISTRY.read_text()):
            if (Path(i) / STATE_DIRNAME).is_dir():
                return Path(i)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    con.print("[red]No arx workspace here and none registered. Run `arx start` first.")
    raise typer.Exit(1)


def _slug(text: str) -> str:
    words = re.findall(r"[a-zA-Z0-9]+", text.lower())[:5]
    return "-".join(words) or "task"


def _iter_materials(paths: list[Path]):
    """Yield (source file, relative destination) pairs, honoring .gitignore inside git repos.
    A generator so callers (the TUI's size estimate) can stop early on huge trees."""
    for p in paths:
        p = p.resolve()
        if p.is_file():
            yield p, Path(p.name)
            continue
        base = p
        listed = None
        if gitops.is_repo(p):
            try:
                listed = gitops.git(p, "ls-files", "-co", "--exclude-standard").splitlines()
            except gitops.GitError:
                listed = None
        if listed is not None:
            for rel in listed:
                f = p / rel
                if f.is_file() and not any(part in SKIP_DIRS for part in Path(rel).parts):
                    yield f, (Path(rel) if len(paths) == 1 else Path(p.name) / rel)
        else:
            for f in p.rglob("*"):
                rel = f.relative_to(base)
                if f.is_file() and not any(part in SKIP_DIRS or part.startswith("arx-") for part in rel.parts):
                    yield f, (rel if len(paths) == 1 else Path(p.name) / rel)


def _materials(paths: list[Path]) -> list[tuple[Path, Path]]:
    """(source file, relative destination) pairs, honoring .gitignore inside git repos."""
    return list(_iter_materials(paths))


def make_workspace(request: str, paths: list[Path], dest: Optional[Path]) -> Path:
    ws = (dest or Path.cwd() / f"arx-{_slug(request)}").resolve()
    if (ws / STATE_DIRNAME).exists():
        con.print(f"[yellow]Workspace {ws} already exists — use `arx resume` or pick --workspace.")
        raise typer.Exit(1)
    ws.mkdir(parents=True, exist_ok=True)
    linked = 0
    for src, rel in _materials(paths):
        if ws in src.parents or src == ws:
            continue
        dst = ws / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.stat().st_size > BIG_FILE:      # checkpoints, datasets: link, don't copy
            dst.symlink_to(src)
            linked += 1
        else:
            shutil.copy2(src, dst)
    (ws / "REQUEST.md").write_text(request.strip() + "\n")
    gitops.ensure_repo(ws)
    gitops.commit_all(ws, "arx: materials")
    _register(ws)
    con.print(f"[bold #c96442]◆[/] workspace [bold]{ws}[/]" + (f"  [dim]({linked} large file(s) linked)" if linked else ""))
    return ws


def prepare_run(request: str, paths: list[Path], dest: Optional[Path], overrides: dict) -> Path:
    """Workspace + CLI overrides: everything `start` does before the daemon (shared with the TUI)."""
    ws = make_workspace(request, paths, dest)
    State(ws / STATE_DIRNAME).write_text("overrides.json", json.dumps({k: v for k, v in overrides.items() if v is not None}))
    return ws


def _spawn_daemon(ws: Path, args: list[str]) -> int:
    state = State(ws / STATE_DIRNAME)
    log = open(state.dir / "daemon.log", "a")
    p = subprocess.Popen([sys.executable, "-m", "arx", "_daemon", "-w", str(ws), *args],
                         cwd=ws, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    for _ in range(40):  # wait for the lock so `watch` sees a live run
        if state.running_pid():
            break
        time.sleep(0.1)
    return p.pid


def _plain_log(ws: Path) -> None:
    """Foreground mode: stream events as plain log lines (CI / tmux logs)."""
    import threading
    state = State(ws / STATE_DIRNAME)
    _, pos = state.events()

    def loop(pos=pos):
        quiet = {"agent_action", "eval_progress"}
        while True:
            evs, pos = state.events(pos)
            for e in evs:
                if e["kind"] in quiet:
                    continue
                body = " ".join(f"{k}={v}" for k, v in e.items() if k not in ("t", "kind"))
                print(time.strftime("%H:%M:%S"), e["kind"], body[:300], flush=True)
            time.sleep(0.5)
    threading.Thread(target=loop, daemon=True).start()


def _check_claude(binary: str = "claude") -> None:
    if not shutil.which(binary):
        con.print(f"[red]✗ `{binary}` not found. Install Claude Code and log in first "
                  "(https://code.claude.com), then retry.")
        raise typer.Exit(1)


# ============================================================ first-run setup
def _parse_pick(ans: str, n: int) -> list[int]:
    ans = ans.strip().lower()
    if ans in ("", "none", "n"):
        return []
    if ans in ("all", "a", "*"):
        return list(range(n))
    out = []
    for part in re.split(r"[,\s]+", ans):
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a) - 1, int(b)))
        elif part.isdigit():
            out.append(int(part) - 1)
    return [i for i in out if 0 <= i < n]


@app.command()
def setup(
    mode: Optional[str] = typer.Option(None, "--mode", help="Autonomy: sandboxed (hands-off inside an OS sandbox), "
                                       "bypass (no limits; VM/container only) or standard (prompts denied)."),
    skills: Optional[str] = typer.Option(None, help="Skills to share: 'all', 'none' or names a,b"),
    plugins: Optional[str] = typer.Option(None, help="Plugins to share: 'all', 'none' or names a,b"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Non-interactive: accept defaults for unspecified options."),
    test: bool = typer.Option(True, "--test/--no-test", help="Verify agent auth with a tiny live call."),
):
    """First-run setup: permissions, which of your skills/plugins to share, lean agent profile."""
    from rich.prompt import Confirm, Prompt
    from . import profile as prof
    interactive = sys.stdin.isatty() and not yes
    cfg = prof.load()
    con.rule("[bold #c96442]◆ arx setup")
    for binary in ("claude", "git"):
        ok = shutil.which(binary)
        con.print(("[green]✓[/] " if ok else "[red]✗[/] ") + binary + ("" if ok else "  — not found on PATH"))
    if not shutil.which("claude"):
        con.print("Install Claude Code first: https://code.claude.com"); raise typer.Exit(1)

    # -- autonomy
    sb = prof.sandbox_available()
    if mode is None:
        if interactive:
            con.print("\n[bold]Autonomy[/] — how freely may agents act?\n"
                      f"  [bold]sandboxed[/]  hands-off; bash runs without prompts inside an OS sandbox (writes only in the "
                      f"workspace, network only to package registries){'' if sb else ' [yellow](needs bubblewrap + socat)[/]'}\n"
                      "  [bold]bypass[/]     hands-off, no limits at all — only on a VM, container or spare machine\n"
                      "  [bold]standard[/]   edits + allow-listed tools; anything else is denied")
            mode = Prompt.ask("mode", choices=list(prof.MODES), default="sandboxed" if sb else "standard")
        else:
            mode = cfg.get("mode") or ("sandboxed" if sb else "standard")
    try:
        mode = prof.resolve_mode(mode, say=con.print)
    except ValueError as e:
        con.print(f"[red]{e}"); raise typer.Exit(1)

    # -- library
    def pick(kind: str, found: list[dict], arg: Optional[str]) -> list[str]:
        if not found:
            return []
        if arg is not None:
            if arg == "all":
                return [f["path"] for f in found]
            names = {x.strip() for x in arg.split(",")}
            return [f["path"] for f in found if f["name"] in names]
        if not interactive:
            return []
        t = Table(box=box.SIMPLE_HEAD, title=f"your Claude Code {kind}", title_justify="left")
        t.add_column("#", style="dim"); t.add_column("name", style="bold"); t.add_column("description", style="dim")
        for i, f in enumerate(found, 1):
            t.add_row(str(i), f["name"], f["description"][:90])
        con.print(t)
        ans = Prompt.ask(f"Share which {kind} with the harness? [dim](e.g. 1,3-5 · all · Enter = none)[/]", default="")
        return [found[i]["path"] for i in _parse_pick(ans, len(found))]
    con.print("\n[bold]Bring your skills/plugins?[/] [dim]Shared items form a library; for each task the intake "
              "agent enables only the relevant ones, so agents' context stays lean.[/]")
    chosen_skills = pick("skills", prof.discover_skills(), skills)
    chosen_plugins = pick("plugins", prof.discover_plugins(), plugins)

    # -- auth for the isolated profile
    have_auth = prof.has_agent_auth()
    if not have_auth:
        con.print("\n[bold]Agent login.[/] Agents run in a clean Claude Code profile and need a token "
                  "(your login lives in the system keychain).")
        if interactive and Confirm.ask("Run `claude setup-token` now (opens a browser, ~1 min)?", default=True):
            subprocess.run(["claude", "setup-token"])
            tok = Prompt.ask("Paste the token", password=True)
            if tok.strip():
                prof.save_token(tok)
                have_auth = True
    prof.finish_setup(cfg, mode, chosen_skills, chosen_plugins, have_auth, test=test, say=con.print,
                      status=con.status)
    if interactive:
        _setup_services()
    con.print('\nnext: [bold]arx start "what you want" path/to/materials[/]')


def _setup_services() -> None:
    """Sign in to as many AI services as you like; each task then picks one."""
    from rich.prompt import Prompt
    from . import auth_cli, providers as provs
    con.print("\n[bold]AI services[/] [dim]Agents can run on your Claude login or on any API you have a key "
              "for. Add as many as you like; each task picks one. Change them later with `arx auth`.[/]")
    while True:
        auth_cli.show_table()
        keyed = [pid for pid, p in provs.services().items() if p.needs_key]
        ans = Prompt.ask("Add a key: " + " · ".join(keyed) + " · [bold]new[/] (another endpoint) · "
                         "[bold]done[/]", default="done").strip()
        if ans in ("", "done", "d", "q"):
            return
        if ans == "new":
            auth_cli.add_flow()
        elif ans in keyed:
            auth_cli.save_key(ans)
        else:
            con.print(f"[yellow]no service {ans!r}")


# ============================================================ operator commands
@app.command()
def start(
    request: str = typer.Argument(..., help="What you want, messy is fine. Use @file.md to read it from a file."),
    paths: List[Path] = typer.Argument(None, help="Materials: code, tests, evals, data, checkpoints (default: cwd)."),
    workspace: Optional[Path] = typer.Option(None, "--workspace", "-w", help="Where to build the workspace."),
    workers: Optional[int] = typer.Option(None, "--workers", "-j", help="Parallel agents per generation."),
    hours: Optional[float] = typer.Option(None, "--hours", help="Wall-clock limit for the loop."),
    budget: Optional[float] = typer.Option(None, "--budget", help="Spend limit in USD (API-key users)."),
    model: Optional[str] = typer.Option(None, "--model", help="One model for all agents (overrides the preset)."),
    profile_: Optional[str] = typer.Option(None, "--profile", "-p",
                                           help="Efficiency preset: frugal | balanced | thorough | max."),
    provider: Optional[str] = typer.Option(None, "--provider", "--service",
                                           help="AI service id, e.g. claude-account, anthropic-api, openai-api or one you added "
                                                "(default: the last one you picked; see `arx auth`)."),
    redteam: Optional[bool] = typer.Option(None, "--redteam/--no-redteam",
                                           help="Force red-team on or off (default: only if intake flags a gameable goal)."),
    intent: str = typer.Option("ask", "--intent", help="ask: the intent card waits up to 10 min for your ok, "
                               "then auto-accepts | auto: accept it at once (CI, benchmarks)."),
    foreground: bool = typer.Option(False, "--foreground", help="Run in this terminal with plain logs (CI)."),
    no_watch: bool = typer.Option(False, "--no-watch", help="Start in the background and return."),
):
    """Build a workspace from your materials, set everything up autonomously
    (research, evaluator, environment, red-team, calibration) and run the loop."""
    from . import profile as prof
    from . import providers as provs
    provider = provider or provs.last_used()
    if provider not in provs.services():
        con.print(f"[red]✗ unknown service {provider!r}; see `arx auth`.")
        raise typer.Exit(2)
    ready, why = provs.ready(provider)
    if not ready:
        con.print(f"[red]✗ {provs.get(provider).label}: {why}. Fix it with `arx auth set {provider}`.")
        raise typer.Exit(1)
    if provs.get(provider).kind == "claude":
        _check_claude()
    if not prof.CONFIG.exists():
        setup(mode=None, skills=None, plugins=None, yes=not sys.stdin.isatty(), test=sys.stdin.isatty())
    if request.startswith("@"):
        request = Path(request[1:]).read_text()
    ws = prepare_run(request, paths or [Path.cwd()], workspace,
                     {"workers": workers, "hours": hours, "budget": budget, "model": model,
                      "profile": profile_, "provider": provider, "intent": intent if intent == "auto" else None,
                      "redteam": None if redteam is None else ("on" if redteam else "off")})
    provs.remember(provider)
    args = ["--setup"]
    if foreground:
        _plain_log(ws)
        _daemon(workspace=ws, setup=True, generations=None)
        time.sleep(1.2)  # let the log thread flush the final events
        return
    _spawn_daemon(ws, args)
    con.print("[dim]running in the background — closing this terminal won't stop it.")
    if not no_watch:
        from .ui import watch as _watch
        _watch(ws / STATE_DIRNAME)
    con.print(f"reattach: [bold]arx watch -w {ws}[/]")


@app.command()
def resume(
    workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
    generations: Optional[int] = typer.Option(None, "--generations", "-g", help="Run N more generations."),
    foreground: bool = typer.Option(False, "--foreground"),
    no_watch: bool = typer.Option(False, "--no-watch"),
):
    """Continue a stopped or crashed run where it left off."""
    ws = locate(workspace)
    state = State(ws / STATE_DIRNAME)
    if state.running_pid():
        con.print("[yellow]Already running — attaching.")
    else:
        setup, args = resume_args(state, generations)
        if foreground:
            _plain_log(ws)
            _daemon(workspace=ws, setup=setup, generations=generations)
            return
        _spawn_daemon(ws, args)
    if not no_watch:
        from .ui import watch as _watch
        _watch(ws / STATE_DIRNAME)


def resume_args(state: State, generations: Optional[int] = None) -> tuple[bool, list[str]]:
    """(needs setup, daemon args) to continue a stopped or crashed run."""
    setup = state["phase"] in ("new", "intake", "redteam", "harden", "calibrate", "failed") or not state["champion"]
    return setup, (["--setup"] if setup else []) + (["-g", str(generations)] if generations else [])


@app.command("_daemon", hidden=True)
def _daemon(workspace: Path = typer.Option(..., "--workspace", "-w"),
            setup: bool = typer.Option(False, "--setup"),
            generations: Optional[int] = typer.Option(None, "--generations", "-g")):
    from . import agents
    from .orchestrator import Orchestrator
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
        ov = json.loads(state.read_text("overrides.json") or "{}")
        from .config import live_profile
        task = find_task(ws) if (ws / CONFIG_NAME).exists() else default_task(ws, live_profile(state.dir))
        _apply_overrides(task, ov)
        orch = Orchestrator(task, state)
        if setup:
            req = (ws / "REQUEST.md").read_text() if (ws / "REQUEST.md").exists() else state["request"] or ""
            if not orch.setup(req):
                return
            orch.task = find_task(ws)
            _apply_overrides(orch.task, ov)
        orch.run(generations)
    except Exception as e:
        import traceback
        traceback.print_exc()
        state.emit("warn", text=f"run crashed: {e} (see .arx/daemon.log; `arx resume`)")
        state["phase"] = "crashed"
    finally:
        state.release_lock()


def _apply_overrides(task: Task, ov: dict) -> None:
    if ov.get("workers"):
        task.cfg["loop"]["workers"] = int(ov["workers"])
        task.cfg["loop"]["workers_min"] = task.cfg["loop"]["workers_max"] = int(ov["workers"])
    if ov.get("redteam") in ("on", "off", "auto"):
        task.cfg["setup"]["redteam"] = ov["redteam"]
    if ov.get("auto_downshift") is not None:
        task.cfg["loop"]["auto_downshift"] = bool(ov["auto_downshift"])
    if ov.get("hours"):
        task.cfg["loop"]["max_hours"] = float(ov["hours"])
    if ov.get("budget"):
        task.cfg["loop"]["max_total_usd"] = float(ov["budget"])
    if ov.get("model"):
        for role, v in task.cfg["agents"].items():
            if isinstance(v, dict) and "max_turns" in v:
                v["model"] = ov["model"]


@app.command()
def watch(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Live dashboard (ctrl-c detaches; the run keeps going)."""
    from .ui import watch as _watch
    _watch(locate(workspace) / STATE_DIRNAME)


@app.command()
def status(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """One-shot summary: champion, lineage, recent gates."""
    from .ui import status as _status
    _status(locate(workspace) / STATE_DIRNAME)


@app.command()
def steer(message: str, workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Leave a note for the next generation's agents (they read STEER.md)."""
    State(locate(workspace) / STATE_DIRNAME).steer(message)
    con.print("[green]✓[/] noted — picked up at the next generation.")


@app.command()
def stop(now: bool = typer.Option(False, "--now", help="Kill immediately instead of after this generation."),
         workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Stop after the current generation (or --now)."""
    con.print(stop_run(State(locate(workspace) / STATE_DIRNAME), now))


def stop_run(state: State, now: bool = False) -> str:
    """Ask the run to stop after this generation (or kill it now). Returns a status line."""
    (state.dir / "STOP").write_text("stop")
    pid = state.running_pid()
    if now and pid:
        os.kill(pid, signal.SIGTERM)
        return "[red]■[/] killed."
    return "[yellow]■[/] will stop after the current generation." if pid else "not running."


@app.command()
def export(dest: Path = typer.Argument(Path("arx-result")),
           workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Write the champion solution (full tree) to DEST."""
    try:
        con.print(export_champion(locate(workspace), dest))
    except ValueError as e:
        con.print(f"[red]{e}"); raise typer.Exit(1)


def export_champion(ws: Path, dest: Path) -> str:
    """Write the champion tree to DEST; returns a status line, raises ValueError if impossible."""
    st = State(ws / STATE_DIRNAME)
    if not st["champion"]:
        raise ValueError("No champion yet.")
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f"{dest} is not empty.")
    gitops.export_commit(ws, st["champion"], dest)
    return (f"[green]✓[/] champion {st['champion'][:7]} ({st['champion_title']}) → {dest}\n"
            f"[dim]diff vs baseline: git -C {ws} diff {str(st['base_commit'])[:7]} arx/champion")


@app.command()
def doctor(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
           quick: bool = typer.Option(False, "--quick")):
    """Validate the task: evaluator contract, seeds, determinism, editable paths."""
    from .doctor import doctor as _doctor
    try:
        task = find_task(workspace or Path.cwd())
    except (FileNotFoundError, ValueError) as e:
        con.print(f"[red]✗ {e}"); raise typer.Exit(1)
    checks = _doctor(task, quick=quick)
    t = Table(box=box.SIMPLE, show_header=False)
    for c in checks:
        icon = {"ok": "[green]✓", "warn": "[yellow]![/]", "fail": "[red]✗"}[c.status]
        t.add_row(icon, c.name, c.detail)
    con.print(t)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)



@app.command("log")
def log_cmd(agent: str = typer.Argument(None, help="agent id, e.g. g3-w2 (default: list agents)"),
            full: bool = typer.Option(False, "--full", help="show full tool results"),
            workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Replay an agent's transcript (tool calls, messages, results)."""
    d = locate(workspace) / STATE_DIRNAME / "agents"
    if not agent:
        for f in sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)[-40:]:
            con.print(f"  {f.stem:<16} [dim]{time.strftime('%m-%d %H:%M', time.localtime(f.stat().st_mtime))}  "
                      f"{f.stat().st_size // 1024} KB")
        return
    f = d / f"{agent}.jsonl"
    if not f.exists():
        con.print(f"[red]no transcript for {agent}"); raise typer.Exit(1)
    from .ui import transcript
    for item in transcript(f, full):
        con.print(item)


@app.command()
def version():
    """Print version."""
    con.print(f"arx {__version__}")


# ============================================================ agent tools
def _local_root() -> Path:
    for d in [Path.cwd(), *Path.cwd().parents]:
        if (d / CONFIG_NAME).exists():
            return d
    con.print(f"[red]not inside a task ({CONFIG_NAME} not found)"); raise typer.Exit(1)


def _save_run(task: Task, kind: str, payload: dict) -> str:
    rid = time.strftime("%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    d = task.state_dir / "runs"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{rid}.json").write_text(json.dumps({"id": rid, "kind": kind, "cwd": str(Path.cwd()), **payload},
                                              default=str))
    return rid


@app.command("eval")
def eval_cmd(n: Optional[int] = typer.Option(None, "--n"), profile: Optional[str] = typer.Option(None, "--profile"),
             seed: Optional[int] = typer.Option(None, "--seed")):
    """(agent tool) Score the working tree (metric) or get a rubric critique (judge)."""
    from .evaluator import fresh_seed, materialize, run_eval
    task, local = find_task(), _local_root()
    if task.judged:
        from .judge import critique
        with con.status("critic reading your work against the rubric…"):
            c = critique(task, State(task.state_dir), local)
        rid = _save_run(task, "critique", {"critique": c})
        t = Table(box=box.SIMPLE_HEAD, title=f"critique {rid}", title_justify="left")
        t.add_column("criterion"); t.add_column("score", justify="right"); t.add_column("evidence", style="dim")
        for cr in c.get("criteria", []):
            t.add_row(str(cr.get("name")), str(cr.get("score")), str(cr.get("evidence", ""))[:160])
        con.print(t)
        for f in c.get("hard_requirement_failures", []):
            con.print(f"[red]✗ hard requirement:[/] {f}")
        for i, imp in enumerate(c.get("top_improvements", []), 1):
            con.print(f"[bold]{i}.[/] {imp}")
        if c.get("error"):
            con.print(f"[red]{c['error']}")
        return
    n = n or int(task.cfg["eval"]["dev_n"])
    profs = [profile] if profile else list(task.profiles)
    code = materialize(task, local)
    results = {}
    try:
        for p in profs:
            results[p] = run_eval(task, code, p, seed or fresh_seed(), n).to_dict()
    finally:
        shutil.rmtree(code, ignore_errors=True)
    rid = _save_run(task, "eval", {"results": results})
    t = Table(box=box.SIMPLE_HEAD, title=f"eval {rid}", title_justify="left")
    for c in ("profile", "score", "n", "time"):
        t.add_column(c)
    for p, r in results.items():
        t.add_row(p, f"{r['score']:.6g}" if r["ok"] else f"[red]✗ {r['error']}", str(len(r["cases"]) or r["n"]),
                  f"{r['seconds']:.1f}s")
    con.print(t)
    for p, r in results.items():
        if not r["ok"]:
            con.print(f"[red]--- {p} stderr ---[/]\n{r['stderr_tail']}\n[red]--- stdout ---[/]\n{r['stdout_tail']}")
    con.print(f"[dim]direction: {task.cfg['task']['direction']} · details: arx inspect {rid}")


@app.command()
def compare(n: Optional[int] = typer.Option(None, "--n"),
            against: Optional[str] = typer.Option(None, "--against", help="commit/branch (default: your parent)"),
            repeats: int = typer.Option(1, "--repeats"),
            expect: Optional[str] = typer.Option(None, "--expect", help="your predicted delta, e.g. +2% (logged)"),
            p_win: Optional[float] = typer.Option(None, "--p-win", help="your probability that it wins (logged)")):
    """(agent tool) Paired comparison vs your parent: same fresh cases (metric) or blind judges (judge)."""
    from .evaluator import fmt_delta, fresh_seeds, paired, run_matrix
    task, local = find_task(), _local_root()
    st = State(task.state_dir)
    ref = against or os.environ.get("ARX_PARENT_COMMIT") or st["champion"] or "HEAD"
    ref = gitops.resolve(task.root, ref)
    if task.judged:
        from .judge import judge_pair, panels, stats
        # --n means cases, never judges: a dev compare never gets more judges than its panel
        # (krillion: `arx compare --n 20` launched 20 Opus judges, half the run's usage).
        panel = panels(task, st)[2]
        with con.status(f"{panel} blind judge(s) comparing your work with {ref[:7]}…"):
            samples, verdicts = judge_pair(task, st, ref, local, panel, f"dev-{uuid.uuid4().hex[:4]}",
                                           role="devjudge")
        s = stats(task, samples)
        rid = _save_run(task, "judge", {"ref": ref, "stats": s, "verdicts": verdicts})
        for v in verdicts:
            cand = v.get("_cand_is")
            for cr in v.get("criteria", []):
                w = str(cr.get("winner", "tie")).upper()[:1]
                mark = "[green]yours[/]" if w == cand else "[red]parent[/]" if w in "AB" and w else "tie"
                con.print(f"  {cr.get('name')}: {mark} — [dim]{str(cr.get('reason', ''))[:150]}")
            con.print(f"  [italic]{v.get('summary', '')}[/]\n")
        color = {"win": "green", "near_miss": "yellow"}.get(s["verdict"], "red")
        con.print(f"[bold {color}]{s['verdict']}[/]  preference {fmt_delta(s['mean'], s['se'])}  "
                  f"[dim](+100% = every judge prefers yours on every criterion; the gate uses a bigger panel)")
        return
    n = n or int(task.cfg["eval"]["dev_n"])
    mat = run_matrix(task, {"ref": ref, "new": local}, fresh_seeds(task, repeats), n)
    s = paired(task, mat["ref"], mat["new"])
    rid = _save_run(task, "compare", {"ref": ref, "stats": s, "expect": expect, "p_win": p_win,
                                       "results": {k: {p: [r.to_dict() for r in rs] for p, rs in v.items()}
                                                   for k, v in mat.items()}})
    t = Table(box=box.SIMPLE_HEAD, title=f"compare {rid}: working tree vs {ref[:7]}", title_justify="left")
    for c in ("profile", "parent", "yours", "Δ (rel, + = better)", "n"):
        t.add_column(c)
    for p, ps in s["profiles"].items():
        t.add_row(p, f"{ps.get('champion', float('nan')):.6g}", f"{ps.get('candidate', float('nan')):.6g}",
                  fmt_delta(ps["mean"], ps["se"]), str(ps["n"]))
    con.print(t)
    color = {"win": "green", "near_miss": "yellow"}.get(s["verdict"].split(":")[0], "red")
    con.print(f"[bold {color}]{s['verdict']}[/]  overall {fmt_delta(s['mean'], s['se'])}  "
              f"[dim](win = significant at z={task.cfg['eval']['z']}; the real gate uses more unseen cases)")
    if s["error"]:
        con.print(f"[red]candidate failed:[/]\n{s['error']}")
    con.print(f"[dim]details: arx inspect {rid}")


@app.command()
def inspect(run_id: str, worst: int = typer.Option(8, "--worst")):
    """(agent tool) Per-case details, worst cases and stderr of an eval/compare run."""
    task = find_task()
    f = task.state_dir / "runs" / f"{run_id}.json"
    if not f.exists():
        con.print(f"[red]no run {run_id}"); raise typer.Exit(1)
    d = json.loads(f.read_text())
    sign = task.sign
    if d["kind"] == "eval":
        for p, r in d["results"].items():
            con.print(f"[bold]{p}[/] seed={r['seed']} n={r['n']} score={r['score']} ok={r['ok']} {r['error']}")
            if r["cases"]:
                idx = sorted(range(len(r["cases"])), key=lambda i: sign * r["cases"][i])[:worst]
                con.print("  worst cases (index: score): " + ", ".join(f"{i}: {r['cases'][i]:.6g}" for i in idx))
            if r["info"]:
                con.print("  info: " + json.dumps(r["info"])[:1500])
            if r["stderr_tail"]:
                con.print(f"  [dim]stderr:[/]\n{r['stderr_tail']}")
    else:
        for p in d["results"]["new"]:
            for a, b in zip(d["results"]["ref"][p], d["results"]["new"][p]):
                con.print(f"[bold]{p}[/] seed={b['seed']} parent={a['score']} yours={b['score']} {b['error']}")
                if a["cases"] and b["cases"] and len(a["cases"]) == len(b["cases"]):
                    diffs = [(sign * (y - x), i) for i, (x, y) in enumerate(zip(a["cases"], b["cases"]))]
                    diffs.sort()
                    con.print("  biggest regressions (index: parent→yours): " + ", ".join(
                        f"{i}: {a['cases'][i]:.5g}→{b['cases'][i]:.5g}" for dlt, i in diffs[:worst] if dlt < 0) or "  none")
                    con.print("  biggest gains: " + ", ".join(
                        f"{i}: {a['cases'][i]:.5g}→{b['cases'][i]:.5g}" for dlt, i in reversed(diffs[-worst:]) if dlt > 0))
                if b["stderr_tail"] and not b["ok"]:
                    con.print(f"  [dim]stderr:[/]\n{b['stderr_tail']}")
        con.print("[dim]reproduce a case set: arx eval --profile P --seed S --n N")


@app.command()
def note(kind: str = typer.Argument(..., help="checkpoint | defect | belief | hypothesis"),
         text: List[str] = typer.Argument(None, help="defect: <path> \"why\"; belief: the claim"),
         expect: str = typer.Option("", "--expect", help="checkpoint: what you expect the next step to show"),
         next_: str = typer.Option("", "--next", help="checkpoint: your next step")):
    """(agent tool) Record a checkpoint, a defect in a protected file, or a belief."""
    from .metacog.report import note as _note
    sd = Path(os.environ.get("ARX_STATE_DIR") or locate(None) / STATE_DIRNAME)
    con.print(_note(sd, os.environ.get("ARX_AGENT_ID", "user"), kind, " ".join(text or []), expect, next_))


def _mc_dir(workspace: Optional[Path]) -> Path:
    return locate(workspace) / STATE_DIRNAME


@metacog_app.command("report")
def metacog_report(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
                   calibration: bool = typer.Option(False, "--calibration", help="Across all runs: Brier, reliability, shrinkage."),
                   as_json: bool = typer.Option(False, "--json")):
    """What metacognition did in a run and what it cost (zero-token telemetry)."""
    from .metacog import report as R
    d = R.calibration() if calibration else R.report(_mc_dir(workspace))
    if as_json:
        print(json.dumps(d, indent=1, default=str))
        return
    t = Table(box=box.SIMPLE_HEAD, show_header=False)
    t.add_column(style="bold")
    t.add_column()
    for k, v in d.items():
        if isinstance(v, float):
            v = f"{v:.3f}"
        elif isinstance(v, dict):
            v = ", ".join(f"{a}: {b:.3f}" if isinstance(b, float) else f"{a}: {b}" for a, b in v.items()) or "—"
        t.add_row(k.replace("_", " "), str(v if v is not None else "—"))
    con.print(t)


@metacog_app.command("replay")
def metacog_replay(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w"),
                   max_turns: int = typer.Option(150, "--max-turns")):
    """Run today's detectors over a run's stored transcripts: what would have fired, and where."""
    from .metacog.report import replay
    rows = replay(_mc_dir(workspace), max_turns)
    for r in rows:
        con.print(f"[bold]{r['agent']}[/] step {r['step']} [yellow]{r['trigger']}[/]: {r['detail']}")
    con.print(f"[dim]{len(rows)} firing(s). Label them with `arx metacog label`.")


@metacog_app.command("label")
def metacog_label(workspace: Optional[Path] = typer.Option(None, "--workspace", "-w")):
    """Mark each detector firing (live shadow events and replay) as right or wrong; feeds precision."""
    from .metacog import append, mdir, read
    from .metacog.report import replay
    sd = _mc_dir(workspace)
    done = {(x["agent"], x["trigger"], x["step"]) for x in read(mdir(sd) / "labels.jsonl")}
    rows = [{"agent": e.get("agent"), "trigger": e.get("trigger"), "step": e.get("step"), "detail": e.get("detail")}
            for e in read(sd / "events.jsonl") if e.get("kind") == "mc_trigger" and e.get("trigger") != "stakes"]
    rows += replay(sd)
    for r in rows:
        k = (r["agent"], r["trigger"], r["step"])
        if k in done:
            continue
        done.add(k)
        con.print(f"[bold]{r['agent']}[/] step {r['step']} [yellow]{r['trigger']}[/]: {r['detail']}  "
                  f"[dim](transcript: {sd / 'agents' / (str(r['agent']) + '.jsonl')})")
        a = typer.prompt("real problem? [y/n/s=skip/q=quit]", default="s").strip().lower()
        if a.startswith("q"):
            break
        if a[:1] in ("y", "n"):
            append(mdir(sd) / "labels.jsonl", {"agent": r["agent"], "trigger": r["trigger"], "step": r["step"],
                                               "true": a.startswith("y"), "t": time.time()})


def _interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CI")


def main():
    if len(sys.argv) == 1 and _interactive_terminal():   # bare `arx` in a terminal: the full-screen app
        from .tui import run
        run()
        return
    app()   # no TTY / CI: no_args_is_help prints the help, exactly as before
