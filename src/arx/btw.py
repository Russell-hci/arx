"""The "btw" chat: questions about a run that never affect it.

It runs in its own Claude Code session, in a scratch folder (.arx/btw/), with read-only tools
(Read, Grep, Glob) and the run's state folder added for reading. It never writes to the run,
and no run agent ever reads its log (.arx/btw/log.jsonl). Haiku by default, `/model sonnet`
for a harder question; 5-minute cache; answers capped at about 150 words. Its usage is logged
separately from the run's ledger, so it never trips the run's budget.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable

from . import profile, providers, usage

SYSTEM = ("You answer the user's questions about an arx autoresearch run. You are a bystander: never "
          "change files, never steer the run, never suggest you did. The run's state folder holds "
          "JOURNAL.md (every attempt and its gate result), INSIGHTS.md, STEER.md, events.jsonl (the event "
          "log), state.json, and agents/<id>.jsonl (full agent transcripts). The workspace holds TASK.md, "
          "RESEARCH.md and the code. Read only what the question needs (grep before reading big files). "
          "Answer in at most about 150 words, plainly, citing agent ids, generations and numbers.")
DEFAULT_MODEL = "haiku"


def _dir(state_dir: Path) -> Path:
    d = Path(state_dir) / "btw"
    d.mkdir(parents=True, exist_ok=True)
    return d


def history(state_dir: Path) -> list[dict]:
    try:
        return [json.loads(l) for l in (_dir(state_dir) / "log.jsonl").read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def _log(state_dir: Path, rec: dict) -> None:
    with open(_dir(state_dir) / "log.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")


def parse_model(question: str, current: str) -> tuple[str, str]:
    """`/model sonnet why did g3 fail?` -> ("sonnet", "why did g3 fail?")."""
    q = question.strip()
    if q.startswith("/model"):
        parts = q.split(maxsplit=2)
        model = parts[1] if len(parts) > 1 else current
        return model, (parts[2] if len(parts) > 2 else "")
    return current, q


def ask(ws: Path, question: str, model: str = DEFAULT_MODEL, binary: str = "claude",
        on_text: Callable[[str], None] | None = None, timeout: float = 300) -> dict:
    """Ask one question; returns {answer, model, error, tokens}. Resumes the run's btw session
    when the model is unchanged (a model switch rebuilds the cache, so it starts a new one)."""
    state_dir = Path(ws) / ".arx"
    d = _dir(state_dir)
    sess_file = d / "session.json"
    try:
        sess = json.loads(sess_file.read_text())
    except (OSError, ValueError):
        sess = {}
    resume = sess.get("id") if sess.get("model") == model else None
    prov = providers.for_state(state_dir)
    cmd = [*providers.command_prefix(prov, binary), "-p", question, "--output-format", "stream-json", "--verbose", "--max-turns", "8",
           "--model", providers.resolve(prov, model, "")[0] or model, "--allowedTools", "Read,Grep,Glob", "--disallowedTools", "Bash,Edit,Write,WebFetch,WebSearch",
           "--add-dir", str(state_dir), "--add-dir", str(ws), "--append-system-prompt", SYSTEM,
           "--strict-mcp-config"]
    if resume:
        cmd += ["--resume", resume]
    env = providers.env(prov, {**os.environ, **profile.agent_env(), "FORCE_PROMPT_CACHING_5M": "1"},
                        providers.resolve(prov, model, "")[0] or model)
    _log(state_dir, {"t": time.time(), "who": "you", "text": question, "model": model})
    out = {"answer": "", "model": model, "error": "", "tokens": {}}
    try:
        proc = subprocess.Popen(cmd, cwd=d, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        out["error"] = f"`{binary}` not found"
        return out
    t0 = time.time()
    for line in proc.stdout:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        reading = usage.parse_event(ev)
        if reading:
            usage.record(None, reading)       # account-wide only: btw is not part of the run
        if ev.get("type") == "assistant":
            for blk in (ev.get("message") or {}).get("content") or []:
                if blk.get("type") == "text" and on_text:
                    on_text(blk["text"])
        elif ev.get("type") == "result":
            out["answer"] = ev.get("result") or ""
            if ev.get("is_error"):
                out["error"] = out["answer"][:300] or ev.get("subtype", "error")
            if ev.get("session_id"):
                sess_file.write_text(json.dumps({"id": ev["session_id"], "model": model}))
            out["tokens"] = ev.get("modelUsage") or {}
        if time.time() - t0 > timeout:
            proc.kill()
            out["error"] = "timed out"
            break
    proc.wait()
    if not out["answer"] and not out["error"]:
        out["error"] = (proc.stderr.read() if proc.stderr else "")[-300:] or "no answer"
    _log(state_dir, {"t": time.time(), "who": "btw", "text": out["answer"] or f"(error) {out['error']}",
                     "model": model})
    return out
