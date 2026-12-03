"""`arx metacog report|replay|label`, `arx note`: telemetry that tells you whether each component
earns its place without running benchmarks, and the agents' structured notes."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from pathlib import Path

from . import append, mdir, read
from .detect import Window, finish_step, key_of, make_step, run_all
from .hook import WRITE_TOOLS, write_targets

ROLE_RX = [(re.compile(r"^g\d+-w\d+"), "worker"), (re.compile(r"^n-"), "node"), (re.compile(r"^v-"), "verifier"),
           (re.compile(r"^g\d+-merge"), "merger"), (re.compile(r"^(intake|harden)"), "intake"),
           (re.compile(r"^lead"), "lead"), (re.compile(r"^diag"), "diagnostics")]


def _global() -> Path:
    from ..profile import HOME
    return HOME / "metacog"           # cross-run data (calibration, lessons)


def role_of(agent: str) -> str:
    return next((r for rx, r in ROLE_RX if rx.match(agent)), "other")


# ------------------------------------------------------------------ replay (offline detectors)
def replay(state_dir: Path, max_turns: int = 150) -> list[dict]:
    """Run the detectors over stored transcripts: what would have fired, and where."""
    out = []
    for f in sorted((Path(state_dir) / "agents").glob("*.jsonl")):
        agent = f.stem
        w, pending, n = Window(role=role_of(agent), max_turns=max_turns), {}, 0
        for line in f.read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            msg = ev.get("message") or {}
            if ev.get("type") == "assistant":
                w.turns += 1
                for b in msg.get("content") or []:
                    if b.get("type") == "tool_use":
                        w.talk = 0
                        inp = b.get("input") or {}
                        pending[b.get("id", "")] = make_step(b.get("name", ""), inp, key_of(b.get("name", ""), inp),
                                                             b.get("name") in WRITE_TOOLS or bool(write_targets(b.get("name", ""), inp, ".")))
                    elif b.get("type") == "text" and b.get("text", "").strip():
                        w.talk += 1
            elif ev.get("type") == "user":
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                        s = pending.pop(b["tool_use_id"])
                        c = b.get("content")
                        c = "\n".join(str(x.get("text", "")) for x in c if isinstance(x, dict)) if isinstance(c, list) else c
                        finish_step(w, s, str(c or ""), bool(b.get("is_error")))
                        w.steps = (w.steps + [s])[-40:]
                        n += 1
                        out += [{"agent": agent, "role": w.role, "step": n, "trigger": t, "detail": d}
                                for t, d in run_all(w)]
    # one firing per (agent, trigger, run of consecutive steps)
    seen, dedup = {}, []
    for r in out:
        k = (r["agent"], r["trigger"])
        if seen.get(k, -9) < r["step"] - 1:
            dedup.append(r)
        seen[k] = r["step"]
    return dedup


# ------------------------------------------------------------------ report
def _events(state_dir: Path) -> list[dict]:
    return read(Path(state_dir) / "events.jsonl")


def brier(pairs: list[tuple[float, bool]]) -> float | None:
    return sum((p - float(y)) ** 2 for p, y in pairs) / len(pairs) if pairs else None


def shrinkage(preds: list[dict]) -> float | None:
    """mean(gate delta) / mean(claimed dev delta): 1.0 = honest, 0.3 = dev results shrink 70% at the gate."""
    xs = [(p["claimed"], p["delta"]) for p in preds if p.get("claimed") not in (None, 0) and p.get("delta") is not None]
    if not xs or not sum(c for c, _ in xs):
        return None
    return sum(d for _, d in xs) / sum(c for c, _ in xs)


def report(state_dir: Path) -> dict:
    sd = Path(state_dir)
    ev = _events(sd)
    costs = read(sd / "costs.jsonl")
    by_role: Counter = Counter()
    by_service: Counter = Counter()
    for c in costs:
        if c.get("agent"):
            by_role[c.get("role") or role_of(c["agent"])] += float(c.get("usd") or 0)
            by_service[c.get("service") or "?"] += float(c.get("usd") or 0)
    total = sum(by_role.values())
    trig = Counter((e.get("trigger"), bool(e.get("shadow"))) for e in ev if e.get("kind") == "mc_trigger")
    levels = Counter(e.get("level") for e in ev if e.get("kind") == "mc_intervene")
    verdicts = [e for e in ev if e.get("kind") == "mc_verdict"]
    blocks = read(mdir(sd) / "blocks.jsonl")
    preds = read(mdir(sd) / "predictions.jsonl")
    gate = [p for p in preds if p.get("kind") == "gate"]
    dev = [p for p in preds if p.get("kind") == "dev" and p.get("expect") is not None]
    labels = {(lb["agent"], lb["trigger"], lb["step"]): lb["true"] for lb in read(mdir(sd) / "labels.jsonl")}
    prec = {}
    for (a, t, s), y in labels.items():
        prec.setdefault(t, []).append(y)
    journal = read(sd / "journal.jsonl")
    intent = {}
    try:
        intent = json.loads((sd / "intent.json").read_text())
    except (OSError, ValueError):
        pass
    mc_usd = by_role.get("verifier", 0.0)
    return {
        "usd_by_role": dict(by_role), "usd_by_service": dict(by_service), "usd_total": total,
        "metacog_usd": mc_usd, "metacog_share": mc_usd / total if total else 0.0,
        "compactions": sum(1 for e in ev if e.get("kind") == "agent_compact"),
        "triggers": {f"{t}{' (shadow)' if s else ''}": n for (t, s), n in trig.items()},
        "interventions": {f"L{k}": v for k, v in levels.items()},
        "stop_blocks": sum(int(json.loads(h.read_text()).get("stop_blocks", 0))
                           for h in (mdir(sd) / "hb").glob("*.json")) if (mdir(sd) / "hb").exists() else 0,
        "tool_blocks": dict(Counter(b.get("kind") for b in blocks)),
        "verdicts": dict(Counter(f"{v.get('verdict')} ({v.get('service')}{', fallback' if v.get('fallback') else ''})"
                                 for v in verdicts)),
        "protect_restores": sum(1 for e in ev if e.get("kind") == "mc_block"),
        "incidents": len(list((mdir(sd) / "incidents").glob("*.json"))) if (mdir(sd) / "incidents").exists() else 0,
        "defects": len(read(mdir(sd) / "defects.jsonl")),
        "ignored_changes": sum(len(j.get("ignored_changes") or []) for j in journal),
        "stuck_workers": sum(1 for j in journal if j.get("stuck")),
        "shrinkage": shrinkage(gate),
        "brier_p_gate_win": brier([(p["p_win"], p["won"]) for p in gate if p.get("p_win") is not None]),
        "gate_pairs": len(gate), "dev_predictions": len(dev),
        "label_precision": {t: (sum(ys) / len(ys), len(ys)) for t, ys in prec.items()},
        "intent": intent.get("confirmed_by") or ("none" if not intent else "unconfirmed"),
    }


def calibration() -> dict:
    """Across runs (~/.arx/metacog/calibration.jsonl): Brier, a reliability table and shrinkage per role/model."""
    rows = read(_global() / "calibration.jsonl")
    out = {}
    for key in sorted({(r.get("role", "?"), r.get("model") or "?") for r in rows}):
        rs = [r for r in rows if (r.get("role", "?"), r.get("model") or "?") == key]
        ps = [(float(r["p_win"]), bool(r["won"])) for r in rs if r.get("p_win") is not None]
        bins = {}
        for p, y in ps:
            b = min(4, int(p * 5))
            bins.setdefault(b, []).append((p, y))
        out[f"{key[0]} · {key[1]}"] = {
            "n": len(rs), "brier": brier(ps), "shrinkage": shrinkage(rs),
            "reliability": {f"{b * 20}-{b * 20 + 20}%": (round(sum(y for _, y in v) / len(v), 2), len(v))
                            for b, v in sorted(bins.items())}}
    return out


def archive(state_dir: Path, task_name: str) -> None:
    """Copy this run's gate predictions into the cross-run calibration file (once per run)."""
    sd = Path(state_dir)
    mark = mdir(sd) / ".archived"
    preds = [p for p in read(mdir(sd) / "predictions.jsonl") if p.get("kind") == "gate"]
    done = int(mark.read_text() or 0) if mark.exists() else 0
    for p in preds[done:]:
        append(_global() / "calibration.jsonl", {**p, "task": task_name})
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(str(len(preds)))


# ------------------------------------------------------------------ agent notes
def note(state_dir: Path, agent: str, kind: str, text: str, expect: str = "", next_: str = "") -> str:
    """`arx note checkpoint|defect|belief`: harness-filled records, so the agent writes one line."""
    d = mdir(state_dir)
    rec = {"t": time.time(), "agent": agent, "kind": kind, "text": text}
    if kind == "checkpoint":
        if not (expect and next_):
            return "a checkpoint needs --expect and --next"
        (d / "ckpt" / agent).unlink(missing_ok=True)
        append(d / "ledger.jsonl", {**rec, "expect": expect, "next": next_})
        return "checkpoint recorded; tools are available again"
    if kind == "defect":
        path, _, why = text.partition(" ")
        if not path or not why.strip():
            return "usage: arx note defect <path> \"why it is wrong\""
        append(d / "defects.jsonl", {**rec, "path": path, "why": why.strip(), "status": "open"})
        return f"defect in {path} recorded; the lead (or you, on Thorough/Max) decides on it"
    if kind in ("belief", "hypothesis"):
        append(d / "ledger.jsonl", rec)
        return f"{kind} recorded"
    return "kinds: checkpoint, defect, belief, hypothesis"
