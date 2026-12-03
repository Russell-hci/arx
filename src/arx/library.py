"""Saved pipelines: reuse a graph that worked, whole or as one `subgraph` node.

Each is a JSON file in ~/.arx/library/pipelines/. You save one with `arx task save NAME`; the
retro also saves every pipeline that finished with nothing failed ("auto", kept to the newest
30). The input agent sees the few closest to a new request as starting points, and a node
`{"type": "subgraph", "use": NAME}` expands into that pipeline's nodes when the graph is saved.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import profile

AUTO_KEEP = 30
STRIP = ("pinned",)


def folder() -> Path:
    d = profile.HOME / "library" / "pipelines"
    d.mkdir(parents=True, exist_ok=True)
    return d


def slug(text: str, n: int = 40) -> str:
    s = "-".join(re.findall(r"[a-z0-9]+", str(text).lower()))[:n].strip("-")
    return s or "pipeline"


def save(name: str, p: dict, request: str = "", auto: bool = False, meta: dict | None = None) -> Path:
    nodes = [{k: v for k, v in n.items() if k not in STRIP} for n in p.get("nodes", [])]
    rec = {"name": slug(name), "summary": p.get("summary", ""), "request": request or p.get("task", ""),
           "auto": auto, "saved_at": time.time(), "meta": meta or {}, "nodes": nodes}
    out = folder() / f"{rec['name']}.json"
    out.write_text(json.dumps(rec, indent=2, ensure_ascii=False))
    if auto:
        autos = sorted((f for f in folder().glob("*.json") if _read(f).get("auto")), key=lambda f: f.stat().st_mtime)
        for f in autos[:-AUTO_KEEP]:
            f.unlink(missing_ok=True)
    return out


def _read(f: Path) -> dict:
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return {}


def load(name: str) -> dict | None:
    f = folder() / f"{slug(name)}.json"
    return _read(f) or None if f.exists() else None


def names() -> list[str]:
    return sorted(f.stem for f in folder().glob("*.json"))


def listing() -> list[dict]:
    out = []
    for f in sorted(folder().glob("*.json"), key=lambda f: -f.stat().st_mtime):
        r = _read(f)
        if r.get("nodes"):
            out.append({"name": f.stem, "summary": r.get("summary", ""), "request": r.get("request", ""),
                        "auto": r.get("auto", False), "nodes": len(r["nodes"]), "saved_at": r.get("saved_at", 0),
                        "meta": r.get("meta") or {}})
    return out


def relevant(request: str, k: int = 3) -> list[dict]:
    """The saved pipelines whose request and summary share the most words with this request."""
    words = set(re.findall(r"[a-z0-9]{3,}", request.lower()))
    scored = []
    for r in listing():
        theirs = set(re.findall(r"[a-z0-9]{3,}", (r["request"] + " " + r["summary"]).lower()))
        score = len(words & theirs)
        if score >= 2:
            scored.append((score, r))
    return [r for _, r in sorted(scored, key=lambda x: -x[0])[:k]]


def outline(name: str) -> str:
    """One line per node, for the input agent's prompt."""
    r = load(name) or {}
    return "\n".join(f"    {n['id']} ({n.get('type')}, {n.get('tier', 'standard')}) needs "
                     f"{','.join(n.get('needs') or []) or '-'}: {n.get('title', '')}" for n in r.get("nodes", []))


def prompt_text(request: str) -> str:
    rs = relevant(request)
    if not rs:
        return "(none close to this request)"
    parts = []
    for r in rs:
        ok = r["meta"].get("spent", "")
        parts.append(f"- {r['name']}: {r['summary'] or r['request'][:120]}" + (f" (cost {ok})" if ok else "")
                     + "\n" + outline(r["name"]))
    return "\n".join(parts)


# ------------------------------------------------------------------ subgraph nodes
def expand(p: dict) -> tuple[dict, list[str]]:
    """Replace every subgraph node with its saved pipeline's nodes (ids prefixed with the node's
    id). Its first nodes take the subgraph node's needs; nodes that needed it wait for its last
    nodes. Returns (pipeline, problems)."""
    if not any(n.get("type") == "subgraph" for n in p.get("nodes", [])):
        return p, []
    out, probs, ends = [], [], {}
    for n in p["nodes"]:
        if n.get("type") != "subgraph":
            out.append(n)
            continue
        tpl = load(n.get("use", ""))
        if not tpl:
            probs.append(f"{n['id']}: no saved pipeline {n.get('use')!r} (see `arx task templates`)")
            continue
        pre = n["id"]
        ren = {m["id"]: f"{pre}-{m['id']}"[:40] for m in tpl["nodes"]}
        inner = []
        for m in tpl["nodes"]:
            m = json.loads(json.dumps(m))
            m["id"] = ren[m["id"]]
            m["needs"] = [ren[d] for d in m.get("needs") or [] if d in ren] or list(n.get("needs") or [])
            for rule in m.get("when") or []:
                rule["goto"] = [ren.get(g, g) for g in rule.get("goto") or []]
            m["title"] = f"{n.get('title') or tpl.get('name')}: {m.get('title', '')}"
            m["why"] = (m.get("why", "") + f" (from saved pipeline {tpl.get('name')})").strip()
            inner.append(m)
        used = {d for m in inner for d in m["needs"]}
        ends[pre] = [m["id"] for m in inner if m["id"] not in used] or [inner[-1]["id"]]
        out.extend(inner)
    for m in out:
        m["needs"] = [x for d in m.get("needs") or [] for x in ends.get(d, [d])]
    return dict(p, nodes=out), probs


# ------------------------------------------------------------------ retro
def retro(state_dir: Path, p: dict, why: str, status: dict, request: str, spent: str = "") -> Path | None:
    """Keep a pipeline that worked: it finished, nothing failed, it had at least two nodes, and its
    outputs did not fail the acceptance check."""
    if not (why.startswith("finished") or why == "all nodes finished"):
        return None
    try:
        if json.loads((Path(state_dir) / "state.json").read_text()).get("acceptance") == "failed":
            return None
    except (OSError, ValueError):
        pass
    work = [n for n in p.get("nodes", []) if n.get("type") != "trigger"]
    if len(work) < 2 or any(status.get(n["id"]) in ("failed", "stopped") for n in work):
        return None
    if not any(status.get(n["id"]) == "done" for n in work):
        return None
    return save(f"auto-{slug(request, 32)}", p, request, auto=True,
                meta={"spent": spent, "from": str(Path(state_dir).parent)})
