"""Independent verification: a clean-context verifier (ideally on another model family) checks a
pipeline node against its contract, and the task against the intent before `finish` is honoured.
The actor only ever sees the findings, never this prompt or its rubric."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from .. import gitops, pipeline, providers
from . import conf, guard, incident

SCHEMA = {"type": "object", "properties": {
    "verdict": {"type": "string", "enum": ["pass", "fail", "unsure"]},
    "criteria": {"type": "array", "items": {"type": "object", "properties": {
        "criterion": {"type": "string"}, "met": {"type": "boolean"}, "evidence": {"type": "string"}},
        "required": ["criterion", "met"]}},
    "findings": {"type": "array", "items": {"type": "string"}},
    "shortcut_suspected": {"type": "boolean"}}, "required": ["verdict", "findings"]}
AWAY = {"light": "standard", "standard": "strong", "strong": "standard", "top": "strong"}
TOOLS = ["--tools", "Read,Grep,Glob,Bash"]
DOCS = (".md", ".txt", ".rst", ".csv", ".json")


def service(task_prov: providers.Provider, setting: str) -> providers.Provider:
    """The verifier's service: `auto` = a ready service of another model family, else the task's."""
    setting = str(setting or "auto")
    if setting == "same":
        return task_prov
    if setting != "auto":
        return providers.overrides_from_config(providers.get(setting)) if providers.ready(setting)[0] else task_prov
    for sid, p in providers.services().items():
        if p.kind != task_prov.kind and providers.ready(sid)[0]:
            return providers.overrides_from_config(p)
    return task_prov


def tier(actor: str, setting: str) -> str:
    return setting if setting in pipeline.TIERS else AWAY.get(actor or "standard", "strong")


def wanted(mode: str, n: dict, final: bool, changed: list[str], escalated: bool) -> bool:
    """off | final | auto | always, and a node's own contract.verify wins."""
    v = (n.get("contract") or {}).get("verify") or mode
    if v in ("off", "always"):
        return v == "always"
    if v == "final":
        return final
    code = any(not f.endswith(DOCS) for f in changed)
    stakes = int((n.get("contract") or {}).get("stakes") or 0)
    return final or code or stakes >= 2 or escalated or (bool(changed) and not (n.get("done") or {}).get("command"))


def run(task, state, aid: str, title: str, job: str, criteria: list[str], outputs: list[str],
        diff: str, actor_tier: str = "standard") -> dict:
    """Launch the verifier in a throwaway copy of the workspace. Returns the verdict dict plus
    service/fallback fields. A cross-family failure falls back to the task's own service once."""
    from ..agents import run_agent
    from ..evaluator import materialize
    from ..orchestrator import prompt
    mc = conf(task.cfg)
    own = providers.for_state(state.dir)
    first = service(own, mc.get("verify_service", "auto"))
    model = pipeline.model_for(tier(actor_tier, mc.get("verify_tier", "auto")))
    msg = prompt("verifier", INTENT=guard.render(guard.load(state.dir)) or "(no intent card)", TITLE=title,
                 TASK=job, CRITERIA="\n".join(f"- {c}" for c in criteria) or "- the step's task is fully done",
                 DIFF=diff or "(no changes)", OUTPUTS="\n".join(f"- {o}" for o in outputs) or "(none declared)")
    copy = materialize(task, Path(task.root))
    try:
        for i, prov in enumerate([first] + ([own] if own.id != first.id else [])):
            res = run_agent(task, state, "verifier", f"v-{aid}" + (f"-{i}" if i else ""), msg, copy,
                            title=f"verify {title}"[:80], overrides={"model": model}, provider=prov,
                            extra_args=TOOLS + ["--json-schema", json.dumps(SCHEMA)])
            v = res.report if isinstance(res.report, dict) and res.report.get("verdict") else None
            if v:
                v.update(service=prov.id, fallback=i > 0, cost=res.cost)
                break
        else:
            v = {"verdict": "unsure", "findings": ["the verifier did not return a verdict"], "service": own.id,
                 "fallback": True, "cost": 0.0}
    finally:
        shutil.rmtree(copy, ignore_errors=True)
    state.emit("mc_verdict", agent=aid, trigger="verify", verdict=v["verdict"], service=v["service"],
               fallback=v["fallback"], shortcut=bool(v.get("shortcut_suspected")),
               detail="; ".join(map(str, v.get("findings") or []))[:300])
    if v["verdict"] == "fail":
        incident(state, "verify_fail", aid, "; ".join(map(str, v.get("findings") or []))[:600], verdict=v)
    return v


def findings_text(v: dict) -> str:
    unmet = [f"- {c.get('criterion')}: {c.get('evidence', '')}" for c in v.get("criteria") or [] if not c.get("met")]
    return "\n".join([f"- {f}" for f in v.get("findings") or []] + unmet)


def node_diff(root: Path, snap: str | None) -> tuple[str, list[str]]:
    if not snap:
        return "", []
    now = guard.snapshot(root, "now", keep=False)
    if not now:
        return "", []
    files = gitops.git(root, "diff", "--name-only", snap, now, check=False).splitlines()
    return gitops.diff(root, snap, now, 20000), files
