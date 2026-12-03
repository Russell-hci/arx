"""arx-hook: the thin Claude Code hook every arx agent runs (stdlib only; it starts on every tool
call). Detectors decide in the daemon; this file only enforces the agent's policy and live state, and delivers the agent's mailbox. Usage: hook.py <HookEvent>, JSON on stdin.

Files under $ARX_STATE_DIR/metacog/:
  agents/<id>.json     written by the daemon: cwd, root, protect (regexes over workspace paths),
                       stakes, predict_require, stop_gate, require_files, nudge, measurements, anchor
  inbox/<id>.jsonl     notes for the agent, delivered after its next tool call
  ckpt/<id>            present while an L2 checkpoint is due
  hb/<id>.json         written here: proof that hooks run for this agent, Stop-block counter
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

READ_TOOLS = {"Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch", "TodoWrite", "NotebookRead"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_CMDS = {"cat", "head", "tail", "ls", "grep", "rg", "find", "wc", "diff", "sort", "uniq", "stat", "file",
             "pwd", "which", "du", "tree", "less", "jq", "true", "sleep", "env", "date", "nl", "cut"}
SAFE_DIRS = ("/tmp", "/private/tmp", "/var/folders", "/dev/null", "~/.cache", "~/.local/share/uv",
             "~/.arx/library", "~/.npm", "~/.cargo/registry")
SPLIT_RX = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
REDIR_RX = re.compile(r"(?:^|[^0-9&<>])(?:[12]?>>?|&>)\s*([^\s;&|<>]+)")
DENY_RX = [
    (re.compile(r"\bgit\s+push\b"), "`git push` publishes outside this machine"),
    (re.compile(r"\b(?:npm|pnpm|yarn|cargo|gem)\s+publish\b|\btwine\s+upload\b|\bpoetry\s+publish\b"),
     "publishing a package is outside the task"),
    (re.compile(r"\bgh\s+(?:pr|release|repo|issue)\s+(?:create|delete|merge|edit|close)\b"),
     "changing a GitHub repository is outside the task"),
    (re.compile(r"(?:^|\s)(?:ssh|scp|sftp)\s"), "remote shells and copies reach other machines"),
    (re.compile(r"\bcurl\b.*(?:\s-X\s*(?:POST|PUT|PATCH|DELETE)|\s(?:-d|--data\S*|-F|--form|-T|--upload-file)\s)"),
     "sending data to a network service is outside the task"),
    (re.compile(r"(?:^|\s)sudo\s"), "sudo changes the machine beyond the workspace"),
    (re.compile(r"\brm\s+-\w*[rR]\w*\s+(?:-\S+\s+)*(?:/|~|\$HOME)/?(?:\s|$)"), "this deletes a home or root directory"),
]


def _state() -> Path | None:
    d = os.environ.get("ARX_STATE_DIR")
    return Path(d) / "metacog" if d else None


def _load(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def _expand(p: str) -> str:
    return os.path.expanduser(p)


def write_targets(tool: str, inp: dict, cwd: str) -> list[str]:
    """Absolute paths a tool call would write or delete (best effort for Bash)."""
    if tool in WRITE_TOOLS:
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        return [os.path.normpath(os.path.join(cwd, _expand(p)))] if p else []
    if tool != "Bash":
        return []
    out = []
    for seg in SPLIT_RX.split(str(inp.get("command", ""))):
        out += REDIR_RX.findall(seg)
        try:
            w = shlex.split(seg)
        except ValueError:
            w = seg.split()
        while w and ("=" in w[0] and not w[0].startswith("-")):
            w = w[1:]                                  # VAR=x cmd
        if not w:
            continue
        cmd, args = os.path.basename(w[0]), [a for a in w[1:] if not a.startswith("-")]
        if cmd in ("rm", "rmdir", "unlink", "touch", "truncate", "tee", "mkdir"):
            out += args
        elif cmd in ("mv", "cp", "install", "ln") and args:
            out += args if cmd == "mv" else args[-1:]
        elif cmd == "sed" and any(a.startswith("-i") or a == "--in-place" for a in w):
            out += args[1:]
        elif cmd == "git" and len(w) > 2 and w[1] in ("checkout", "restore") and "--" in w:
            out += w[w.index("--") + 1:]
    return [os.path.normpath(os.path.join(cwd, _expand(t))) for t in out if t and not t.startswith("&")]


def _under(t: str, d: str) -> bool:
    return t == d or t.startswith(d.rstrip("/") + "/")


def tier(tool: str, inp: dict, cwd: str, root: str, home: str = "") -> tuple[int, str]:
    """Stakes tier of one tool call: 0 read, 1 workspace write, 2 notable, 3 deny (with why).
    Writes are fine inside the task root or the agent's own directory (`home`)."""
    if tool in READ_TOOLS:
        return 0, ""
    cmd = str(inp.get("command", "")) if tool == "Bash" else ""
    for rx, why in DENY_RX:
        if cmd and rx.search(cmd):
            return 3, why
    if cmd and re.search(r"\bgit\s+reset\s+--hard\b", cmd) and os.path.realpath(cwd) == os.path.realpath(root):
        return 3, "`git reset --hard` in the main workspace discards work that has no other copy"
    targets = write_targets(tool, inp, cwd)
    user_home = os.path.expanduser("~")
    for t in targets:
        if not _under(t, root) and not (home and _under(t, home)) and not any(_under(t, _expand(d)) for d in SAFE_DIRS):
            if t.startswith(os.path.join(user_home, ".arx")):
                return 3, "~/.arx holds arx's own settings and other tasks"
            return 3, f"{t} is outside the workspace"
    if cmd and re.search(r"\b(?:pip|pip3|uv|npm|pnpm|yarn|cargo|brew|apt|apt-get)\s+(?:install|add)\b", cmd):
        return 2, "installs packages"
    if cmd and re.search(r"(?:^|[\s;&|])(?:rm|rmdir)\s", cmd):
        return 2, "deletes files"
    if not targets and cmd:
        first = SPLIT_RX.split(cmd.strip())[0].split()
        name = os.path.basename(first[0]) if first else ""
        if (name in READ_CMDS and not re.search(r"\s-(?:delete|exec|fprint)", cmd)) or (name == "git" and len(first) > 1 and first[1] in ("diff", "log", "status", "show")) \
                or (name == "arx" and len(first) > 1 and first[1] in ("eval", "compare", "inspect", "note")):
            return 0, ""
    return 1, ""


def protected_hit(targets: list[str], a: dict) -> str:
    """The first target matching the agent's protected globs, relative to its own workspace."""
    rxs = [re.compile(r) for r in a.get("protect") or []]
    for t in targets:
        base = next((b for b in (a.get("cwd"), a.get("root")) if b and _under(t, b)), "")
        rel = os.path.relpath(t, base) if base else ""
        if rel and any(r.match(rel) for r in rxs):
            return rel
    return ""


def pop_inbox(mc: Path, agent: str) -> list[dict]:
    p = mc / "inbox" / f"{agent}.jsonl"
    if not p.exists():
        return []
    with open(p, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        lines = f.read().splitlines()
        f.seek(0)
        f.truncate()
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))


def pre_tool(mc: Path, agent: str, ev: dict) -> None:
    a = _load(mc / "agents" / f"{agent}.json")
    tool, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    cwd = ev.get("cwd") or a.get("cwd") or os.getcwd()
    why = ""
    hit = protected_hit(write_targets(tool, inp, cwd), a)
    t, t_why = tier(tool, inp, cwd, a.get("root") or cwd, a.get("cwd", ""))
    if t == 3 and not a.get("stakes", True):
        t = 1
    cmd = str(inp.get("command", "")) if tool == "Bash" else ""
    if hit:
        why = (f"{hit} is part of this task's acceptance checks or intent, so it is write-protected. "
               f"If it is genuinely wrong, record that with: arx note defect {hit} \"why\" and carry on.")
    elif t == 3:
        why = (f"This action is blocked by arx's stakes policy: {t_why}. If the task really needs it, "
               "say so in your final message and the user will decide.")
    elif (mc / "ckpt" / agent).exists() and t > 0 and not re.match(r"\s*arx\s+note\b", cmd):
        why = ("A checkpoint is due (see the latest [arx] note). Read-only tools stay available. Record it "
               "with: arx note checkpoint --expect \"what you expect the next step to show\" "
               "--next \"your next step\"")
    elif a.get("predict_require") and re.search(r"\barx\s+compare\b", cmd) and "--expect" not in cmd:
        why = "This task records a prediction with every measurement: add --expect \"+2%\" (and optionally --p-win 0.6)."
    if why:
        _out({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                     "permissionDecisionReason": "[arx] " + why}})
        with open(mc / "blocks.jsonl", "a") as f:
            f.write(json.dumps({"t": time.time(), "agent": agent, "tool": tool, "why": why[:200],
                                "kind": "protect" if hit else ("stakes" if t == 3 else "gate")}) + "\n")


def post_tool(mc: Path, agent: str, ev: dict) -> None:
    notes = pop_inbox(mc, agent)
    if notes:
        _out({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                     "additionalContext": "\n".join("[arx] " + n.get("text", "") for n in notes)}})


def stop(mc: Path, agent: str, ev: dict, hb: dict) -> None:
    a = _load(mc / "agents" / f"{agent}.json")
    cwd = Path(ev.get("cwd") or a.get("cwd") or ".")
    if not a.get("stop_gate") or hb.get("stop_blocks", 0) >= 2:
        return
    reasons = []
    missing = [f for f in a.get("require_files") or [] if not (cwd / f).exists()]
    if missing:
        reasons.append("These files the harness reads after you stop do not exist yet: " + ", ".join(missing) + ".")
    elif a.get("nudge") and not hb.get("nudged") and int(a.get("measurements", 0)) < 2 \
            and int(a.get("turns", 0)) < int(a.get("max_turns", 100)) // 4 \
            and str(_load(cwd / (a.get("require_files") or ["."])[0]).get("result", "")).lower() != "improved":
        hb["nudged"] = True
        reasons.append(a.get("nudge"))
    if reasons:
        hb["stop_blocks"] = hb.get("stop_blocks", 0) + 1
        _out({"decision": "block", "reason": "[arx] " + " ".join(reasons)})


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    mc, agent = _state(), os.environ.get("ARX_AGENT_ID", "")
    if not mc or not agent or not mc.exists():
        return 0
    try:
        ev = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        ev = {}
    hbp = mc / "hb" / f"{agent}.json"
    hb = _load(hbp)
    hb["t"] = time.time()
    if event == "PreToolUse":
        pre_tool(mc, agent, ev)
    elif event == "PostToolUse":
        post_tool(mc, agent, ev)
    elif event == "Stop":
        stop(mc, agent, ev, hb)
    elif event in ("SessionStart", "PreCompact"):
        anchor = _load(mc / "agents" / f"{agent}.json").get("anchor", "")
        if anchor and event == "PreCompact":
            sys.stdout.write("Keep this block verbatim in the summary:\n" + anchor)
        elif anchor and ev.get("source") == "compact":
            _out({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": anchor}})
    hbp.parent.mkdir(parents=True, exist_ok=True)
    hbp.write_text(json.dumps(hb))
    return 0


if __name__ == "__main__":
    sys.exit(main())
