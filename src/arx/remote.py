"""Reach arx from your phone.

`arx serve`   a tiny HTTP endpoint for the buttons on ntfy pushes. Each button is a signed
              link (notify.answer_url) that gives one answer to one human node; nothing else is
              reachable. It listens on 127.0.0.1 unless you pass --host (for example your
              Tailscale address), and refuses any request without a valid signature.
`arx remote`  a Claude Code session with Remote Control on, on your Claude login, that knows the
              arx commands. Open it in the Claude app under Code to ask how a task is going,
              steer the lead, or answer its questions. It can run only `arx` commands.
"""
from __future__ import annotations

import os
import shutil
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import notify, taskrun
from .config import STATE_DIRNAME

GUIDE = """You are the arx phone bridge. The person is on their phone, so answer in two or three
short sentences. You can only run `arx` commands; never edit files.

Useful commands (WS is a task's workspace folder; `arx ls` lists them):
  arx ls                          tasks, newest first, with their state
  arx task show -w WS             a task's pipeline: each node's status, model, spend
  arx status -w WS                the run's header: phase, champion, spend, usage
  arx steer "MESSAGE" -w WS       tell the lead (or the next generation) something
  arx task answer NODE "TEXT" -w WS   answer a question a human node asked
  arx stop -w WS                  stop after the current step (ask before you do this)

Before stopping a task or answering a question on the person's behalf, say what you will do and
wait for their yes."""


def bridge_cmd(name: str = "arx") -> list[str]:
    return ["claude", "--remote-control", name, "--append-system-prompt", GUIDE,
            "--allowedTools", "Bash(arx:*)", "--disallowedTools", "Edit", "Write", "NotebookEdit"]


def bridge_env() -> dict:
    """Always the Claude login: Remote Control doesn't work with an API key."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL")}
    return env


def run_bridge(cwd: Path, name: str = "arx") -> None:
    if not shutil.which("claude"):
        raise SystemExit("`claude` isn't on PATH")
    os.chdir(cwd)
    os.execvpe("claude", bridge_cmd(name), bridge_env())


# ------------------------------------------------------------------ arx serve
class Handler(BaseHTTPRequestHandler):
    server_version = "arx"
    key = ""

    def log_message(self, fmt, *args):   # quiet; one line per answer below
        pass

    def _reply(self, code: int, text: str) -> None:
        body = (text + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):   # noqa: N802
        u = urlparse(self.path)
        parts = u.path.strip("/").split("/")
        sig = (parse_qs(u.query).get("sig") or [""])[0]
        if len(parts) != 4 or parts[0] != "answer":
            return self._reply(404, "not found")
        try:
            ws, node, option = Path(notify.unb64(parts[1])), parts[2], notify.unb64(parts[3])
        except Exception:
            return self._reply(400, "bad link")
        if not notify.verify(sig, str(ws), node, option, key=self.key):
            return self._reply(403, "bad signature")
        sd = ws / STATE_DIRNAME
        q = sd / "questions" / f"{node}.json"
        if not q.exists():
            return self._reply(404, "no such question")
        if (sd / "answers" / f"{node}.txt").exists():
            return self._reply(409, "already answered")
        taskrun.answer(sd, node, option)
        print(f"answered {ws.name}/{node}: {option}", flush=True)
        return self._reply(200, f"answered: {option}")

    do_GET = do_POST     # some ntfy clients open the link instead of posting


def make_server(host: str, port: int, key: str | None = None) -> ThreadingHTTPServer:
    k = key if key is not None else notify.secret()
    if not k:
        raise SystemExit("could not read or create the signing secret in the Keychain")
    handler = type("ArxHandler", (Handler,), {"key": k})
    return ThreadingHTTPServer((host, port), handler)


def serve(host: str = "127.0.0.1", port: int = 8765) -> None:
    srv = make_server(host, port)
    print(f"arx serve on http://{host}:{port} (answer links only; ctrl+c to stop)", file=sys.stderr, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
