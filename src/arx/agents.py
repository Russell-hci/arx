"""Run Claude Code headlessly (`claude -p`) as the loop's mutation operator.

Each agent gets a fresh context, a cwd, and a role prompt; it hands results back
through a file (`.arx_<role>.json`) rather than through chat, and its
full stream-json transcript is kept under .arx/agents/.

Context management (harness-owned, because Claude Code's own threshold env var is
unreliable): the runner watches the context size reported in every assistant
message.
  * soft threshold  -> compact at the next natural checkpoint, i.e. right after the
                       agent receives a measurement (`arx compare/eval`).
  * hard threshold  -> interrupt now and compact.
  * ceiling         -> hard is set so one more large tool result cannot cross it;
                       also exported as CLAUDE_AUTOCOMPACT_PCT_OVERRIDE as a backstop.
Compaction = SIGINT (ends the turn cleanly) -> `/compact <focus>` on the same
session -> resume with a short continuation prompt.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import profile, providers, usage
from .config import Task
from .metacog.engine import NUDGE as _MC_NUDGE, Engine
from .state import State

COMPACT_FOCUS = (
    "/compact Preserve exactly: (1) your role, task and the idea you are pursuing; "
    "(2) the current state of the code you changed and why; (3) every approach tried "
    "with its measured result (compare deltas, run ids); (4) the best result so far and "
    "which code produced it; (5) your planned next step; (6) the required hand-off file "
    "and its JSON format. Drop raw tool output, file dumps and dead ends' details."
)
CONTINUE = (
    "[harness] Your context was compacted to keep you sharp. Continue the task from "
    "where you left off. If unsure about the current code, re-read the editable files "
    "(don't trust memory of their exact contents). Remember to write the hand-off file "
    "before you stop."
)
ACTIVE: set[subprocess.Popen] = set()   # live agent processes (killed on hard stop)
CHECKPOINT_RX = re.compile(r"\barx\s+(compare|eval)\b")


@dataclass
class AgentResult:
    ok: bool
    text: str = ""
    report: dict | None = None
    cost: float = 0.0
    turns: int = 0
    seconds: float = 0.0
    session_id: str = ""
    error: str = ""
    compactions: int = 0
    peak_ctx: float = 0.0
    transient: bool = False
    measurements: int = 0      # `arx compare/eval` calls: did the agent actually measure?
    limited: bool = False      # hit a subscription usage limit (wait for the reset; never diagnose)
    tokens: dict = field(default_factory=dict)   # {model: {input, cache_read, cache_write, output}}
    window_pct: float | None = None              # change in the 5-hour window while it ran
    stuck: str = ""            # metacognition ended the agent (ladder L5): why
    hooked: bool = False       # arx's hooks ran in this session (in-session gates were live)
    level: int = 0             # highest metacognition ladder level used


TRANSIENT_RX = re.compile(r"rate.?limit|overloaded|\b(429|529|50[234])\b|ECONNRESET|ETIMEDOUT|network|"
                          r"temporarily unavailable|usage limit|hit your [\w -]*limit", re.I)


@dataclass
class _Seg:
    result: dict | None = None
    session_id: str = ""
    turns: int = 0
    compact_requested: bool = False
    killed_timeout: bool = False
    stderr: str = ""
    returncode: int | None = None
    mc: tuple[str, str] | None = None     # the metacog engine's request: resume | compact | end
    peak_ctx: float = 0.0
    measurements: int = 0
    first_pct: float | None = None
    last_pct: float | None = None


# Roles that live a few minutes: a 5-minute cache write costs 1.25x input instead of 2x for 1 hour.
SHORT_LIVED = {"judge", "devjudge", "diagnostics", "planner", "retro", "btw", "merger", "redteam"}


def _model_usage(result: dict) -> dict:
    """{model: {input, cache_read, cache_write, output}} from a result event's modelUsage
    (cumulative for the session), falling back to its top-level usage."""
    out = {}
    for m, u in (result.get("modelUsage") or {}).items():
        out[m] = {"input": int(u.get("inputTokens") or 0), "cache_read": int(u.get("cacheReadInputTokens") or 0),
                  "cache_write": int(u.get("cacheCreationInputTokens") or 0),
                  "output": int(u.get("outputTokens") or 0)}
    if not out and result.get("usage"):
        u = result["usage"]
        out["unknown"] = {"input": int(u.get("input_tokens") or 0),
                          "cache_read": int(u.get("cache_read_input_tokens") or 0),
                          "cache_write": int(u.get("cache_creation_input_tokens") or 0),
                          "output": int(u.get("output_tokens") or 0)}
    return out


def _summarize_tool(name: str, inp: dict) -> str:
    key = {"Bash": "command", "Read": "file_path", "Edit": "file_path", "Write": "file_path",
           "MultiEdit": "file_path", "Grep": "pattern", "Glob": "pattern",
           "WebSearch": "query", "WebFetch": "url"}.get(name)
    s = inp.get(key, "") if key else json.dumps(inp)[:80]
    s = " ".join(str(s).split())
    return f"{name}: {s[:110]}"


def _extract_json(text: str) -> dict | None:
    for m in reversed(list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S))):
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
    return None


def _ctx_tokens(usage: dict) -> int:
    return sum(int(usage.get(k) or 0) for k in
               ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))


class AgentRunner:
    def __init__(self, task: Task, state: State, role: str, agent_id: str, cwd: Path,
                 env: dict | None = None, title: str = "", extra_args: list | None = None,
                 max_turns: int | None = None, overrides: dict | None = None,
                 provider: providers.Provider | None = None):
        self.task, self.state, self.role, self.id, self.cwd, self.title = task, state, role, agent_id, cwd, title
        self.a = {**task.agent_cfg(role), **{k: v for k, v in (overrides or {}).items() if v not in (None, "")}}
        if max_turns:
            self.a["max_turns"] = max_turns
        self.extra = list(extra_args or [])
        self.ac = task.cfg["agents"]
        comp = self.ac.get("compaction", {})
        self.window = float(comp.get("context_window", 200_000))
        if "[1m]" in str(self.a.get("model", "")):
            self.window = 1_000_000
        self.ceiling = min(0.60, float(comp.get("ceiling", 0.60)))
        # one more tool result can add ~10-15% of a 200k window: keep that headroom
        self.hard = min(float(comp.get("hard", 0.45)), self.ceiling - 0.15)
        self.soft = min(float(comp.get("soft", 0.35)), self.hard - 0.05)
        self.max_compactions = int(comp.get("max_compactions", 6))
        self.env = {**os.environ, **profile.agent_env(), **(env or {}),
                    "ARX_TASK_ROOT": str(task.root), "ARX_STATE_DIR": str(task.state_dir),
                    "ARX_AGENT_ID": agent_id, "ARX_ROLE": role,
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(int(self.ceiling * 100)),
                    # tool output is the biggest per-turn growth: cap it
                    "BASH_MAX_OUTPUT_LENGTH": os.environ.get("BASH_MAX_OUTPUT_LENGTH", "12000"),
                    "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")}
        self.provider = provider or providers.for_state(state.dir)
        self.env = providers.env(self.provider, self.env,
                                 providers.resolve(self.provider, self.a.get("model", ""), "")[0])
        if role in SHORT_LIVED or self.a.get("cache_ttl") == "5m":
            self.env["FORCE_PROMPT_CACHING_5M"] = "1"
        self.log_path = state.dir / "agents" / f"{agent_id}.jsonl"
        self.report_file: str | None = None
        self._spent_here = 0.0
        self.deadline = time.time() + float(self.a.get("timeout_min", 60)) * 60
        self.mc = Engine(self)

    # ------------------------------------------------------------------ command
    def _cmd(self, prompt: str, resume: str | None, max_turns: int) -> list[str]:
        cmd = [*providers.command_prefix(self.provider, self.ac["binary"]), "-p", prompt, "--output-format", "stream-json", "--verbose",
               "--max-turns", str(max_turns)]
        model, effort = providers.resolve(self.provider, self.a.get("model", ""), self.a.get("effort", ""))
        if model:
            cmd += ["--model", model]
        if self.a.get("advisor") and profile.cli_supports("--advisor", self.ac["binary"]):
            cmd += ["--advisor", self.a["advisor"]]
        cap = self.a.get("max_usd") or None
        left = self._budget_left()
        if left is not None:   # the run's total budget is a hard cap on every agent process
            cap = min(float(cap), left) if cap else left
        if cap:
            cmd += ["--max-budget-usd", f"{max(cap, 0.01):.4f}"]
        if resume:
            cmd += ["--resume", resume]
        role_cfg = {**self.a, "model": model, "effort": effort}
        return (cmd + profile.agent_flags(self.task.cfg, role_cfg, self.task.root)
                + list(self.ac.get("extra_args", []))
                + self.extra)

    def _budget_left(self) -> float | None:
        """Remaining run budget (USD) or None if unlimited. Agent tools (e.g. `arx compare`'s
        judges) run in their own process, where the --budget override lives in overrides.json."""
        total = float(self.task.cfg["loop"].get("max_total_usd") or 0.0)
        if not total:
            try:
                total = float(json.loads(self.state.read_text("overrides.json") or "{}").get("budget") or 0.0)
            except (ValueError, AttributeError):
                total = 0.0
        if not total:
            return None
        return total - float(self.state["cost_usd"] or 0.0) - self._spent_here

    # ------------------------------------------------------------------ one process
    def _segment(self, prompt: str, resume: str | None, max_turns: int, watch_ctx: bool) -> _Seg:
        seg = _Seg()
        try:
            proc = subprocess.Popen(self._cmd(prompt, resume, max_turns), cwd=self.cwd, env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        except FileNotFoundError:
            seg.stderr = f"agent binary not found: {self.ac['binary']}"
            return seg
        ACTIVE.add(proc)
        stderr_buf: list[str] = []
        threading.Thread(target=lambda: stderr_buf.extend(proc.stderr), daemon=True).start()

        interrupted = threading.Event()

        def interrupt(sig=signal.SIGINT):
            if interrupted.is_set():
                return
            interrupted.set()

            def _do():
                try:
                    os.killpg(proc.pid, sig)
                    for _ in range(60):
                        if proc.poll() is not None:
                            return
                        time.sleep(0.5)
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            threading.Thread(target=_do, daemon=True).start()

        remaining = max(1.0, self.deadline - time.time())
        timer = threading.Timer(remaining, lambda: (setattr(seg, "killed_timeout", True), interrupt()))
        timer.daemon = True
        timer.start()

        pending_checkpoint: set[str] = set()
        seen_msgs: set[str] = set()   # Claude Code streams one event per content block: count messages
        ctx = 0.0
        with open(self.log_path, "a") as log:
            for line in proc.stdout:
                log.write(line)
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = ev.get("type")
                if ev.get("session_id"):
                    seg.session_id = ev["session_id"]
                if t == "rate_limit_event":
                    reading = usage.parse_event(ev)
                    if reading:
                        usage.record(self.state.dir, reading)
                        p = usage.pct(reading)
                        if p is not None:
                            seg.first_pct = p if seg.first_pct is None else seg.first_pct
                            seg.last_pct = p
                    continue
                if t == "assistant":
                    msg = ev.get("message", {})
                    if msg.get("usage"):
                        ctx = _ctx_tokens(msg["usage"]) / self.window
                        seg.peak_ctx = max(seg.peak_ctx, ctx)
                    mid = msg.get("id") or f"anon-{len(seen_msgs)}"
                    if mid not in seen_msgs:
                        seen_msgs.add(mid)
                        seg.turns += 1
                        self.mc.turn(self._turns_before + seg.turns)
                    for blk in msg.get("content", []) or []:
                        if blk.get("type") == "tool_use":
                            self.mc.tool_use(blk)
                            inp = blk.get("input", {}) or {}
                            if blk.get("name") == "Bash" and CHECKPOINT_RX.search(inp.get("command", "")):
                                pending_checkpoint.add(blk.get("id", ""))
                                seg.measurements += 1
                            self.state.emit("agent_action", agent=self.id, turns=seg.turns, ctx=ctx,
                                            text=_summarize_tool(blk.get("name", ""), inp))
                        elif blk.get("type") == "text" and blk.get("text", "").strip():
                            self.mc.text()
                            self.state.emit("agent_action", agent=self.id, turns=seg.turns, ctx=ctx,
                                            text="› " + " ".join(blk["text"].split())[:110])
                    if watch_ctx and ctx >= self.hard and not interrupted.is_set():
                        seg.compact_requested = True
                        self.state.emit("agent_action", agent=self.id, ctx=ctx,
                                        text=f"⟲ context {ctx:.0%} ≥ hard {self.hard:.0%}: compacting now")
                        interrupt()
                elif t == "user":
                    for blk in (ev.get("message", {}).get("content", []) or []):
                        if isinstance(blk, dict) and blk.get("type") == "tool_result":
                            self.mc.tool_result(blk)
                        if (isinstance(blk, dict) and blk.get("type") == "tool_result"
                                and blk.get("tool_use_id") in pending_checkpoint):
                            pending_checkpoint.discard(blk.get("tool_use_id"))
                            if (watch_ctx and ctx >= self.soft and not interrupted.is_set()
                                    and not (self.report_file and (self.cwd / self.report_file).exists())):
                                seg.compact_requested = True
                                self.state.emit("agent_action", agent=self.id, ctx=ctx,
                                                text=f"⟲ context {ctx:.0%} at checkpoint: compacting")
                                interrupt()
                elif t == "result":
                    seg.result = ev
                if self.mc.want and watch_ctx and not interrupted.is_set():
                    seg.mc, self.mc.want = self.mc.want, None
                    interrupt()
        proc.wait()
        ACTIVE.discard(proc)
        timer.cancel()
        seg.returncode = proc.returncode
        seg.stderr = "".join(stderr_buf)[-500:]
        if seg.result and seg.result.get("session_id"):
            seg.session_id = seg.result["session_id"]
        return seg

    def _anchor(self) -> str:
        """The intent/role anchor that must survive compaction; also snapshotted for offline checks."""
        a = self.mc.agent.get("anchor", "")
        snap = self.mc.dir / "snapshots" / f"{self.id}-{int(time.time())}.json"
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(json.dumps({"agent": self.id, "title": self.title, "best": self.mc.w.best,
                                    "measurements": self.mc.w.measurements, "report_file": self.report_file,
                                    "anchor": a}))
        return f"\n\n{a}" if a else ""

    # ------------------------------------------------------------------ full run
    def run(self, prompt: str, report_file: str | None = None, resume: str | None = None) -> AgentResult:
        st = self.state
        model, effort = providers.resolve(self.provider, self.a.get("model", ""), self.a.get("effort", ""))
        st.emit("agent_start", agent=self.id, role=self.role, title=self.title, model=model, effort=effort or "")
        t0 = time.time()
        res = AgentResult(ok=False)
        self.report_file = report_file
        if report_file:
            (self.cwd / report_file).unlink(missing_ok=True)
        turns_left = int(self.a.get("max_turns", 100))
        self._turns_before = 0
        session, msg = resume, prompt
        self._spent_here = 0.0
        left = self._budget_left()
        if left is not None and left <= 0:
            res.error = "run budget exhausted"
            res.seconds = time.time() - t0
            st.emit("agent_end", agent=self.id, status="error", cost=0.0, turns=0, seconds=res.seconds,
                    error=res.error, compactions=0, peak_ctx=0.0)
            return res
        first_pct = last_pct = None

        def account(sg: _Seg) -> None:
            nonlocal first_pct, last_pct
            if sg.first_pct is not None:
                first_pct = sg.first_pct if first_pct is None else first_pct
                last_pct = sg.last_pct
            if not sg.result:
                return
            d_usd, d_tok = st.session_delta(sg.session_id or "", float(sg.result.get("total_cost_usd") or 0.0),
                                            _model_usage(sg.result))
            res.cost += d_usd
            for m, u in d_tok.items():
                acc = res.tokens.setdefault(m, {k: 0 for k in u})
                for k, v in u.items():
                    acc[k] = acc.get(k, 0) + v

        while True:
            seg = self._segment(msg, session, max(1, turns_left), watch_ctx=True)
            session = seg.session_id or session
            turns_left -= seg.turns
            res.turns += seg.turns
            self._turns_before = res.turns
            res.peak_ctx = max(res.peak_ctx, seg.peak_ctx)
            res.measurements += seg.measurements
            account(seg)
            if seg.result:
                res.text = seg.result.get("result") or res.text
                if isinstance(seg.result.get("structured_output"), dict):
                    res.report = seg.result["structured_output"]
            self._spent_here = res.cost
            want = seg.mc[0] if seg.mc else ""
            if want in ("resume", "compact") and seg.result and not seg.result.get("is_error"):
                want = ""                     # it finished on its own first: nothing left to steer
            if want == "end":
                res.stuck = seg.mc[1]
            can_continue = ((seg.compact_requested or want in ("resume", "compact")) and not seg.killed_timeout
                            and session and turns_left > 0 and res.compactions < self.max_compactions
                            and time.time() < self.deadline)
            if not can_continue:
                if seg.killed_timeout:
                    res.error = "timed out"
                elif res.stuck:
                    res.error = f"stuck: {res.stuck[:200]}"
                elif seg.result and seg.result.get("is_error"):
                    res.error = f"{seg.result.get('subtype', 'error')}: {(seg.result.get('result') or '')[:200]}"
                elif seg.returncode not in (0, None) and not seg.result and not seg.compact_requested:
                    res.error = f"exit {seg.returncode}: {seg.stderr.strip()[-300:]}"
                res.ok = bool(seg.result) and not seg.result.get("is_error", False)
                break
            if want == "resume" and not seg.compact_requested:   # deliver notes without compacting
                res.compactions += 1          # bounded together with compactions
                msg = self.mc.resume_message()
                continue
            # --- compact the same session, then continue it
            anchor = self._anchor()
            comp = self._segment(COMPACT_FOCUS + anchor, session, 1, watch_ctx=False)
            session = comp.session_id or session
            account(comp)
            self._spent_here = res.cost
            res.compactions += 1
            st.emit("agent_compact", agent=self.id, n=res.compactions)
            msg = self.mc.resume_message(seg.mc[1] if want == "compact" else CONTINUE + anchor)
        res.session_id = session or ""
        res.seconds = time.time() - t0
        res.hooked, res.level = self.mc.hooked, self.mc.level
        if res.report is None and report_file and (self.cwd / report_file).exists():
            try:
                res.report = json.loads((self.cwd / report_file).read_text())
            except json.JSONDecodeError:
                pass
        if res.report is None:
            res.report = _extract_json(res.text)
        res.ok = res.ok or res.report is not None  # a timed-out agent may still have useful work
        tail = res.error + " " + res.text[-300:]
        res.limited = (not res.ok) and self.provider.id == providers.DEFAULT and bool(usage.LIMIT_RX.search(tail))
        res.transient = (not res.ok) and not res.limited and bool(TRANSIENT_RX.search(tail))
        if res.limited:   # make sure the governor sees it even if no rate_limit_event arrived
            r = usage.read(st.dir)
            f = r.get("five_hour") or {}
            if str(f.get("status")) != "rejected":
                r["five_hour"] = {"pct": 100.0, "resets_at": f.get("resets_at"), "status": "rejected"}
                r["t"] = time.time()
                usage.record(st.dir, r)
        if first_pct is not None and last_pct is not None:
            res.window_pct = max(0.0, last_pct - first_pct)
        st.add_usage(self.id, self.role, res.cost, res.tokens, res.window_pct, service=self.provider.id)
        st.emit("agent_end", agent=self.id, status="ok" if res.ok else ("limited" if res.limited else "error"),
                cost=res.cost, turns=res.turns, seconds=res.seconds, error=res.error, compactions=res.compactions,
                peak_ctx=res.peak_ctx, window_pct=res.window_pct, tokens=res.tokens)
        return res


def _caps(task: Task) -> tuple[float, float]:
    L = task.cfg["loop"]
    return float(L.get("max_five_hour_pct") or 0), float(L.get("max_seven_day_pct") or 0)


def run_agent(task: Task, state: State, role: str, agent_id: str, prompt: str, cwd: Path,
              report_file: str | None = None, env: dict | None = None,
              resume: str | None = None, title: str = "", extra_args: list | None = None,
              max_turns: int | None = None, overrides: dict | None = None,
              provider: providers.Provider | None = None, mc: dict | None = None) -> AgentResult:
    """Run an agent. Before every launch the usage governor waits while the run is over a
    usage cap (5-hour window / weekly limit). Transient API failures are retried with backoff
    by resuming the same session; a usage-limit failure waits for the reset, then resumes.
    `provider` overrides the task's service (the cross-family verifier); `mc` configures the
    metacognition engine for this agent (protect, require_files, anchor, nudge)."""
    total_cost, res, tokens, level = 0.0, None, {}, 0
    window = 0.0
    attempt, waits, limit_waits = 0, [0, 60, 300, 900], 0
    while True:
        five, week = _caps(task)
        on_plan = (provider or providers.for_state(state.dir)).id == providers.DEFAULT
        if on_plan and not usage.wait_until_allowed(state, five, week):
            res = res or AgentResult(ok=False, error="stopped while waiting for the usage window")
            break
        cont = attempt > 0 and res is not None and res.session_id
        runner = AgentRunner(task, state, role, agent_id, cwd, env, title, extra_args, max_turns, overrides, provider)
        runner.mc.configure(report_file, **(mc or {}))
        res = runner.run(
            prompt if not cont else "[harness] The previous attempt was interrupted (API error or usage "
            "limit). Continue exactly where you left off.", report_file,
            resume if not cont else res.session_id)
        total_cost += res.cost
        window += res.window_pct or 0.0
        level = max(level, res.level)
        for m, u in res.tokens.items():
            acc = tokens.setdefault(m, {k: 0 for k in u})
            for k, v in u.items():
                acc[k] = acc.get(k, 0) + v
        if res.limited and limit_waits < 3:
            limit_waits += 1
            attempt += 1
            continue                       # the governor waits for the reset at the top of the loop
        if not res.transient or attempt >= len(waits) - 1:
            break
        attempt += 1
        state.emit("agent_action", agent=agent_id, text=f"⏳ transient error, retrying in {waits[attempt]}s")
        time.sleep(waits[attempt])
    res.cost, res.tokens, res.window_pct, res.level = total_cost, tokens, window or res.window_pct, level
    return res


NUDGE = "[harness] " + _MC_NUDGE     # post-exit fallback when the Stop hook could not run


def kill_all() -> None:
    for p in list(ACTIVE):
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
