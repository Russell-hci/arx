"""Global harness settings + an isolated, lean Claude Code profile for agents.

~/.arx/config.toml   user choices (permission mode, skill/plugin library)
~/.arx/claude/       CLAUDE_CONFIG_DIR for every agent: minimal settings,
                              no user CLAUDE.md / hooks / MCP servers / skills.
                              Auth = linked credentials file, or a setup-token, or API key.
Per task, the intake agent picks only the relevant library skills/plugins; skills are
copied into the workspace's .claude/skills, plugins are passed with --plugin-dir.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

HOME = Path(os.environ.get("ARX_HOME") or Path.home() / ".arx")
CONFIG = HOME / "config.toml"
LEARNED = HOME / "library" / "skills"   # skills arx writes itself after each run (cross-run learning)
MODES = ("sandboxed", "bypass", "standard")
DEFAULT_DOMAINS = ["pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "github.com",
                   "*.githubusercontent.com", "crates.io", "static.crates.io", "astral.sh",
                   "huggingface.co", "*.hf.co", "conda.anaconda.org", "repo.anaconda.com"]
PROFILE = HOME / "claude"
SECRETS = HOME / "secrets.env"
USER_CLAUDE = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def load() -> dict:
    if CONFIG.exists():
        with open(CONFIG, "rb") as f:
            return tomllib.load(f)
    return {}


def save(cfg: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    lines = [f'mode = "{cfg.get("mode", "standard")}"           # sandboxed | bypass | standard',
             f'isolate = {str(cfg.get("isolate", True)).lower()}',
             f'model = "{cfg.get("model", "")}"',
             f'fallback_model = "{cfg.get("fallback_model", "")}"   # e.g. "opus,sonnet" (tried in order)',
             f'profile = "{cfg.get("profile", "")}"           # default efficiency preset: frugal | balanced | thorough | max',
             "allowed_domains = " + json.dumps(cfg.get("allowed_domains", DEFAULT_DOMAINS)), "", "[library]",
             "skills = " + json.dumps(cfg.get("library", {}).get("skills", [])),
             "plugins = " + json.dumps(cfg.get("library", {}).get("plugins", []))]
    lines.insert(4, f'provider = "{cfg.get("provider", "")}"          # last AI service picked: '
                    'see `arx auth`')
    for pid, o in (cfg.get("providers") or {}).items():   # per-service overrides (base_url, models)
        lines += ["", f"[providers.{pid}]"]
        if o.get("base_url"):
            lines.append(f"base_url = {json.dumps(o['base_url'])}")
        for key in ("models", "efforts"):
            if o.get(key):
                lines.append(f"{key} = {{ " + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}"
                                                         for k, v in o[key].items()) + " }")
    for sid, o in (cfg.get("services") or {}).items():   # services you added (`arx auth add`)
        lines += ["", f"[services.{sid}]"]
        for key in ("label", "kind", "base_url", "auth", "note", "needs_key"):
            if key in o and o[key] not in (None, ""):
                lines.append(f"{key} = {json.dumps(o[key])}")
        if o.get("models"):
            lines.append("models = { " + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}"
                                                   for k, v in o["models"].items()) + " }")
        if o.get("extra_keys"):
            lines.append("extra_keys = [" + ", ".join(
                "{ " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in x.items()) + " }"
                for x in o["extra_keys"]) + "]")
    n = cfg.get("notify") or {}
    if any(n.get(k) for k in ("topic", "server", "serve_url")):   # phone pushes (notify.py)
        lines += ["", "[notify]"] + [f"{k} = {json.dumps(n[k])}" for k in ("topic", "server", "serve_url") if n.get(k)]
    CONFIG.write_text("\n".join(lines) + "\n")


# ------------------------------------------------------------------ discovery
def _frontmatter(md: Path) -> dict:
    out = {}
    try:
        text = md.read_text()
    except OSError:
        return out
    if text.startswith("---"):
        for line in text.split("---", 2)[1].splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                out[k.strip()] = v.strip().strip('"')
    return out


def discover_skills() -> list[dict]:
    found = []
    for d in sorted((USER_CLAUDE / "skills").glob("*")):
        md = d / "SKILL.md"
        if md.exists():
            fm = _frontmatter(md)
            found.append({"name": fm.get("name", d.name), "path": str(d.resolve()),
                          "description": fm.get("description", "")[:200]})
    return found


def discover_plugins() -> list[dict]:
    found, seen = [], set()
    for pj in sorted((USER_CLAUDE / "plugins").glob("**/.claude-plugin/plugin.json")):
        root = pj.parent.parent
        try:
            meta = json.loads(pj.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        name = meta.get("name", root.name)
        if name in seen or "marketplaces" in root.parts and (root / ".claude-plugin" / "marketplace.json").exists():
            continue
        seen.add(name)
        found.append({"name": name, "path": str(root.resolve()),
                      "description": str(meta.get("description", ""))[:200]})
    return found


def library() -> dict:
    lib = load().get("library", {})
    learned = [str(d) for d in sorted(LEARNED.glob("*")) if (d / "SKILL.md").exists()]
    skills = [s for s in (_entry(p) for p in list(lib.get("skills", [])) + learned) if s]
    plugins = [p for p in (_entry(p, plugin=True) for p in lib.get("plugins", [])) if p]
    return {"skills": skills, "plugins": plugins}


def _entry(path: str, plugin: bool = False) -> dict | None:
    p = Path(path)
    if plugin:
        pj = p / ".claude-plugin" / "plugin.json"
        if not pj.exists():
            return None
        meta = json.loads(pj.read_text())
        return {"name": meta.get("name", p.name), "path": str(p), "description": str(meta.get("description", ""))[:200]}
    md = p / "SKILL.md"
    if not md.exists():
        return None
    fm = _frontmatter(md)
    return {"name": fm.get("name", p.name), "path": str(p), "description": fm.get("description", "")[:200]}


def catalog_text() -> str:
    lib = library()
    if not lib["skills"] and not lib["plugins"]:
        return "(the user has not shared any skills or plugins)"
    rows = [f"- skill `{s['name']}`: {s['description']}" for s in lib["skills"]]
    rows += [f"- plugin `{p['name']}`: {p['description']}" for p in lib["plugins"]]
    return "\n".join(rows)


# ------------------------------------------------------------------ profile
def secrets() -> dict:
    out = {}
    if SECRETS.exists():
        for line in SECRETS.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def save_token(token: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    SECRETS.write_text(f"CLAUDE_CODE_OAUTH_TOKEN={token.strip()}\n")
    os.chmod(SECRETS, 0o600)


def build_profile(cfg: dict | None = None) -> Path:
    """(Re)create the lean agent profile. Idempotent."""
    cfg = cfg or load()
    PROFILE.mkdir(parents=True, exist_ok=True)
    mode = "bypassPermissions" if cfg.get("mode") == "bypass" else "acceptEdits"
    (PROFILE / "settings.json").write_text(json.dumps({
        "permissions": {"defaultMode": mode},
        "includeCoAuthoredBy": False,
        "cleanupPeriodDays": 30,
    }, indent=2))
    cj = PROFILE / ".claude.json"
    if not cj.exists():
        cj.write_text(json.dumps({"hasCompletedOnboarding": True, "bypassPermissionsModeAccepted": True}))
    cred = USER_CLAUDE / ".credentials.json"
    link = PROFILE / ".credentials.json"
    if cred.exists() and not link.exists():
        link.symlink_to(cred)
    return PROFILE


def build_api_profile(path: Path) -> Path:
    """A lean Claude Code profile with no subscription login, for agents that authenticate with
    an API key against another endpoint (ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN). Idempotent."""
    cfg = load()
    path.mkdir(parents=True, exist_ok=True)
    mode = "bypassPermissions" if cfg.get("mode") == "bypass" else "acceptEdits"
    (path / "settings.json").write_text(json.dumps({
        "permissions": {"defaultMode": mode}, "includeCoAuthoredBy": False, "cleanupPeriodDays": 30,
    }, indent=2))
    cj = path / ".claude.json"
    if not cj.exists():
        cj.write_text(json.dumps({"hasCompletedOnboarding": True, "bypassPermissionsModeAccepted": True}))
    return path


# Switches that keep an agent's fixed prompt prefix small. Unknown variables are ignored by
# older Claude Code versions, so these are safe to always set.
LEAN_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_EXPLORE_PLAN_AGENTS": "1"}


def isolated() -> bool:
    cfg = load()
    return bool(cfg.get("isolate", True)) and CONFIG.exists()


def agent_env() -> dict:
    """Environment for agent processes: isolated profile + auth, plus the lean switches.
    When the isolated profile can't be used (macOS keeps the login in the Keychain), agents run
    on your own config but still skip auto memory, bundled skills, and the built-in subagents."""
    cfg = load()
    env = {**LEAN_ENV, **secrets()}
    if isolated():
        build_profile(cfg)
        env["CLAUDE_CONFIG_DIR"] = str(PROFILE)
    else:
        env["CLAUDE_CODE_DISABLE_BUNDLED_SKILLS"] = "1"
    return env


_HELP: dict[str, str] = {}


def cli_supports(flag: str, binary: str = "claude") -> bool:
    """Whether this Claude Code accepts `flag` (checked once via --help, so an older CLI never
    gets a flag it would reject)."""
    if binary not in _HELP:
        try:
            r = subprocess.run([binary, "--help"], capture_output=True, text=True, timeout=30)
            _HELP[binary] = (r.stdout or "") + (r.stderr or "")
        except Exception:
            _HELP[binary] = ""
    return flag in _HELP[binary]


def sandbox_available() -> bool:
    if platform.system() == "Darwin":
        return True
    return platform.system() == "Linux" and bool(shutil.which("bwrap")) and bool(shutil.which("socat"))


def hooks(task_cfg: dict) -> dict:
    """arx's metacognition hooks (metacog/hook.py, stdlib only, started with -S for speed). Passed with
    --settings, which loads in the isolated profile and on your own config alike; a service that
    ignores them (Codex) falls back to interrupt + resume."""
    m = task_cfg.get("metacog") or {}
    if not m.get("enabled", True) or m.get("hooks", "auto") == "off":
        return {}
    hook = Path(__file__).parent / "metacog" / "hook.py"
    cmd = lambda ev: {"type": "command", "command": f'"{sys.executable}" -S "{hook}" {ev}', "timeout": 10}
    return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [cmd("PreToolUse")]}],
                      "PostToolUse": [{"matcher": "*", "hooks": [cmd("PostToolUse")]}],
                      "Stop": [{"hooks": [cmd("Stop")]}],
                      "PreCompact": [{"hooks": [cmd("PreCompact")]}],
                      "SessionStart": [{"matcher": "compact", "hooks": [cmd("SessionStart")]}]}}


def agent_flags(task_cfg: dict, role_cfg: dict, workspace: Path) -> list[str]:
    """Autonomy, leanness, caching and routing flags for one agent process."""
    cfg = load()
    settings = hooks(task_cfg)
    mode = cfg.get("mode", "standard")
    # Same task-level prompt prefix across parallel agents -> prompt-cache hits.
    flags = ["--strict-mcp-config", "--exclude-dynamic-system-prompt-sections"]
    if mode == "bypass":
        flags += ["--permission-mode", "bypassPermissions"]
    else:
        flags += ["--permission-mode", "acceptEdits",
                  "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep,WebSearch,WebFetch"]
    if mode == "sandboxed":
        # OS-level sandbox (Seatbelt / bubblewrap): bash runs without prompts but can only
        # write inside the workspace + caches, and reach package registries.
        settings["sandbox"] = {
            "enabled": True, "autoAllowBashIfSandboxed": True, "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": [str(workspace), "~/.cache", "~/.local/share/uv", "/tmp", str(LEARNED)]},
            "network": {"allowedDomains": cfg.get("allowed_domains", DEFAULT_DOMAINS)}}
    if settings:
        flags += ["--settings", json.dumps(settings)]
    if role_cfg.get("effort"):
        flags += ["--effort", role_cfg["effort"]]
    if not isolated():
        # Your own config: drop user-level settings (plugins, hooks) and, when the task chose no
        # skills, every skill and slash command (krillion: 45 skills, 81 commands, 5 plugins).
        binary = task_cfg["agents"].get("binary", "claude")
        if cli_supports("--setting-sources", binary):
            flags += ["--setting-sources", "project,local"]
        if not task_cfg["agents"].get("skills") and cli_supports("--disable-slash-commands", binary):
            flags += ["--disable-slash-commands"]
    if cfg.get("fallback_model"):
        flags += ["--fallback-model", cfg["fallback_model"]]
    if cfg.get("model") and not role_cfg.get("model"):
        flags += ["--model", cfg["model"]]
    lib = {p["name"]: p["path"] for p in library()["plugins"]}
    for name in task_cfg["agents"].get("plugins", []):
        if name in lib:
            flags += ["--plugin-dir", lib[name]]
    return flags


def install_task_skills(task_cfg: dict, workspace: Path) -> list[str]:
    """Copy the task-selected library skills into the workspace (project scope)."""
    lib = {s["name"]: s["path"] for s in library()["skills"]}
    done = []
    for name in task_cfg["agents"].get("skills", []):
        if name in lib:
            dst = workspace / ".claude" / "skills" / name
            if not dst.exists():
                shutil.copytree(lib[name], dst, symlinks=False, ignore=shutil.ignore_patterns(".git"))
            done.append(name)
    return done


def test_auth(binary: str = "claude") -> tuple[bool, str]:
    env = {**os.environ, **agent_env()}
    try:
        r = subprocess.run([binary, "-p", "Reply with exactly: OK", "--max-turns", "1", "--output-format", "json",
                            "--strict-mcp-config"], capture_output=True, text=True, env=env, timeout=120)
        data = json.loads(r.stdout or "{}")
        ok = not data.get("is_error") and "OK" in str(data.get("result", ""))
        return ok, str(data.get("result", r.stderr))[:300]
    except Exception as e:
        return False, str(e)


def is_macos() -> bool:
    return platform.system() == "Darwin"


# ------------------------------------------------------------------ setup (shared by `arx setup` and the TUI)
def resolve_mode(mode: str, say=print) -> str:
    """Validate an autonomy mode, falling back to standard when the sandbox is unavailable."""
    if mode not in MODES:
        raise ValueError(f"--mode must be one of {', '.join(MODES)}")
    if mode == "sandboxed" and not sandbox_available():
        say("[yellow]! sandbox unavailable (Linux needs `bubblewrap` and `socat`); using standard mode.")
        mode = "standard"
    if mode == "bypass" and hasattr(os, "geteuid") and os.geteuid() == 0:
        say("[yellow]! running as root: Claude Code may refuse bypass mode for root outside a sandbox.")
    return mode


def keychain_login() -> bool:
    """macOS keeps the Claude Code login in the Keychain rather than ~/.claude/.credentials.json."""
    if not is_macos():
        return False
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "Claude Code-credentials"],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def has_agent_auth() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or (USER_CLAUDE / ".credentials.json").exists()
                or secrets().get("CLAUDE_CODE_OAUTH_TOKEN") or keychain_login())


def finish_setup(cfg: dict, mode: str, skills: list[str], plugins: list[str], have_auth: bool,
                 test: bool = True, say=print, status=None) -> dict:
    """Save the choices, build the lean agent profile and (optionally) verify agent auth."""
    from contextlib import nullcontext
    cfg["mode"] = mode
    cfg["library"] = {"skills": skills, "plugins": plugins}
    cfg["isolate"] = bool(have_auth)
    if not have_auth:
        say("[yellow]! agents will use your normal Claude Code config (less lean). Re-run `arx setup` to change.")
    save(cfg)
    build_profile(cfg)
    if test:
        with (status or nullcontext)("testing agent login…"):
            ok, msg = test_auth()
        if not ok and cfg["isolate"]:
            cfg["isolate"] = False
            save(cfg)
            ok2, _ = test_auth()
            say(f"[yellow]! clean profile could not authenticate ({msg}); falling back to your normal "
                f"config{' — works' if ok2 else ''}.")
        else:
            say(("[green]✓[/] agents can authenticate" if ok else f"[red]✗[/] agent auth failed: {msg}"))
    lib = cfg["library"]
    say(f"\n[green]✓[/] saved {CONFIG}  ·  mode [bold]{cfg['mode']}[/]  ·  "
        f"{len(lib['skills'])} skill(s), {len(lib['plugins'])} plugin(s) shared  ·  "
        f"profile {'isolated' if cfg['isolate'] else 'shared'}")
    return cfg
