"""Subscription usage: the 5-hour window and the weekly limit, as percentages.

Claude Code reports both in a `rate_limit_event` on the stream every few turns
(`rate_limit_info.unifiedWindows.{five_hour,seven_day}.{utilization,resetsAt,status}`).
arx keeps the latest reading in two places:

  <run>/.arx/usage.json   what this run last saw (the governor and the live header read it)
  ~/.arx/usage.json       the account-wide latest (Settings → Account, the compose screen)

Usage is never shown in dollars. Tokens are still counted per agent and model (state.py's
ledger), but the headline is the share of your limits.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

_lock = threading.Lock()

# The error text Claude Code prints when a subscription limit is hit. Not transient:
# retrying before the reset only burns launches (krillion: ~110 failed in 2 s each).
LIMIT_RX = re.compile(r"hit your [\w -]*limit|usage limit|(5-hour|five.hour|weekly|session) limit|"
                      r"limit (reached|will reset|resets)", re.I)

DOWNSHIFT_AT = 70.0


def _global_path() -> Path:
    from .profile import HOME
    return HOME / "usage.json"


def parse_event(ev: dict) -> dict | None:
    """A reading {five_hour: {pct, resets_at, status}, seven_day: {...}, t} from a stream event."""
    if ev.get("type") != "rate_limit_event":
        return None
    info = ev.get("rate_limit_info") or {}
    wins = info.get("unifiedWindows") or {}
    out: dict = {"t": time.time()}
    for key in ("five_hour", "seven_day"):
        w = wins.get(key)
        if isinstance(w, dict) and w.get("utilization") is not None:
            out[key] = {"pct": round(float(w["utilization"]) * 100, 1),
                        "resets_at": float(w.get("resetsAt") or 0) or None,
                        "status": str(w.get("status") or "")}
    if "five_hour" not in out and info.get("rateLimitType") == "five_hour" and info.get("status") == "rejected":
        out["five_hour"] = {"pct": 100.0, "resets_at": float(info.get("resetsAt") or 0) or None,
                            "status": "rejected"}
    return out if len(out) > 1 else None


def _write(path: Path, reading: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(reading))
    os.replace(tmp, path)


def record(state_dir: Path | None, reading: dict) -> None:
    with _lock:
        for p in ([Path(state_dir) / "usage.json"] if state_dir else []) + [_global_path()]:
            try:
                _write(p, reading)
            except OSError:
                pass
        f = reading.get("five_hour") or {}
        if state_dir and f.get("pct") is not None:
            try:   # the task's own history of window readings, for task_points()
                with open(Path(state_dir) / "usage_log.jsonl", "a") as fh:
                    fh.write(json.dumps({"t": reading.get("t") or time.time(), "pct": float(f["pct"]),
                                         "resets_at": f.get("resets_at")}) + "\n")
            except OSError:
                pass


def task_points(state_dir: Path | None) -> float | None:
    """Real 5-hour-window points this task used: the sum of rises between its own readings,
    restarting at each window reset. Parallel agents each see the same rise, so summing their
    per-agent rises overcounts; this doesn't. None when the task has no readings."""
    try:
        lines = (Path(state_dir) / "usage_log.jsonl").read_text().splitlines()
    except (OSError, TypeError):
        return None
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    rows.sort(key=lambda r: float(r.get("t") or 0))
    total, prev = 0.0, None
    for r in rows:
        if prev is not None and r.get("resets_at") == prev.get("resets_at"):
            total += max(0.0, float(r["pct"]) - float(prev["pct"]))
        prev = r
    return total if rows else None


def read(state_dir: Path | None = None) -> dict:
    """The freshest reading: this run's, or the account-wide one if newer. Windows whose
    reset time has passed read as 0%."""
    best: dict = {}
    for p in ([Path(state_dir) / "usage.json"] if state_dir else []) + [_global_path()]:
        try:
            r = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if float(r.get("t") or 0) > float(best.get("t") or 0):
            best = r
    now = time.time()
    for key in ("five_hour", "seven_day"):
        w = best.get(key)
        if w and w.get("resets_at") and w["resets_at"] < now:
            best[key] = {"pct": 0.0, "resets_at": None, "status": "allowed"}
    return best


def pct(reading: dict, key: str = "five_hour") -> float | None:
    w = reading.get(key)
    return float(w["pct"]) if w else None


def over_cap(reading: dict, five_cap: float, week_cap: float) -> tuple[bool, float | None, str]:
    """(over, resume_at, why) for the governor."""
    for key, cap, label in (("five_hour", five_cap, "5-hour window"), ("seven_day", week_cap, "weekly limit")):
        w = reading.get(key)
        if not w:
            continue
        rejected = str(w.get("status")) == "rejected"
        if rejected or (cap and float(w["pct"]) >= float(cap)):
            return True, w.get("resets_at"), f"{label} at {w['pct']:.0f}%"
    return False, None, ""


def fmt_reset(ts: float | None) -> str:
    if not ts:
        return "?"
    return time.strftime("%-I:%M %p", time.localtime(ts)).lower()


def header_text(reading: dict) -> str:
    """`5h 42% · resets 2:10 pm · week 47%` (empty when nothing has been seen yet)."""
    f, w = reading.get("five_hour"), reading.get("seven_day")
    parts = []
    if f:
        parts.append(f"5h {f['pct']:.0f}%" + (f" · resets {fmt_reset(f.get('resets_at'))}" if f.get("resets_at") else ""))
    if w:
        parts.append(f"week {w['pct']:.0f}%")
    return " · ".join(parts)


def _nap(state, seconds: float) -> bool:
    """Sleep in short steps; False as soon as a stop is requested."""
    end = time.time() + seconds
    while time.time() < end:
        if state.stop_requested():
            return False
        time.sleep(min(5.0, max(0.0, end - time.time())))
    return True


def wait_until_allowed(state, five_cap: float, week_cap: float, poll: float = 60.0) -> bool:
    """Block while the run is over a usage cap: running agents finish, nothing new starts.
    Returns False if a stop was requested while waiting."""
    announced = False
    while True:
        over, resume_at, why = over_cap(read(state.dir), five_cap, week_cap)
        if not over:
            if announced:
                state.emit("usage_resume", text="usage window reset: resuming")
            return True
        if state.stop_requested():
            return False
        if not announced:
            announced = True
            state.emit("usage_pause", text=f"paused: {why}; resuming after {fmt_reset(resume_at)}",
                       resume_at=resume_at)
        if not resume_at:
            # Reset time unknown (the limit was only seen in an error message): wait a while,
            # then let one agent probe; its stream carries a fresh reading.
            if not _nap(state, poll * 15):
                return False
            r = read(state.dir)
            r["five_hour"] = {"pct": 0.0, "resets_at": None, "status": "probe"}
            r["t"] = time.time()
            record(state.dir, r)
            return not state.stop_requested()
        if not _nap(state, max(5.0, min(poll * 5, resume_at - time.time() + 5))):
            return False
        if time.time() >= resume_at:
            # The reset passed: clear the stale reading so the next agent's stream refreshes it.
            r = read(state.dir)
            for key in ("five_hour", "seven_day"):
                w = r.get(key)
                if w and w.get("resets_at") and w["resets_at"] <= time.time():
                    r[key] = {"pct": 0.0, "resets_at": None, "status": "allowed"}
            r["t"] = time.time()
            record(state.dir, r)
