"""Phone pushes through ntfy (https://ntfy.sh) for arx's own gates.

Off until you pick a topic (`arx notify set <topic>`). Pushes go out for: a question for you (a
human node or the lead asking), a task that finished, stopped or crashed, and a budget warning.
A human node with options gets one button per option; each button is a signed link to
`arx serve` (serve.py), so a leaked link can only give that one answer to that one question.

Anyone who knows the topic can read its pushes, so pick a long random one (`arx notify set`
makes one for you), and pushes carry only short summaries, never file contents or keys.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import urllib.request
from pathlib import Path

from . import profile

DEFAULT_SERVER = "https://ntfy.sh"
SECRET_SLOT = "serve-secret"      # Keychain slot (providers.get_key) for signing answer links
PUSH_PHASES = {"done", "finished", "stopped", "crashed", "failed"}


def settings() -> dict:
    n = profile.load().get("notify") or {}
    return {"topic": n.get("topic", ""), "server": (n.get("server") or DEFAULT_SERVER).rstrip("/"),
            "serve_url": (n.get("serve_url") or "").rstrip("/")}


def configure(topic: str | None = None, server: str | None = None, serve_url: str | None = None) -> dict:
    cfg = profile.load()
    n = dict(cfg.get("notify") or {})
    for k, v in (("topic", topic), ("server", server), ("serve_url", serve_url)):
        if v is not None:
            n[k] = v.strip()
    cfg["notify"] = n
    profile.save(cfg)
    return settings()


def random_topic() -> str:
    return "arx-" + secrets.token_urlsafe(18).replace("_", "").replace("-", "")[:22].lower()


# ------------------------------------------------------------------ signed answer links
def secret() -> str:
    """The signing secret, kept in the Keychain (made on first use)."""
    from . import providers
    s = providers.get_key(SECRET_SLOT)
    if not s:
        s = secrets.token_urlsafe(32)
        try:
            providers.set_key(SECRET_SLOT, s)
        except (ValueError, RuntimeError):
            return ""
    return s


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def unb64(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def sign(*parts: str, key: str | None = None) -> str:
    k = (key if key is not None else secret()).encode()
    return hmac.new(k, "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()[:32]


def verify(sig: str, *parts: str, key: str | None = None) -> bool:
    k = key if key is not None else secret()
    return bool(k) and hmac.compare_digest(sig, sign(*parts, key=k))


def answer_url(base: str, ws: Path, node: str, option: str, key: str | None = None) -> str:
    w, o = _b64(str(ws)), _b64(option)
    return f"{base}/answer/{w}/{node}/{o}?sig={sign(str(ws), node, option, key=key)}"


# ------------------------------------------------------------------ pushing
def push(title: str, message: str, priority: int = 3, tags: list[str] | None = None,
         actions: list[dict] | None = None, conf: dict | None = None, wait: bool = False) -> bool:
    """Send one push. Never raises; returns False when off or on any error."""
    c = conf or settings()
    if not c["topic"]:
        return False
    body = {"topic": c["topic"], "title": title[:120], "message": message[:600], "priority": priority,
            "tags": tags or [], **({"actions": actions[:3]} if actions else {})}

    def send() -> bool:
        try:
            req = urllib.request.Request(c["server"], data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                return 200 <= r.status < 300
        except Exception:
            return False
    if wait:
        return send()
    threading.Thread(target=send, daemon=True).start()
    return True


def on_event(state_dir: Path, kind: str, rec: dict) -> None:
    """Called for every event a run emits (state.State.emit); pushes the ones worth a phone buzz."""
    if kind not in ("needs_human", "phase", "warn"):
        return
    c = settings()
    if not c["topic"]:
        return
    ws = Path(state_dir).parent
    name = ws.name
    if kind == "needs_human":
        acts = []
        node, opts = rec.get("node"), rec.get("options") or []
        if node and opts and c["serve_url"]:
            key = secret()
            acts = [{"action": "http", "label": str(o)[:40], "method": "POST", "clear": True,
                     "url": answer_url(c["serve_url"], ws, node, str(o), key=key)} for o in opts[:3]]
        push(f"arx · {name} needs you", rec.get("text", ""), priority=4, tags=["question"], actions=acts, conf=c)
    elif kind == "phase" and rec.get("phase") in PUSH_PHASES:
        bad = rec["phase"] in ("crashed", "failed")
        push(f"arx · {name} {rec['phase']}", rec.get("detail", "") or rec["phase"], priority=4 if bad else 3,
             tags=["warning" if bad else "white_check_mark"], conf=c)
    elif kind == "warn" and "budget" in str(rec.get("text", "")).lower():
        push(f"arx · {name} budget", rec.get("text", ""), priority=3, tags=["moneybag"], conf=c)
