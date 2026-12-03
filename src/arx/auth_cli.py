"""`arx auth`: see, add, set, test and remove the AI services arx can run on."""
from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import providers

auth_app = typer.Typer(help="Sign in to AI services: your Claude login, API keys, or any "
                            "Anthropic- or OpenAI-compatible endpoint you add.",
                       invoke_without_command=True, no_args_is_help=False)
con = Console()


def _pid(name: str, slots: bool = False) -> str:
    known = list(providers.services()) + (providers.key_slots() if slots else [])
    if name not in known:
        con.print(f"[red]unknown service {name!r}; pick one of: "
                  f"{', '.join(providers.key_slots() if slots else providers.order())}  "
                  "[dim](add a new one with `arx auth add`)")
        raise typer.Exit(2)
    return name


def show_table() -> None:
    t = Table(box=None, pad_edge=False)
    for c in ("", "service", "id", "status", "what it is"):
        t.add_column(c)
    last = providers.last_used()
    for pid, p in providers.services().items():
        ok, why = providers.ready(pid)
        t.add_row("●" if pid == last else " ", p.label, pid,
                  "[green]ready" if ok else f"[yellow]{why}", f"[dim]{p.note}")
        for slot, _, what in p.extra_keys:
            t.add_row(" ", "  + extra key", slot, "[green]saved" if providers.has_key(slot)
                      else "[dim]not set (uses the main key)", f"[dim]{what}")
    con.print(t)


@auth_app.callback()
def status(ctx: typer.Context) -> None:
    """List the services and whether each is ready."""
    if ctx.invoked_subcommand:
        return
    show_table()
    con.print("[dim]set a key: arx auth set anthropic-api · add another service: arx auth add · "
              "check one: arx auth test <id>")


def save_key(pid: str) -> bool:
    label = providers.get(pid).label if pid in providers.services() else pid
    key = typer.prompt(f"API key for {label}", hide_input=True, default="", show_default=False)
    if not key.strip():
        con.print("[dim]skipped")
        return False
    try:
        providers.set_key(pid, key)
    except (ValueError, RuntimeError) as e:
        con.print(f"[red]✗ {e}")
        return False
    con.print(f"[green]✓[/] saved to the Keychain as arx-{pid}")
    return True


@auth_app.command("set")
def set_key(service: str = typer.Argument(..., help="A service id from `arx auth`, or one of its extra-key slots.")) -> None:
    """Save an API key to the macOS Keychain (typed hidden; never stored in a file)."""
    pid = _pid(service, slots=True)
    if pid in providers.services() and not providers.get(pid).needs_key:
        con.print("This service uses your Claude Code login; there's no key to set.")
        raise typer.Exit(0)
    raise typer.Exit(0 if save_key(pid) else 1)


def add_flow(sid: Optional[str] = None, kind: Optional[str] = None, base_url: Optional[str] = None,
             label: Optional[str] = None, auth: Optional[str] = None, key: bool = True) -> Optional[str]:
    """Ask for (whatever wasn't given of) a new service, save it, then its key. Returns its id."""
    if not kind:
        con.print("  [bold]claude[/]  an Anthropic-compatible API (runs through Claude Code)\n"
                  "  [bold]codex[/]   an OpenAI-compatible API (runs through the Codex CLI)")
        kind = typer.prompt("Kind", default="claude")
    if kind not in providers.KINDS:
        con.print(f"[red]kind must be one of {', '.join(providers.KINDS)}")
        return None
    base_url = base_url if base_url is not None else typer.prompt(
        "Base URL" + (" (e.g. https://relay.example.com)" if kind == "claude" else " (e.g. https://relay.example.com/v1)"))
    sid = sid or typer.prompt("Short id for it (lowercase, e.g. my-relay)")
    label = label or typer.prompt("Display name", default=sid)
    if kind == "claude" and not auth:
        auth = typer.prompt("How does it take the key? bearer (Authorization header, most relays) or "
                            "api-key (x-api-key header, like Anthropic)", default="bearer")
    try:
        p = providers.add_service(sid, label, kind, base_url.strip(), auth or "bearer")
    except ValueError as e:
        con.print(f"[red]✗ {e}")
        return None
    con.print(f"[green]✓[/] added {p.label} ({p.id}); edit its model suite in ~/.arx/config.toml "
              "or per task in the app")
    if key:
        save_key(p.id)
    return p.id


@auth_app.command("add")
def add(
    service: Optional[str] = typer.Argument(None, help="Short id for the new service, e.g. my-relay."),
    kind: Optional[str] = typer.Option(None, help="claude (Anthropic-compatible) or codex (OpenAI-compatible)."),
    base_url: Optional[str] = typer.Option(None, "--base-url", help="The endpoint's base URL."),
    label: Optional[str] = typer.Option(None, help="Display name."),
    auth: Optional[str] = typer.Option(None, help="claude kind: bearer (default) or api-key."),
    key: bool = typer.Option(True, "--key/--no-key", help="Ask for the API key right away."),
) -> None:
    """Add another AI service: any Anthropic- or OpenAI-compatible endpoint, with its own key."""
    raise typer.Exit(0 if add_flow(service, kind, base_url, label, auth, key) else 1)


@auth_app.command("forget")
def forget(service: str) -> None:
    """Remove a service you added, with its saved keys."""
    if service in providers.BUILTIN:
        con.print("That's built in; use `arx auth remove` to delete its key.")
        raise typer.Exit(2)
    if not providers.forget_service(service):
        con.print(f"[red]no added service called {service!r}")
        raise typer.Exit(2)
    con.print(f"forgot {service} and its keys")


@auth_app.command("test")
def test(service: Optional[str] = typer.Argument(None, help="Default: every ready service.")) -> None:
    """Send one tiny request through a service and report whether it answered."""
    ids = [_pid(service)] if service else [pid for pid in providers.order() if providers.ready(pid)[0]]
    bad = 0
    for pid in ids:
        # one request per key the service uses: the main key (opus tier) and each extra key (haiku)
        tiers = ["opus", "haiku"] if any(providers.has_key(s) for s, _, _ in providers.extra_keys(pid)) \
            else ["haiku"]
        for tier in tiers:
            with con.status(f"testing {pid} ({tier})…"):
                ok, msg = providers.test(pid, tier=tier)
            bad += not ok
            con.print(f"{'[green]✓' if ok else '[red]✗'}[/] {pid} ({tier}): {msg}")
    raise typer.Exit(1 if bad else 0)


@auth_app.command("remove")
def remove(service: str) -> None:
    """Delete a saved key from the Keychain."""
    pid = _pid(service, slots=True)
    providers.delete_key(pid)
    con.print(f"removed the key for {pid}")
