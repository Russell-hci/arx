"""arx 2.0 metacognition: deterministic triggers, an escalation ladder, protection, an independent
verifier and prediction/calibration records. Detectors decide in the daemon (pure, replayable);
hooks (hook.py) only deliver and enforce. Files live under <state>/metacog/."""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path

OFF = {"detect": False, "hooks": "off", "stop_gate": False, "protect": False, "verify": "off",
       "stakes": "off", "snapshots": False, "predict": "off", "ledger": "off", "reground": False, "lessons": "off"}


def conf(cfg: dict) -> dict:
    m = dict(cfg.get("metacog") or {})
    return {**m, **OFF} if not m.get("enabled", True) else m


def mdir(state_dir: Path | str) -> Path:
    return Path(state_dir) / "metacog"


def append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(rec, default=str) + "\n")


def read(path: Path) -> list[dict]:
    out = []
    try:
        for ln in path.read_text().splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass
    return out


def note(state_dir: Path | str, agent: str, text: str) -> None:
    """Queue a factual note for an agent; the PostToolUse hook delivers it after its next tool call."""
    append(mdir(state_dir) / "inbox" / f"{agent}.jsonl", {"t": time.time(), "text": text})


def incident(state, kind: str, agent: str, detail: str, **evidence) -> None:
    """Record something worth an after-action review (L3+ escalation, verifier fail, protection block)."""
    d = mdir(state.dir) / "incidents"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"t": time.time(), "kind": kind, "agent": agent, "detail": detail, **evidence}
    (d / f"{int(time.time() * 1000)}-{agent}-{kind}.json").write_text(json.dumps(rec, indent=1, default=str))
    state.emit("mc_incident", agent=agent, trigger=kind, detail=detail[:300])
