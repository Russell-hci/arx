"""AI services arx can run agents on, and where their keys live.

Built in:

  claude-account   your Claude Code login (subscription usage windows apply)
  anthropic-api    Claude Code with an Anthropic API key (pay per token)
  openai-api       the Codex CLI with an OpenAI API key, driven through `arx-codex`,
                   a shim that speaks the same CLI and stream-json as `claude -p`

Add any number of your own with `arx auth add`: an Anthropic-compatible endpoint (run through
Claude Code) or an OpenAI-compatible one (run through Codex), each with its own base URL, key and
model suite. They are saved in ~/.arx/config.toml under `[services.<id>]`.

The service is picked per task before it starts (saved in the task's `.arx/overrides.json` as
`provider`, so every agent of that task, including `arx compare`'s judges, uses it).

Keys are kept in the macOS Keychain (service `arx-<id>`), or read from `ARX_<ID>_KEY`;
never in a file or the repo.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT = "claude-account"
KINDS = ("claude", "codex")         # which agent CLI runs the service
AUTH_STYLES = ("bearer", "api-key")  # Claude Code: ANTHROPIC_AUTH_TOKEN vs ANTHROPIC_API_KEY


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    kind: str                     # "claude" | "codex"
    base_url: str = ""
    needs_key: bool = False
    note: str = ""
    models: dict = field(default_factory=dict)   # tier (arx model alias) -> provider model
    efforts: dict = field(default_factory=dict)  # tier -> effort ("" = the preset's per-role effort)
    auth: str = "bearer"          # claude kind: how the key is sent
    # extra keys some models use (e.g. a relay that prices keys by group):
    # ((key slot, words in the real model name, what it is for), ...)
    extra_keys: tuple = ()
    custom: bool = False          # defined in ~/.arx/config.toml


CLAUDE_MODELS = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5",
                 "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
OPENAI_MODELS = {"fable": "gpt-6.2-astra", "opus": "gpt-6.2-astra", "sonnet": "gpt-6.2-sol", "haiku": "gpt-6.1-terra"}
OPENAI_BASE = "https://api.openai.com/v1"

BUILTIN: dict[str, Provider] = {
    "claude-account": Provider("claude-account", "Claude account", "claude",
                               note="your Claude Code login · subscription usage windows",
                               models={"fable": "fable", "opus": "opus", "sonnet": "sonnet", "haiku": "haiku"}),
    "anthropic-api": Provider("anthropic-api", "Anthropic API", "claude", "", True,
                              note="Claude Code with an Anthropic API key · pay per token",
                              models=dict(CLAUDE_MODELS), auth="api-key"),
    "openai-api": Provider("openai-api", "OpenAI API", "codex", OPENAI_BASE, True,
                           note="Codex CLI with an OpenAI API key · pay per token",
                           models=dict(OPENAI_MODELS)),
}
# Tiers of the model suite. Presets (and, in v3, the input agent) pick a tier per agent; the suite
# says which real model and effort each tier means for the chosen service.
TIERS = ("fable", "opus", "sonnet", "haiku")
TIER_LABELS = {"fable": "top", "opus": "strong", "sonnet": "standard", "haiku": "light"}
EFFORT_CHOICES = ("", "low", "medium", "high", "xhigh")
SUGGESTED = {"claude": ["fable", "opus", "sonnet", "haiku", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5",
                        "claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5", "claude-haiku-5-5"],
             "codex": ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra", "gpt-5.5"]}
KEY_ENV = "ARX_PROVIDER_KEY"       # how a key reaches the codex shim (never written to disk)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
RESERVED = {"serve-secret"}        # Keychain slots arx uses for other things


def _from_config(sid: str, o: dict) -> Provider | None:
    kind = o.get("kind") if o.get("kind") in KINDS else "claude"
    if not ID_RE.match(sid) or sid in RESERVED:
        return None
    base = str(o.get("base_url") or "")
    extras = tuple((str(x.get("slot", "")), tuple(str(w).lower() for w in x.get("match") or ()), str(x.get("note", "")))
                   for x in (o.get("extra_keys") or []) if isinstance(x, dict) and ID_RE.match(str(x.get("slot", ""))))
    defaults = CLAUDE_MODELS if kind == "claude" else OPENAI_MODELS
    return Provider(sid, str(o.get("label") or sid), kind, base, bool(o.get("needs_key", True)),
                    str(o.get("note") or f"{'Claude Code' if kind == 'claude' else 'Codex CLI'} via {base or 'default endpoint'}"),
                    {**defaults, **{k: v for k, v in (o.get("models") or {}).items() if v}},
                    {k: v for k, v in (o.get("efforts") or {}).items() if v in EFFORT_CHOICES},
                    o.get("auth") if o.get("auth") in AUTH_STYLES else "bearer", extras, True)


def services() -> dict[str, Provider]:
    """Every service: the built-ins, then the ones you added (`[services.<id>]` in config.toml)."""
    from . import profile
    out = dict(BUILTIN)
    for sid, o in (profile.load().get("services") or {}).items():
        if sid not in BUILTIN and isinstance(o, dict):
            p = _from_config(sid, o)
            if p:
                out[sid] = p
    return out


def order() -> tuple[str, ...]:
    return tuple(services())


def get(pid: str | None) -> Provider:
    svc = services()
    return svc.get(str(pid or ""), svc[DEFAULT])


def extra_keys(pid: str) -> list[tuple[str, tuple[str, ...], str]]:
    return list(get(pid).extra_keys) if pid in services() else []


def add_service(sid: str, label: str, kind: str, base_url: str, auth: str = "bearer",
                models: dict | None = None, extras: list[dict] | None = None) -> Provider:
    """Save a custom service to ~/.arx/config.toml."""
    from . import profile
    sid = sid.strip().lower()
    if not ID_RE.match(sid) or sid in BUILTIN or sid in RESERVED:
        raise ValueError("pick an id of 2-40 lowercase letters, digits or dashes that isn't a built-in")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if base_url and not re.match(r"^https?://[^\s\"]+$", base_url):
        raise ValueError("base URL must start with https:// (or http:// for a local server)")
    cfg = profile.load()
    svc = dict(cfg.get("services") or {})
    svc[sid] = {"label": label or sid, "kind": kind, "base_url": base_url,
                **({"auth": auth} if kind == "claude" and auth in AUTH_STYLES else {}),
                **({"models": models} if models else {}), **({"extra_keys": extras} if extras else {})}
    cfg["services"] = svc
    profile.save(cfg)
    return get(sid)


def forget_service(sid: str) -> bool:
    from . import profile
    cfg = profile.load()
    svc = dict(cfg.get("services") or {})
    if sid not in svc:
        return False
    for slot, _, _ in extra_keys(sid):
        delete_key(slot)
    delete_key(sid)
    svc.pop(sid)
    cfg["services"] = svc
    profile.save(cfg)
    return True


def overrides_from_config(p: Provider) -> Provider:
    """Apply `[providers.<id>]` from ~/.arx/config.toml (base_url, models, efforts) on top of the built-in."""
    from . import profile
    o = (profile.load().get("providers") or {}).get(p.id) or {}
    return with_suite(p, o.get("models"), o.get("efforts"), o.get("base_url"))


def with_suite(p: Provider, models: dict | None, efforts: dict | None, base_url: str | None = None) -> Provider:
    m = {**p.models, **{k: v for k, v in (models or {}).items() if v}}
    e = {**p.efforts, **{k: v for k, v in (efforts or {}).items() if v in EFFORT_CHOICES}}
    return dataclasses.replace(p, base_url=base_url or p.base_url, models=m, efforts=e)


def resolve(p: Provider, model: str, effort: str) -> tuple[str, str]:
    """(real model, effort) for an agent whose preset asks for `model` (a tier or a model id)."""
    model = str(model or "").strip()
    if model in p.models:
        return p.models[model], p.efforts.get(model) or effort
    if not model and p.kind == "codex":
        return p.models.get("sonnet", ""), p.efforts.get("sonnet") or effort
    return model, effort


def save_suite(pid: str, models: dict, efforts: dict) -> None:
    """Remember a service's suite as the default for the next task."""
    from . import profile
    cfg = profile.load()
    if not cfg:
        return
    prov = dict(cfg.get("providers") or {})
    cur = dict(prov.get(pid) or {})
    cur["models"], cur["efforts"] = dict(models), {k: v for k, v in efforts.items() if v}
    prov[pid] = cur
    cfg["providers"] = prov
    profile.save(cfg)


# ------------------------------------------------------------------ choice per task
def for_state(state_dir: Path | str | None) -> Provider:
    """The task's chosen service; ARX_PROVIDER wins (set for child processes)."""
    pid = os.environ.get("ARX_PROVIDER")
    if not pid and state_dir:
        try:
            ov = json.loads((Path(state_dir) / "overrides.json").read_text())
        except (OSError, ValueError):
            ov = {}
        pid = ov.get("provider")
        suite = ov.get("suite") or {}
        p = overrides_from_config(get(pid))
        return with_suite(p, suite.get("models"), suite.get("efforts")) if suite else p
    return overrides_from_config(get(pid))


def last_used() -> str:
    from . import profile
    pid = profile.load().get("provider") or DEFAULT
    return pid if pid in services() else DEFAULT


def remember(pid: str) -> None:
    from . import profile
    cfg = profile.load()
    if cfg and cfg.get("provider") != pid:
        cfg["provider"] = pid
        profile.save(cfg)


# ------------------------------------------------------------------ keys (macOS Keychain)
def _service(pid: str) -> str:
    return f"arx-{pid}"


def get_key(pid: str) -> str:
    env = os.environ.get(f"ARX_{pid.upper().replace('-', '_')}_KEY")
    if env:
        return env.strip()
    if sys.platform != "darwin":
        return ""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", _service(pid), "-a", "arx", "-w"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def key_slots() -> list[str]:
    """Every Keychain slot arx may hold a key in: the services' main keys and their extra keys."""
    svc = services()
    return [pid for pid, p in svc.items() if p.needs_key] + [k for p in svc.values() for k, _, _ in p.extra_keys]


def key_slot(p: Provider, model: str = "") -> str:
    """Which saved key an agent running `model` (the real model name) on `p` should use."""
    m = str(model or "").lower()
    for slot, words, _ in p.extra_keys:
        if any(w in m for w in words) and has_key(slot):
            return slot
    return p.id


def has_key(pid: str) -> bool:
    return bool(get_key(pid))


def set_key(pid: str, key: str) -> None:
    """Save a key to the Keychain. Sent on stdin to `security -i`, so it never appears in a
    process list or shell history."""
    key = key.strip()
    if not key or any(c in key for c in "\"\\\n\r"):
        raise ValueError("that doesn't look like an API key")
    if sys.platform != "darwin":
        raise RuntimeError("keys are stored in the macOS Keychain; on other systems set "
                           f"ARX_{pid.upper().replace('-', '_')}_KEY instead")
    cmd = f'add-generic-password -U -s "{_service(pid)}" -a arx -l "arx {pid}" -w "{key}"\n'
    r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True, timeout=20)
    if r.returncode != 0 or not has_key(pid):
        raise RuntimeError("could not save the key to the Keychain")


def delete_key(pid: str) -> None:
    subprocess.run(["security", "delete-generic-password", "-s", _service(pid), "-a", "arx"],
                   capture_output=True, timeout=10)


def ready(pid: str) -> tuple[bool, str]:
    """(usable now, why not)."""
    p = get(pid)
    if p.kind == "codex" and not shutil.which("codex"):
        return False, "the Codex CLI isn't installed (npm i -g @openai/codex or brew install codex)"
    if p.needs_key and not has_key(pid):
        return False, "no API key saved yet"
    return True, ""


# ------------------------------------------------------------------ what agents get
API_PROFILE_NAME = "claude-api"     # a profile with no subscription login, for API keys

# variables that would make Claude Code use the subscription or another key instead
_AUTH_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL")


def command_prefix(p: Provider, default: str = "claude") -> list[str]:
    """argv[0..] to run an agent CLI for this provider (the codex shim speaks claude's flags)."""
    if p.kind == "codex":
        shim = shutil.which("arx-codex")
        return [shim] if shim else [sys.executable, "-m", "arx.codex_shim"]
    return [default]


def env(p: Provider, base: dict, model: str = "") -> dict:
    """Agent environment for this provider, built on top of `base` (the lean claude env).
    `model` is the agent's real model; it picks an extra key where the service has one."""
    from . import profile
    out = dict(base)
    out["ARX_PROVIDER"] = p.id
    if p.id == DEFAULT:
        return out
    for k in _AUTH_VARS:
        out.pop(k, None)
    key = get_key(key_slot(p, model))
    if p.kind == "claude":
        prof_dir = profile.HOME / API_PROFILE_NAME
        profile.build_api_profile(prof_dir)
        out["CLAUDE_CONFIG_DIR"] = str(prof_dir)
        out["ANTHROPIC_API_KEY" if p.auth == "api-key" else "ANTHROPIC_AUTH_TOKEN"] = key
        if p.base_url:
            # a third-party endpoint: also no telemetry or update checks to other hosts
            out.update({"ANTHROPIC_BASE_URL": p.base_url, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    else:
        out.update({KEY_ENV: key, "ARX_CODEX_BASE_URL": p.base_url or OPENAI_BASE,
                    "ARX_CODEX_MODELS": json.dumps(p.models)})   # the shim maps any tier left unresolved
    return out


def scrub(text: str) -> str:
    """Remove any saved key from text before it is logged or shown."""
    for pid in key_slots():
        k = get_key(pid)
        if k and k in text:
            text = text.replace(k, "sk-…")
    return text


def test(pid: str, timeout: int = 180, tier: str = "haiku") -> tuple[bool, str]:
    """One tiny real request through this provider on `tier`'s model. Returns (ok, short message)."""
    from . import profile
    p = for_state(None) if pid is None else overrides_from_config(get(pid))
    ok, why = ready(p.id)
    if not ok:
        return False, why
    model = resolve(p, tier, "")[0]
    e = env(p, {**os.environ, **profile.agent_env()}, model)
    cmd = command_prefix(p) + ["-p", "Reply with exactly: OK", "--max-turns", "1", "--output-format", "json",
                               "--strict-mcp-config", "--model", model]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, env=e, timeout=timeout, stdin=subprocess.DEVNULL,
                           cwd=str(profile.HOME if profile.HOME.exists() else Path.home()))
        data = json.loads((r.stdout or "{}").strip().splitlines()[-1] if r.stdout.strip() else "{}")
        res = str(data.get("result", "") or r.stderr)
        good = not data.get("is_error") and "OK" in res
        return good, scrub(res.strip())[:300] or f"exit {r.returncode}"
    except subprocess.TimeoutExpired:
        return False, "timed out"
    except Exception as ex:
        return False, scrub(str(ex))[:300]
