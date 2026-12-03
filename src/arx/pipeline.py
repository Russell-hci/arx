"""Tasks as pipelines: a graph of nodes the lead plans with you, runs and reshapes.

A pipeline lives in `.arx/pipeline.json`; every saved version is also kept under
`.arx/pipeline_history/` so each change to the graph has a diff.

Node types (each maps to one workflow pattern):
  agent   one job (research, build, test, write); done when its done-check passes
  fanout  N jobs at once, then joined; done when all finish (or `need` of them succeed)
  loop    the v2 autoresearch ratchet (workers, gates, champion, patience)
  branch  picks which downstream nodes run, from a command, a file, or a default
  human   asks you; done when you answer or its timeout picks the default
  trigger wakes the nodes that need it on a file change, a schedule, a failure or a message;
          it never finishes (the task idles while it is armed) until it is removed
  subgraph  a saved pipeline (library.py) reused as one node; expanded when the graph is saved

Agents ask for a tier, not a model: top / strong / standard / light. The task's model suite
(providers.py) turns a tier into a real model and effort for the chosen AI service.
"""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path

NODE_TYPES = ("agent", "fanout", "loop", "branch", "human", "trigger", "subgraph")
TRIGGER_ON = ("file", "every_min", "failure", "message")
TIERS = {"top": "fable", "strong": "opus", "standard": "sonnet", "light": "haiku"}
EFFORTS = ("", "low", "medium", "high", "xhigh")
TERMINAL = ("done", "failed", "skipped", "stopped")
ID_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
FILE = "pipeline.json"

# Task budgets by efficiency dial: window points on the Claude account, dollars on an API service.
BUDGET_POINTS = {"frugal": 15, "balanced": 30, "thorough": 50, "max": 0}
BUDGET_USD = {"frugal": 3.0, "balanced": 8.0, "thorough": 20.0, "max": 0.0}
# The highest tier a node may use under each dial (the lead may go one higher for an escalation).
TIER_CEILING = {"frugal": "standard", "balanced": "strong", "thorough": "strong", "max": "top"}
TIER_ORDER = ("light", "standard", "strong", "top")


def model_for(tier: str) -> str:
    """The arx model alias (what presets and the suite use) for a tier."""
    return TIERS.get(str(tier or "standard"), str(tier or "sonnet"))


def path(state_dir: Path) -> Path:
    return Path(state_dir) / FILE


def load(state_dir: Path) -> dict | None:
    try:
        return json.loads(path(state_dir).read_text())
    except (OSError, ValueError):
        return None


def save(state_dir: Path, p: dict, note: str = "") -> int:
    """Expand subgraphs, validate and save; returns the new version number. Raises ValueError on
    an invalid graph."""
    from . import library
    p, probs = library.expand(p)
    errs = probs + validate(p)
    if errs:
        raise ValueError("; ".join(errs))
    sd = Path(state_dir)
    hist = sd / "pipeline_history"
    hist.mkdir(parents=True, exist_ok=True)
    version = len(list(hist.glob("*.json"))) + 1
    p = dict(p, version=version, saved_at=time.time(), note=note)
    text = json.dumps(p, indent=2, ensure_ascii=False)
    (hist / f"{version:03d}.json").write_text(text)
    tmp = path(sd).with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path(sd))
    return version


def nodes(p: dict) -> dict[str, dict]:
    return {n["id"]: n for n in p.get("nodes", [])}


def validate(p: dict) -> list[str]:
    errs: list[str] = []
    ns = p.get("nodes")
    if not isinstance(ns, list) or not ns:
        return ["the pipeline has no nodes"]
    ids = [n.get("id") for n in ns if isinstance(n, dict)]
    if len(ids) != len(ns):
        return ["every node must be an object"]
    if len(set(ids)) != len(ids):
        errs.append("node ids must be unique")
    known = set(ids)
    loops = 0
    for n in ns:
        i = n.get("id", "?")
        if not isinstance(i, str) or not ID_RX.match(i):
            errs.append(f"bad node id {i!r} (lowercase letters, digits, - and _)")
        t = n.get("type")
        if t not in NODE_TYPES:
            errs.append(f"{i}: unknown type {t!r}")
        for d in n.get("needs", []) or []:
            if d not in known:
                errs.append(f"{i}: needs unknown node {d!r}")
        if n.get("tier") and n["tier"] not in TIERS:
            errs.append(f"{i}: tier must be one of {', '.join(TIERS)}")
        if n.get("effort", "") not in EFFORTS:
            errs.append(f"{i}: effort must be one of low, medium, high, xhigh")
        if t in ("agent", "loop") and not str(n.get("task") or "").strip():
            errs.append(f"{i}: an {t} node needs a task")
        if t == "fanout":
            jobs = n.get("jobs") or []
            if not jobs or not all(isinstance(j, dict) and str(j.get("task") or "").strip() for j in jobs):
                errs.append(f"{i}: a fanout node needs jobs, each with a task")
        if t == "branch":
            for rule in n.get("when", []) or []:
                for g in rule.get("goto", []) or []:
                    if g not in known:
                        errs.append(f"{i}: branch goes to unknown node {g!r}")
            if not n.get("when"):
                errs.append(f"{i}: a branch node needs `when` rules")
        c = n.get("contract")
        if c is not None and (not isinstance(c, dict) or not all(
                isinstance(g, str) and g and not g.startswith("/") and ".." not in g for g in c.get("protect") or [])):
            errs.append(f"{i}: contract.protect must be workspace-relative globs")
        if t == "human" and not str(n.get("question") or "").strip():
            errs.append(f"{i}: a human node needs a question")
        if t == "loop":
            loops += 1
        if t == "subgraph" and not str(n.get("use") or "").strip():
            errs.append(f"{i}: a subgraph node needs `use` (the name of a saved pipeline)")
        if t == "trigger":
            on = n.get("on") or {}
            if not isinstance(on, dict) or not any(k in on for k in TRIGGER_ON):
                errs.append(f"{i}: a trigger needs `on` with one of {', '.join(TRIGGER_ON)}")
            if n.get("needs"):
                errs.append(f"{i}: a trigger can't wait for other nodes")
    if loops > 1:
        errs.append("a pipeline can have at most one loop node for now")
    if not errs and _cycle(ns):
        errs.append("the graph has a cycle")
    return errs


def _cycle(ns: list[dict]) -> bool:
    deps = {n["id"]: set(n.get("needs") or []) for n in ns}
    seen: set[str] = set()
    while deps:
        ready = [k for k, v in deps.items() if v <= seen]
        if not ready:
            return True
        for k in ready:
            seen.add(k)
            deps.pop(k)
    return False


def order(p: dict) -> list[str]:
    """Node ids in a valid run order (dependencies first, then file order)."""
    deps = {n["id"]: set(n.get("needs") or []) for n in p["nodes"]}
    out: list[str] = []
    while len(out) < len(deps):
        for n in p["nodes"]:
            if n["id"] not in out and deps[n["id"]] <= set(out):
                out.append(n["id"])
                break
    return out


def from_v2(request: str) -> dict:
    """An existing arx.toml task opens as a one-loop pipeline."""
    return {"task": request, "nodes": [{
        "id": "loop", "type": "loop", "title": "autoresearch loop", "task": request or "improve the champion",
        "tier": "standard", "effort": "", "why": "a v2 task: the ratchet loop is the whole pipeline"}]}


# ------------------------------------------------------------------ patches (the lead and the editor)
def apply_patch(p: dict, ops: list[dict], status: dict[str, str] | None = None) -> tuple[dict, list[str]]:
    """Apply graph edits. Returns (new pipeline, problems). Nodes that already ran or are
    running can't be rewritten or removed; pinned nodes can't be removed. Nothing is applied
    if any op is refused or the result is invalid."""
    status = status or {}
    q = copy.deepcopy(p)
    probs: list[str] = []
    for op in ops or []:
        kind, nid = op.get("op"), op.get("id") or (op.get("node") or {}).get("id")
        cur = nodes(q)
        started = status.get(nid, "pending") not in ("pending",)
        if kind == "add":
            node = dict(op.get("node") or {})
            if node.get("id") in cur:
                probs.append(f"add: {node.get('id')} already exists")
                continue
            q["nodes"].append(node)
        elif kind == "update":
            if nid not in cur:
                probs.append(f"update: no node {nid}")
            elif started:
                probs.append(f"update: {nid} already {status[nid]}; add a new node instead")
            else:
                cur[nid].update({k: v for k, v in (op.get("set") or {}).items() if k != "id"})
        elif kind == "remove":
            if nid not in cur:
                probs.append(f"remove: no node {nid}")
            elif started:
                probs.append(f"remove: {nid} already {status[nid]}")
            elif cur[nid].get("pinned"):
                probs.append(f"remove: {nid} is pinned by you")
            else:
                q["nodes"] = [n for n in q["nodes"] if n["id"] != nid]
                for n in q["nodes"]:
                    n["needs"] = [d for d in n.get("needs") or [] if d != nid]
        else:
            probs.append(f"unknown op {kind!r}")
    if probs:
        return p, probs
    from . import library
    q, errs = library.expand(q)
    errs = errs + validate(q)
    return (p, errs) if errs else (q, [])


def summary(p: dict, status: dict[str, str] | None = None, costs: dict[str, float] | None = None) -> str:
    """Plain-text table of the graph, for the lead's digests and the CLI."""
    status, costs = status or {}, costs or {}
    rows = []
    for n in p.get("nodes", []):
        te = n.get("tier", "") + (f" · {n['effort']}" if n.get("effort") else "")
        dep = ",".join(n.get("needs") or []) or "-"
        c = f"${costs[n['id']]:.2f}" if n["id"] in costs else ""
        rows.append(f"{n['id']:<14} {n['type']:<7} {status.get(n['id'], 'pending'):<8} {te:<16} needs {dep:<18} "
                    f"{c:<7} {n.get('title', '')}")
    return "\n".join(rows)


def schema() -> dict:
    """JSON schema for a drafted pipeline (the input agent answers with this)."""
    node = {"type": "object", "properties": {
        "id": {"type": "string"}, "type": {"type": "string", "enum": list(NODE_TYPES)},
        "title": {"type": "string"}, "task": {"type": "string"},
        "tier": {"type": "string", "enum": list(TIERS)}, "effort": {"type": "string", "enum": list(EFFORTS)},
        "why": {"type": "string"}, "needs": {"type": "array", "items": {"type": "string"}},
        "outputs": {"type": "array", "items": {"type": "string"}},
        "done": {"type": "object", "properties": {"command": {"type": "string"},
                                                   "files": {"type": "array", "items": {"type": "string"}}}},
        "jobs": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"}, "task": {"type": "string"},
            "outputs": {"type": "array", "items": {"type": "string"}}}, "required": ["task"]}},
        "need": {"type": "integer"}, "generations": {"type": "integer"}, "patience": {"type": "integer"},
        "when": {"type": "array", "items": {"type": "object", "properties": {
            "command": {"type": "string"}, "file": {"type": "string"}, "else": {"type": "boolean"},
            "goto": {"type": "array", "items": {"type": "string"}}}}},
        "question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}},
        "default": {"type": "string"}, "timeout_min": {"type": "number"}, "budget_usd": {"type": "number"},
        "use": {"type": "string"},
        "contract": {"type": "object", "properties": {
            "criteria": {"type": "array", "items": {"type": "string"}},
            "protect": {"type": "array", "items": {"type": "string"}},
            "verify": {"type": "string", "enum": ["off", "final", "auto", "always"]},
            "stakes": {"type": "integer"}}},
        "on": {"type": "object", "properties": {"file": {"type": "string"}, "every_min": {"type": "number"},
                                                "failure": {"type": "boolean"}, "message": {"type": "string"}}}},
        "required": ["id", "type", "title", "why"]}
    return {"type": "object", "properties": {
        "summary": {"type": "string"},
        "questions": {"type": "array", "items": {"type": "string"}},
        "intent": INTENT_SCHEMA,
        "nodes": {"type": "array", "items": node}}, "required": ["summary", "nodes"]}


_STRS = {"type": "array", "items": {"type": "string"}}
INTENT_SCHEMA = {"type": "object", "properties": {
    "goal": {"type": "string"}, "success": _STRS, "non_goals": _STRS, "invariants": _STRS,
    "audience": {"type": "object", "properties": {k: {"type": "string"} for k in ("reader", "knows", "decision", "format")}}}}


def layers(p: dict) -> dict[str, int]:
    """Depth of each node (0 = needs nothing), for drawing the graph in columns."""
    deps = {n["id"]: [d for d in n.get("needs") or []] for n in p.get("nodes", [])}
    out: dict[str, int] = {}

    def depth(i: str, seen: frozenset = frozenset()) -> int:
        if i in out:
            return out[i]
        if i in seen:   # cycle: validate() reports it; draw it flat
            return 0
        out[i] = 1 + max((depth(d, seen | {i}) for d in deps.get(i, []) if d in deps), default=-1)
        return out[i]
    for i in deps:
        depth(i)
    return out


def mermaid(p: dict, status: dict[str, str] | None = None) -> str:
    """The graph as a Mermaid flowchart (for docs, a PR, or mermaid.live)."""
    status = status or {}
    shape = {"agent": ('["', '"]'), "fanout": ('[["', '"]]'), "loop": ('(("', '"))'),
             "branch": ('{"', '"}'), "human": ('[/"', '"/]'), "trigger": ('>"', '"]'),
             "subgraph": ('[["', '"]]')}
    lines = ["flowchart TD"]
    for n in p.get("nodes", []):
        a, b = shape.get(n.get("type"), ('["', '"]'))
        label = f"{n['id']}: {n.get('title', '')}".replace('"', "'")
        tier = n.get("tier", "") + (f" · {n['effort']}" if n.get("effort") else "")
        st = status.get(n["id"], "")
        lines.append(f"  {n['id'].replace('-', '_')}{a}{label}<br/><small>{n.get('type')} · {tier}"
                     f"{' · ' + st if st else ''}</small>{b}")
    for n in p.get("nodes", []):
        for d in n.get("needs") or []:
            lines.append(f"  {d.replace('-', '_')} --> {n['id'].replace('-', '_')}")
        if n.get("type") == "branch":
            for rule in n.get("when") or []:
                for g in rule.get("goto") or []:
                    lines.append(f"  {n['id'].replace('-', '_')} -.-> {g.replace('-', '_')}")
    return "\n".join(lines) + "\n"


def new_id(p: dict, text: str) -> str:
    """A fresh node id from a few words of its task."""
    words = re.findall(r"[a-z0-9]+", text.lower())[:3] or ["node"]
    base = "-".join(words)[:30]
    taken = set(nodes(p))
    i, cand = 2, base
    while cand in taken:
        cand, i = f"{base}-{i}", i + 1
    return cand
