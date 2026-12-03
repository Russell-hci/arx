"""The lead: one Claude Code session that owns a task from the first prompt to the end.

It drafts the pipeline (as the input agent), then sleeps. The runner wakes it on events (a
node finished or failed, a loop stopped, a budget threshold, a message from you) with a short
digest, resuming the same session so its cache prefix stays warm. It never edits files: it
reads with Read/Grep/Glob and answers through structured output, which the harness checks
and applies (graph patches, stopping a node, a question for you, finishing the task).
"""
from __future__ import annotations

import json
from pathlib import Path

from . import gitops, library, pipeline, presets, providers
from .agents import run_agent
from .config import Task
from .metacog import guard
from .state import State

DIAL_RULE = {
    "frugal": "keep cost low. Prefer light and standard tiers; strong only for the lead and a retry.",
    "balanced": "balance cost and quality. Standard for most nodes, strong for design and planning.",
    "thorough": "quality first within reason. Strong for design and research, standard for building.",
    "max": "best result. Strong is fine anywhere; top for the hardest design step.",
}
LEAD_TOOLS = ["--tools", "Read,Grep,Glob"]

WAKE_SCHEMA = {"type": "object", "properties": {
    "note": {"type": "string"},
    "actions": {"type": "array", "items": {"type": "object", "properties": {
        "op": {"type": "string", "enum": ["patch", "stop_node", "ask_human", "finish", "none"]},
        "ops": {"type": "array", "items": {"type": "object"}},
        "id": {"type": "string"}, "question": {"type": "string"}, "why": {"type": "string"}},
        "required": ["op"]}}},
    "required": ["note", "actions"]}

WAKE = """[arx] {event}

Graph now (id, type, status, tier · effort, needs, spend, title):
{graph}

{details}
Spend so far: {spent}. Budget: {budget}.

Decide what to do. Usually nothing ("none"): the graph runs by itself. Act when the plan
should change: a node failed in a way a retry won't fix, results show a later node is
pointless or a new one is needed, or a loop's gains have flattened (stop it). Patch ops:
{{"op":"add","node":{{...}}}}, {{"op":"update","id":"x","set":{{...}}}}, {{"op":"remove","id":"x"}}
(nodes that already ran can't change; add a new node instead). Use "finish" with a reason
when the request is met. Keep the note to one or two sentences."""


def _dial(task: Task) -> str:
    return presets.normalize(task.cfg["loop"].get("profile"))


def budget_text(task: Task, prov: providers.Provider) -> str:
    d = _dial(task)
    if prov.id == providers.DEFAULT:
        pts = pipeline.BUDGET_POINTS.get(d, 0)
        return f"{pts} points of your 5-hour window" if pts else "no cap (Max)"
    usd = pipeline.BUDGET_USD.get(d, 0.0)
    return f"${usd:.2f}" if usd else "no cap (Max)"


def suite_text(prov: providers.Provider) -> str:
    rows = []
    for tier, alias in pipeline.TIERS.items():
        m, e = providers.resolve(prov, alias, "")
        rows.append(f"  {tier:<8} -> {m}" + (f" (effort {e})" if e else ""))
    return "\n".join(rows)


def draft(task: Task, state: State, request: str, overrides: dict | None = None) -> tuple[dict | None, str]:
    """Run the input agent. Returns (pipeline or None, error). The lead's session id is kept
    in state["lead_session"] for later wakes."""
    from .orchestrator import prompt
    prov = providers.for_state(state.dir)
    manifest = gitops.git(task.root, "ls-files", check=False) or ""
    manifest = "\n".join("  " + x for x in manifest.splitlines()[:200]) or "  (empty)"
    d = _dial(task)
    msg = prompt("lead", REQUEST=request, ROOT=task.root, MANIFEST=manifest, DIAL=d.title(),
                 DIAL_RULE=DIAL_RULE.get(d, DIAL_RULE["balanced"]), SERVICE=prov.label,
                 SUITE=suite_text(prov), BUDGET=budget_text(task, prov), SAVED=library.prompt_text(request))
    session, err = None, ""
    for attempt in range(3):
        res = run_agent(task, state, "lead", f"lead-{attempt + 1}", msg, task.root, resume=session,
                        title="draft the pipeline", overrides=overrides,
                        extra_args=LEAD_TOOLS + ["--json-schema", json.dumps(pipeline.schema())])
        session = res.session_id or session
        p = res.report if isinstance(res.report, dict) else None
        if not p:
            err = res.error or "the lead returned no pipeline"
            if not session:
                break
            msg = "[arx] Your answer had no pipeline. Answer again through the structured output."
            continue
        p = {"task": request, "summary": p.get("summary", ""), "questions": p.get("questions") or [],
             "nodes": p.get("nodes") or []}
        errs = pipeline.validate(p)
        if not errs:
            state["lead_session"] = session
            if not guard.load(state.dir):          # the intent card the user reviews with the draft
                guard.save(state.dir, guard.draft(request, res.report.get("intent")))
            return clamp(p, d), ""
        err = "; ".join(errs)
        msg = f"[arx] The pipeline is invalid: {err}. Fix it and answer again."
    state["lead_session"] = session
    return None, err


def clamp(p: dict, dial: str) -> dict:
    """Hold every node at or under the dial's tier ceiling (the lead may escalate later)."""
    top = pipeline.TIER_ORDER.index(pipeline.TIER_CEILING.get(dial, "strong"))
    for n in p["nodes"]:
        t = n.get("tier") or "standard"
        if t in pipeline.TIER_ORDER and pipeline.TIER_ORDER.index(t) > top:
            n["tier"] = pipeline.TIER_ORDER[top]
            n["why"] = (n.get("why", "") + f" (held to {n['tier']} by the {dial} dial)").strip()
    return p


def clamp_new(q: dict, before: dict, dial: str) -> dict:
    """Nodes the lead added or changed may go one tier above the dial's ceiling (an
    escalation); no higher."""
    old = pipeline.nodes(before)
    cap = min(len(pipeline.TIER_ORDER) - 1,
              pipeline.TIER_ORDER.index(pipeline.TIER_CEILING.get(dial, "strong")) + 1)
    for n in q["nodes"]:
        if old.get(n["id"]) == n:
            continue
        t = n.get("tier") or "standard"
        if t in pipeline.TIER_ORDER and pipeline.TIER_ORDER.index(t) > cap:
            n["tier"] = pipeline.TIER_ORDER[cap]
    return q


def wake(task: Task, state: State, event: str, details: str, status: dict, costs: dict,
         spent: str, overrides: dict | None = None) -> dict:
    """Wake the lead with a digest. Returns its decision ({"note", "actions"}); on any failure
    returns a no-op so the pipeline keeps running."""
    p = pipeline.load(state.dir) or {"nodes": []}
    prov = providers.for_state(state.dir)
    msg = WAKE.format(event=event, graph=pipeline.summary(p, status, costs), details=details.strip(),
                      spent=spent, budget=budget_text(task, prov))
    n = int(state["lead_wakes"] or 0) + 1
    state["lead_wakes"] = n
    res = run_agent(task, state, "lead", f"lead-w{n}", msg, task.root, resume=state["lead_session"],
                    title=f"lead: {event[:60]}", overrides=overrides,
                    extra_args=LEAD_TOOLS + ["--json-schema", json.dumps(WAKE_SCHEMA)])
    if res.session_id:
        state["lead_session"] = res.session_id
    out = res.report if isinstance(res.report, dict) else None
    if not out:
        return {"note": f"(lead gave no answer: {res.error or 'empty'})", "actions": []}
    state.emit("lead", text=str(out.get("note", ""))[:300])
    return out


def read_outputs(root: Path, node: dict, limit: int = 600) -> str:
    """The start of each output file, for a digest."""
    parts = []
    for rel in (node.get("outputs") or [])[:4]:
        p = root / rel
        if p.is_file():
            try:
                t = p.read_text(errors="replace")
            except OSError:
                continue
            parts.append(f"--- {rel} ({len(t)} chars) ---\n{t[:limit]}")
        else:
            parts.append(f"--- {rel}: missing ---")
    return "\n".join(parts)


REVISE = """[arx] The user wants a change to the draft pipeline:
{msg}

The draft as it stands now (the user may have edited it by hand; keep their edits unless the
message says otherwise):
{draft}

Answer with the whole revised pipeline through the structured output (same shape as before),
with a one-sentence `summary` of what changed."""


def revise(task: Task, state: State, msg: str, overrides: dict | None = None) -> tuple[dict | None, str]:
    """Chat edit of a draft: the lead rewrites the pipeline from the user's message. Returns
    (pipeline or None, error or the lead's summary of the change)."""
    cur = pipeline.load(state.dir) or {"nodes": []}
    body = REVISE.format(msg=msg.strip(), draft=json.dumps({"nodes": cur["nodes"]}, indent=1, ensure_ascii=False))
    n = int(state["lead_edits"] or 0) + 1
    state["lead_edits"] = n
    res = run_agent(task, state, "lead", f"lead-e{n}", body, task.root, resume=state["lead_session"],
                    title="revise the pipeline", overrides=overrides,
                    extra_args=LEAD_TOOLS + ["--json-schema", json.dumps(pipeline.schema())])
    if res.session_id:
        state["lead_session"] = res.session_id
    out = res.report if isinstance(res.report, dict) else None
    if not out:
        return None, res.error or "the lead gave no pipeline"
    p = {**{k: cur[k] for k in ("task", "questions") if k in cur}, "summary": out.get("summary", ""),
         "nodes": out.get("nodes") or []}
    errs = pipeline.validate(p)
    if errs:
        return None, "; ".join(errs)
    return clamp(p, _dial(task)), out.get("summary", "")


EST_USD = {"light": 0.05, "standard": 0.4, "strong": 1.2, "top": 2.5}
EFFORT_X = {"": 1.0, "low": 0.7, "medium": 1.0, "high": 1.6, "xhigh": 2.2}


def estimate(n: dict) -> float:
    """Rough API-equivalent dollars for a node, for the editor's header (not a quote)."""
    base = EST_USD.get(n.get("tier") or "standard", 0.4) * EFFORT_X.get(n.get("effort", ""), 1.0)
    t = n.get("type")
    if t == "fanout":
        return base * max(1, len(n.get("jobs") or []))
    if t == "loop":
        return base * 6 * max(1, int(n.get("generations") or 4))
    if t in ("branch", "human", "trigger"):
        return 0.0
    if t == "subgraph":
        return base * 3
    return base
