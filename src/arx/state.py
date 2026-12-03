"""Durable run state: state.json, journal.jsonl, events.jsonl, steering files.

Everything the loop knows lives on disk so a run can crash, be killed, or be
watched from another terminal and resume exactly where it left off.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

_lock = threading.RLock()
TOKEN_KEYS = ("input", "cache_read", "cache_write", "output")


class State:
    def __init__(self, state_dir: Path):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        for sub in ("runs", "agents", "worktrees", "tmp"):
            (self.dir / sub).mkdir(exist_ok=True)
        self.path = self.dir / "state.json"
        self.events_path = self.dir / "events.jsonl"
        self.journal_path = self.dir / "journal.jsonl"
        # Spend is an append-only ledger shared by every process (the daemon AND agent tools such
        # as `arx compare`, which run blind judges in their own process). A per-process counter in
        # state.json lost the other processes' spend whenever the daemon saved its stale copy.
        self.cost_path = self.dir / "costs.jsonl"
        self.data = self._load()

    # ---------------------------------------------------------------- state.json
    def _load(self) -> dict:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                total = self._ledger_total()
                if total is not None:
                    data["cost_usd"] = total
                return data
            except json.JSONDecodeError:
                pass
        return {
            "phase": "new", "generation": 0, "base_commit": None, "champion": None,
            "champion_title": "baseline", "history": [], "cost_usd": 0.0,
            "started_at": None, "stagnation": 0, "promotions": 0, "cum_gain": 0.0,
        }

    def _ledger_total(self) -> float | None:
        try:
            with open(self.cost_path) as f:
                return sum(float(json.loads(l).get("usd") or 0.0) for l in f if l.strip())
        except FileNotFoundError:
            return None
        except (ValueError, OSError):
            return None

    def save(self) -> None:
        with _lock:
            total = self._ledger_total()
            if total is not None:
                self.data["cost_usd"] = total
            tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")  # unique per writer
            tmp.write_text(json.dumps(self.data, indent=2))
            os.replace(tmp, self.path)

    def __getitem__(self, k):
        if k == "cost_usd":
            total = self._ledger_total()
            if total is not None:
                self.data["cost_usd"] = total
        return self.data.get(k)

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def session_delta(self, session: str, usd: float, models: dict | None) -> tuple[float, dict]:
        """Claude Code reports a resumed session's *cumulative* cost and model usage, so each
        result is converted to what this segment added. (v1 summed the cumulative totals and
        over-counted every resumed session: krillion's ledger said $29 for $13 of real use.)"""
        path = self.dir / "sessions.json"
        with _lock:
            try:
                seen = json.loads(path.read_text())
            except (OSError, ValueError):
                seen = {}
            prev = seen.get(session) or {"usd": 0.0, "models": {}}
            d_usd = max(0.0, float(usd or 0.0) - float(prev.get("usd") or 0.0))
            d_models: dict = {}
            for m, u in (models or {}).items():
                pu = (prev.get("models") or {}).get(m) or {}
                d_models[m] = {k: max(0, int(u.get(k) or 0) - int(pu.get(k) or 0)) for k in TOKEN_KEYS}
            if session:
                seen[session] = {"usd": max(float(usd or 0.0), float(prev.get("usd") or 0.0)),
                                 "models": {**(prev.get("models") or {}), **(models or {})}}
                tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(seen))
                os.replace(tmp, path)
        return d_usd, d_models

    def add_usage(self, agent: str, role: str, usd: float, tokens: dict, window_pct: float | None,
                  service: str = "") -> None:
        """Ledger record with tokens by model and the service that ran it (Settings → Account, the bench
        and `arx metacog report` read it)."""
        self.add_cost(usd, agent=agent, role=role, tokens=tokens, window_pct=window_pct, service=service)

    def usage_totals(self) -> dict:
        """{model: {input, cache_read, cache_write, output}}, the task's window share, and each
        agent's part of it ("agents": {id: points}), split by its share of the task's API-priced
        spend, so parallel agents no longer each claim the same window rise."""
        from . import usage
        out: dict = {"models": {}, "window_pct": 0.0, "agents": {}}
        by_agent: dict = {}
        try:
            lines = self.cost_path.read_text().splitlines()
        except OSError:
            return out
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            out["window_pct"] += float(r.get("window_pct") or 0.0)
            if r.get("agent"):
                by_agent[r["agent"]] = by_agent.get(r["agent"], 0.0) + float(r.get("usd") or 0.0)
            for m, u in (r.get("tokens") or {}).items():
                acc = out["models"].setdefault(m, {k: 0 for k in TOKEN_KEYS})
                for k in TOKEN_KEYS:
                    acc[k] += int(u.get(k) or 0)
        real = usage.task_points(self.dir)
        if real is not None:
            out["window_pct"] = real
        spent = sum(by_agent.values())
        if spent > 0:
            out["agents"] = {a: out["window_pct"] * usd / spent for a, usd in by_agent.items()}
        return out

    def add_cost(self, usd: float, **extra) -> None:
        with _lock:
            try:   # first writer seeds the ledger with spend recorded before it existed (old runs)
                fd = os.open(self.cost_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                os.write(fd, (json.dumps({"usd": float(self.data.get("cost_usd") or 0.0), "seed": True}) + "\n").encode())
                os.close(fd)
            except FileExistsError:
                pass
            fd = os.open(self.cost_path, os.O_WRONLY | os.O_APPEND)
            try:   # one small O_APPEND write per record: atomic across processes
                os.write(fd, (json.dumps({"usd": float(usd or 0.0), "t": time.time(), **extra},
                                         default=str) + "\n").encode())
            finally:
                os.close(fd)
        # No save(): readers derive cost_usd from the ledger, and a tool process must not
        # overwrite the daemon's state.json with its stale copy.

    def ask(self, name: str, text: str, timeout_s: float, kind: str = "needs_human") -> str:
        """Ask the user with a deadline: <NAME>_ASK holds the question (TUI banner, Steer chat, phone),
        <NAME>_ANSWER the reply. Returns the answer, or "" on timeout or stop."""
        (self.dir / f"{name}_ANSWER").unlink(missing_ok=True)
        until = time.time() + timeout_s
        self.write_text(f"{name}_ASK", f"{text}\n(auto-continues at {time.strftime('%H:%M', time.localtime(until))})")
        self.emit(kind, text=text[:300], ask=name, deadline=until)
        answer = ""
        try:
            while time.time() < until and not self.stop_requested():
                answer = self.read_text(f"{name}_ANSWER").strip()
                if answer:
                    break
                time.sleep(min(2.0, max(0.05, until - time.time())))
        finally:
            (self.dir / f"{name}_ASK").unlink(missing_ok=True)
        return answer

    # ---------------------------------------------------------------- events
    def emit(self, _event: str, **kw) -> None:
        rec = {**kw, "t": time.time(), "kind": _event}
        with _lock:
            with open(self.events_path, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        if _event in ("needs_human", "phase", "warn"):
            try:
                from . import notify
                notify.on_event(self.dir, _event, rec)
            except Exception:
                pass

    def events(self, since: int = 0) -> tuple[list[dict], int]:
        if not self.events_path.exists():
            return [], since
        with open(self.events_path) as f:
            f.seek(since)
            data = f.read()
            pos = f.tell()
        out = []
        for line in data.splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        return out, pos

    # ---------------------------------------------------------------- journal
    def journal_add(self, entry: dict) -> None:
        with _lock:
            with open(self.journal_path, "a") as f:
                f.write(json.dumps(entry, default=str) + "\n")

    def journal(self) -> list[dict]:
        if not self.journal_path.exists():
            return []
        out = []
        for line in self.journal_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        return out

    # ---------------------------------------------------------------- operator files
    def read_text(self, name: str) -> str:
        p = self.dir / name
        return p.read_text() if p.exists() else ""

    def write_text(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text)

    def steer(self, msg: str) -> None:
        """Queue a steer note. The next generation's planner/lead and workers receive every
        note not yet delivered (see `take_steer`), and the TUI shows each note's status."""
        with open(self.dir / "STEER.md", "a") as f:
            f.write(f"\n- [{time.strftime('%Y-%m-%d %H:%M')}] {msg.strip()}\n")
        with _lock:
            with open(self.dir / "steer.jsonl", "a") as f:
                f.write(json.dumps({"t": time.time(), "text": msg.strip()}) + "\n")
        self.emit("steer", text=msg.strip())

    def steer_queue(self) -> list[dict]:
        """Every steer note with its status: {t, text, delivered_gen or None}."""
        try:
            notes = [json.loads(l) for l in (self.dir / "steer.jsonl").read_text().splitlines() if l.strip()]
        except (OSError, ValueError):
            notes = []
        marks = self.data.get("steer_delivered") or []
        for i, n in enumerate(notes):
            n["delivered_gen"] = marks[i] if i < len(marks) else None
        return notes

    def take_steer(self, gen: int) -> list[str]:
        """Mark queued notes as delivered to generation `gen`; returns their text."""
        self.data = self._load()
        notes = self.steer_queue()
        marks = list(self.data.get("steer_delivered") or [])
        new = [n["text"] for n in notes[len(marks):]]
        if new:
            self["steer_delivered"] = marks + [gen] * len(new)
        return new

    def stop_requested(self) -> bool:
        return (self.dir / "STOP").exists()

    # ---------------------------------------------------------------- run lock
    def acquire_lock(self) -> bool:
        lock = self.dir / "run.pid"
        if lock.exists():
            try:
                pid = int(lock.read_text().strip())
                os.kill(pid, 0)
                return False
            except (ValueError, ProcessLookupError, PermissionError):
                pass
        lock.write_text(str(os.getpid()))
        return True

    def release_lock(self) -> None:
        lock = self.dir / "run.pid"
        try:
            if lock.read_text().strip() == str(os.getpid()):
                lock.unlink()
        except FileNotFoundError:
            pass

    def running_pid(self) -> int | None:
        lock = self.dir / "run.pid"
        if not lock.exists():
            return None
        try:
            pid = int(lock.read_text().strip())
            os.kill(pid, 0)
            return pid
        except (ValueError, ProcessLookupError, PermissionError):
            return None
