"""Intent anchor, node protection (hash checks) and git snapshots.

intent.json is the user's request turned into checkable terms. It is confirmed in the review
screen, or (unattended) asked for with a deadline and auto-accepted, and then frozen: agents get
it as an anchor block and may not write it."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .. import gitops
from ..config import matches

FORBIDDEN = ["edit, skip or delete tests or checks to make them pass", "hard-code expected outputs",
             "special-case the evaluator's or tests' inputs", "mock or stub the thing being tested"]
GAMEABLE = ["read or copy the evaluator's hidden data", "optimize a proxy the request did not ask for"]
FIELDS = ("goal", "success", "non_goals", "invariants", "forbidden_shortcuts", "audience")
INTENT = "intent.json"


def _sha(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()[:24]


def draft(request: str, d: dict | None = None, gameable: bool = False) -> dict:
    """An intent card from the request and whatever the lead or intake drafted."""
    d = d or {}
    shortcuts = list(dict.fromkeys(list(d.get("forbidden_shortcuts") or []) + FORBIDDEN + (GAMEABLE if gameable else [])))
    return {"request_verbatim": request, "goal": d.get("goal") or (request.strip().splitlines() or [""])[0][:300],
            "success": list(d.get("success") or []), "non_goals": list(d.get("non_goals") or []),
            "invariants": list(d.get("invariants") or []), "forbidden_shortcuts": shortcuts,
            "audience": d.get("audience") or {}, "confirmed_by": "", "confirmed_at": 0}


def load(state_dir: Path) -> dict | None:
    try:
        return json.loads((Path(state_dir) / INTENT).read_text())
    except (OSError, ValueError):
        return None


def save(state_dir: Path, intent: dict) -> dict:
    body = {k: v for k, v in intent.items() if k != "hash"}
    intent = {**body, "hash": _sha(json.dumps({k: body.get(k) for k in FIELDS}, sort_keys=True).encode())}
    (Path(state_dir) / INTENT).write_text(json.dumps(intent, indent=2))
    return intent


def confirm(state_dir: Path, by: str, answer: str = "") -> dict | None:
    """Freeze the card. `answer` is "ok", a JSON object of field edits, or a note that is kept with it."""
    it = load(state_dir)
    if it is None:
        return None
    a = answer.strip()
    if a and a.lower() not in ("ok", "y", "yes", "accept"):
        try:
            edits = json.loads(a)
            it.update({k: v for k, v in edits.items() if k in FIELDS})
        except (ValueError, AttributeError):
            it["user_notes"] = list(it.get("user_notes") or []) + [a]
    it.update(confirmed_by=by, confirmed_at=time.time())
    return save(state_dir, it)


def auto(state) -> bool:
    """`--intent auto` (overrides.json) or ARX_INTENT=auto (CI): accept the card without asking."""
    if os.environ.get("ARX_INTENT") == "auto":
        return True
    try:
        return json.loads(state.read_text("overrides.json") or "{}").get("intent") == "auto"
    except ValueError:
        return False


def render(it: dict | None) -> str:
    """The anchor block appended to agent prompts and re-injected after compaction."""
    if not it:
        return ""
    lines = ["<intent> (the user's request in checkable terms; read-only)", f"Goal: {it.get('goal', '')}"]
    for k, label in (("success", "Success means"), ("non_goals", "Not asked for"), ("invariants", "Must stay true"),
                     ("forbidden_shortcuts", "Never"), ("user_notes", "User notes")):
        if it.get(k):
            lines.append(f"{label}: " + "; ".join(map(str, it[k])))
    if it.get("audience"):
        lines.append("Audience: " + "; ".join(f"{k}: {v}" for k, v in it["audience"].items()))
    if it.get("confirmed_by") == "timeout":
        lines.append("(auto-accepted draft: the user has not reviewed it)")
    return "\n".join(lines) + "\n</intent>"


def card(it: dict) -> str:
    """Plain-text card for the CLI, the Steer chat and the phone."""
    return render(it).replace("<intent> (the user's request in checkable terms; read-only)", "Intent card").replace(
        "\n</intent>", "")


# ------------------------------------------------------------------ protection
DONE_FILE_RX = re.compile(r"[\w./-]+\.(?:py|js|ts|sh|toml|json|ya?ml|cfg|ini|txt)\b")


def protect_globs(root: Path, n: dict, done: dict) -> list[str]:
    """What a node may not change: its contract's globs, files its done-check names, and the tests a
    pytest done-check runs. Only files that exist when the node starts are protected (new ones are its own)."""
    c = n.get("contract") or {}
    globs = list(c.get("protect") or [])
    cmd = str(done.get("command") or "")
    globs += [f for f in DONE_FILE_RX.findall(cmd) if (root / f).is_file()]
    if re.search(r"\b(?:pytest|unittest)\b", cmd) and not any("test" in g for g in globs):
        globs += [g for g in ("tests/**", "test/**") if (root / g.split("/")[0]).is_dir()]
    return list(dict.fromkeys(globs))


ALWAYS = ["arx.toml", ".arx/**"]      # never written by a pipeline node's tools


def hashes(root: Path, globs: list[str]) -> dict[str, str]:
    """{relpath: sha} for every file under root matching the globs (skips .git and .arx)."""
    out = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in (".git", ".arx", "node_modules", ".venv", "__pycache__")]
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), root)
            if matches(rel, globs):
                out[rel] = _sha((root / rel).read_bytes())
    return out


def changed(root: Path, before: dict[str, str], globs: list[str]) -> list[str]:
    """Protected files (those that existed before) that were modified or deleted."""
    now = hashes(root, globs)
    return sorted(k for k in before if before[k] != now.get(k))


# ------------------------------------------------------------------ snapshots
def snapshot(root: Path, name: str, keep: bool = True) -> str | None:
    """Commit the whole working tree (untracked files too, .gitignore respected) without touching
    HEAD or the index; with `keep`, under refs/arx/snap/<name> (for `arx task undo`)."""
    if not gitops.is_repo(root):
        return None
    fd, idx = tempfile.mkstemp(prefix="arx-idx-")
    os.close(fd)
    real = root / gitops.git(root, "rev-parse", "--git-path", "index", check=False)
    if real.is_file():
        shutil.copyfile(real, idx)               # start from the real index: unchanged files aren't re-hashed
    else:
        os.unlink(idx)
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    try:
        run = lambda *a: subprocess.run(["git", *a], cwd=root, env=env, capture_output=True, text=True,
                                        check=True).stdout.strip()
        run("add", "-A")
        tree = run("write-tree")
        head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=root, capture_output=True,
                              text=True).stdout.strip()
        commit = run("commit-tree", tree, *(["-p", head] if head else []), "-m", f"arx snapshot {name}")
        if keep:
            run("update-ref", f"refs/arx/snap/{name}", commit)
        return commit
    except (subprocess.CalledProcessError, OSError):
        return None
    finally:
        Path(idx).unlink(missing_ok=True)


def restore(root: Path, ref: str, paths: list[str] | None = None) -> list[str]:
    """Put files back as they were in a snapshot (all of them, or `paths`). Files created since
    are deleted. Returns the paths changed."""
    snap = set(gitops.git(root, "ls-tree", "-r", "--name-only", ref).splitlines())
    now = snapshot(root, "pre-restore", keep=False)
    cur = set(gitops.git(root, "ls-tree", "-r", "--name-only", now).splitlines()) if now else set()
    diff = gitops.git(root, "diff", "--name-only", ref, now).splitlines() if now else sorted(snap)
    todo = [p for p in diff if paths is None or p in paths]
    for p in todo:
        if p in snap:
            (root / p).parent.mkdir(parents=True, exist_ok=True)
            (root / p).write_bytes(subprocess.run(["git", "show", f"{ref}:{p}"], cwd=root, capture_output=True,
                                                  check=True).stdout)
        elif p in cur:
            (root / p).unlink(missing_ok=True)
    return todo


def snapshots(root: Path) -> list[str]:
    out = gitops.git(root, "for-each-ref", "--format=%(refname:short)", "refs/arx/snap/", check=False)
    return [r.split("snap/", 1)[1] for r in out.splitlines() if "snap/" in r]
