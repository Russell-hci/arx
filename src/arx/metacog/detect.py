"""Pure detectors over an agent's action stream (no I/O, so they replay offline).
Each detector looks at the Window after a step and returns a detail string when it fires."""
from __future__ import annotations

import json
import re
import zlib
from dataclasses import dataclass, field

NUM_RX = re.compile(r"0x[0-9a-f]+|\d+(?:\.\d+)?|/[\w.\-/]+|[0-9a-f]{7,40}")
ERR_RX = re.compile(r"^.*(?:error|exception|traceback|failed|not found|denied|invalid).*$", re.I | re.M)
MEASURE_RX = re.compile(r"\b(?:overall|preference)\s+([+-]\d+(?:\.\d+)?)%(?:\s*±\s*(\d+(?:\.\d+)?))?")
EXPECT_RX = re.compile(r"--expect[ =]['\"]?([+-]?\d+(?:\.\d+)?)%?")
MEASURE_CMD = re.compile(r"\barx\s+(?:compare|eval)\b")
TOOL_ROLES = {"worker", "node", "merger", "diagnostics", "intake", "redteam"}


def norm(s: str) -> str:
    return NUM_RX.sub("#", str(s).lower())


def shingles(s: str, n: int = 5) -> frozenset[int]:
    t = norm(s).split()
    return frozenset(zlib.crc32(" ".join(t[i:i + n]).encode()) for i in range(max(1, len(t) - n + 1)))


def jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


@dataclass
class Step:
    tool: str
    key: str                                 # the exact call (command, or path + new content)
    sig: frozenset = frozenset()
    ok: bool | None = None
    err: str = ""                            # first error line, normalized
    out: frozenset = frozenset()
    measure: tuple[float, float] | None = None   # (delta %, se %) from `arx compare`
    expect: float | None = None
    write: bool = False


@dataclass
class Window:
    role: str = "worker"
    max_turns: int = 100
    steps: list[Step] = field(default_factory=list)
    turns: int = 0
    talk: int = 0                            # assistant text turns since the last tool call
    measurements: int = 0
    best: float | None = None
    since_best: int = 0                      # measurements since the best one
    since_write: int = 0                     # steps since the last write
    n: int = 0                               # steps seen
    best_at: int = -99                       # step of the last new best measurement


def key_of(tool: str, inp: dict) -> str:
    """What identifies a call: the command, or the path plus the new content for an edit (so
    iterating on one file is not a loop, but writing the same thing again is)."""
    if inp.get("command"):
        return str(inp["command"])
    body = inp.get("new_string") or inp.get("content") or json.dumps(inp.get("edits") or "")[:2000]
    return f"{inp.get('file_path') or inp.get('pattern') or ''} {body}".strip() or json.dumps(inp)[:300]


def make_step(tool: str, inp: dict, key_text: str, write: bool) -> Step:
    s = Step(tool=tool, key=key_text[:500], sig=shingles(key_text), write=write)
    cmd = str(inp.get("command", "")) if tool == "Bash" else ""
    if MEASURE_CMD.search(cmd):
        m = EXPECT_RX.search(cmd)
        s.expect = float(m.group(1)) if m else None
        s.measure = (float("nan"), 0.0)       # filled from the result
    return s


def finish_step(w: Window, s: Step, output: str, is_error: bool) -> None:
    """Attach a tool result to its step and update the window's counters."""
    output = str(output)[:4000]
    s.ok = not is_error
    e = ERR_RX.search(output) if is_error or "Traceback" in output else None
    s.err = norm(e.group(0))[:200] if e else ""
    s.out = shingles(output[:2000])
    if s.measure is not None:
        m = MEASURE_RX.search(output)
        s.measure = (float(m.group(1)), float(m.group(2) or 0)) if m else None
        if s.measure:
            w.measurements += 1
            if w.best is None or s.measure[0] > w.best:
                w.best, w.since_best, w.best_at = s.measure[0], 0, w.n
            else:
                w.since_best += 1
    w.since_write = 0 if s.write and s.ok else w.since_write + 1
    w.n += 1


def repeat_exact(w: Window) -> str:
    s, last = w.steps[-1], w.steps[-12:]
    if s.measure:                    # re-measuring is the method; no_progress judges measurements
        return ""
    n = sum(1 for x in last if (x.tool, x.key, x.out) == (s.tool, s.key, s.out))
    return f"the same {s.tool} call returned the same output {n} times in the last {len(last)} steps" if n >= 4 else ""


def repeat_error(w: Window) -> str:
    s = w.steps[-1]
    n = sum(1 for x in w.steps[-12:] if s.err and x.err == s.err)
    return f"the same error appeared {n} times in the last 12 steps: {s.err[:120]}" if n >= 4 else ""


def alternation(w: Window) -> str:
    k = [x.key for x in w.steps[-6:]]
    if len(k) == 6 and k[0] != k[1] and k[0::2] == [k[0]] * 3 and k[1::2] == [k[1]] * 3:
        return "the last 6 steps alternate between the same two actions"
    return ""


def near_loop(w: Window) -> str:
    if w.n - w.best_at <= 10:        # measurable progress inside the window: iterating, not looping
        return ""
    recent, n = [x for x in w.steps[-20:] if not x.measure], 0
    for i in range(max(0, len(recent) - 10), len(recent)):
        a = recent[i]
        if any(jaccard(a.sig, b.sig) >= 0.8 and jaccard(a.out, b.out) >= 0.8 for b in recent[:i]):
            n += 1
    return f"{n} of the last 10 steps closely repeat an earlier step with similar output" if n >= 6 else ""


def monologue(w: Window) -> str:
    return f"{w.talk} replies in a row without a tool call" if w.role in TOOL_ROLES and w.talk >= 3 else ""


def no_progress(w: Window) -> str:
    if w.role == "worker" and w.since_best >= 3 and w.steps[-1].measure:
        return f"{w.since_best} measurements since the best result ({w.best:+.2f}%) with no improvement"
    if w.role == "node" and w.since_write >= 25:
        return f"{w.since_write} steps without writing anything"
    return ""


def budget_burn(w: Window) -> str:
    if w.turns < 0.6 * w.max_turns:
        return ""
    if w.role == "worker" and not w.measurements:
        return f"{w.turns} of {w.max_turns} turns used with no measurement yet"
    if w.role == "node" and not any(x.write for x in w.steps):
        return f"{w.turns} of {w.max_turns} turns used with no file written yet"
    return ""


def surprise(w: Window) -> str:
    s = w.steps[-1]
    if not s.measure or s.expect is None:
        return ""
    got, se = s.measure
    z = abs(got - s.expect) / max(se, 0.25 * abs(s.expect), 0.1)
    if z >= 3 or (got * s.expect < 0 and abs(got) > se):
        return f"you expected {s.expect:+.2f}% and measured {got:+.2f}% ±{se:.2f}"
    return ""


DETECTORS = {f.__name__: f for f in (repeat_exact, repeat_error, alternation, near_loop, monologue,
                                     no_progress, budget_burn, surprise)}
FAMILY = {"repeat_exact": "loop", "repeat_error": "loop", "alternation": "loop", "near_loop": "loop",
          "monologue": "loop", "no_progress": "stall", "budget_burn": "stall", "surprise": "surprise",
          "proxy_touch": "proxy"}


def run_all(w: Window) -> list[tuple[str, str]]:
    return [(n, d) for n, f in DETECTORS.items() if w.steps and (d := f(w))]
