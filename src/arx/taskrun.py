"""Run a task's pipeline: start nodes as their inputs are ready, check each node's done-check,
wake the lead on events, and apply what it decides.

Node states: pending -> running -> done | failed | skipped | stopped. A node runs when all its
needs are finished and at least one of them is done (so a join after a branch runs on
whichever side was taken); a failed need skips it, and the lead decides what to do instead.
"""
from __future__ import annotations

import json
import subprocess
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

from . import lead, pipeline, presets, providers
from .agents import run_agent
from .config import CONFIG_NAME, Task
from .metacog import conf as mc_conf, guard, incident, mdir, read as mc_read, verify
from .state import State

PARALLEL = {"frugal": 1, "balanced": 2, "thorough": 3, "max": 4}
EFFORT_UP = {"": "medium", "low": "medium", "medium": "high", "high": "xhigh", "xhigh": "xhigh"}
CHECK_TIMEOUT = 600


IDLE_S = 2.0   # how often an idle task with armed triggers checks them


class TaskRunner:
    def __init__(self, task: Task, state: State):
        self.task, self.state, self.root = task, state, task.root
        try:
            self.ov = json.loads(state.read_text("overrides.json") or "{}")
        except ValueError:
            self.ov = {}
        self.dial = presets.normalize(task.cfg["loop"].get("profile"))
        self.prov = providers.for_state(state.dir)
        self.notes: dict[str, str] = dict(state["node_notes"] or {})
        self._warned_budget = bool(state["budget_warned"])
        self.mc = mc_conf(task.cfg)

    # ------------------------------------------------------------------ state helpers
    @property
    def status(self) -> dict[str, str]:
        return dict(self.state["nodes"] or {})

    def set_status(self, nid: str, s: str, text: str = "") -> None:
        st = self.status
        st[nid] = s
        self.state["nodes"] = st
        self.state.emit("node", id=nid, status=s, text=text[:300])

    def costs(self) -> dict[str, float]:
        return dict(self.state["node_costs"] or {})

    def add_cost(self, nid: str, usd: float) -> None:
        c = self.costs()
        c[nid] = c.get(nid, 0.0) + float(usd or 0.0)
        self.state["node_costs"] = c

    def spent(self) -> tuple[float, str]:
        """(fraction of the task budget used, readable spend)."""
        usd = float(self.state["cost_usd"] or 0.0)
        if self.prov.id == providers.DEFAULT:
            pts = self.state.usage_totals()["window_pct"]
            cap = float(self.ov.get("budget_points") or pipeline.BUDGET_POINTS.get(self.dial, 0))
            return (pts / cap if cap else 0.0), f"{pts:.1f} window points (${usd:.2f} API-equivalent)"
        cap = float(self.ov.get("budget") or pipeline.BUDGET_USD.get(self.dial, 0.0))
        return (usd / cap if cap else 0.0), f"${usd:.2f}"

    def lead_overrides(self) -> dict:
        t = self.ov.get("lead_tier")
        return {"model": pipeline.model_for(t) if t else None, "effort": self.ov.get("lead_effort")}

    # ------------------------------------------------------------------ main loop
    def run(self) -> str:
        st = self.state
        (st.dir / "STOP").unlink(missing_ok=True)
        (st.dir / "tmp").mkdir(exist_ok=True)
        st["phase"] = "running"
        st.emit("phase", phase="running", detail="pipeline")
        st["started_at"] = st["started_at"] or time.time()
        self.ensure_intent()
        if self.mc.get("snapshots", True) and not st["task_snap"]:
            st["task_snap"] = guard.snapshot(self.root, "task-start")
        for nid, s in self.status.items():      # a crashed run: running nodes start again
            if s == "running":
                self.set_status(nid, "pending", "restarted after a crash")
        pool = ThreadPoolExecutor(max_workers=PARALLEL.get(self.dial, 2) + 1)
        running: dict[Future, str] = {}
        why = ""
        try:
            while True:
                p = pipeline.load(st.dir)
                if p is None:
                    why = "no pipeline"
                    break
                if st.stop_requested() and not running:
                    why = "stop requested"
                    break
                frac, spent = self.spent()
                if frac >= 1.0 and not running:
                    why = f"budget reached ({spent})"
                    break
                if frac >= 0.8 and not self._warned_budget:
                    self._warned_budget = True
                    st["budget_warned"] = True
                    st.emit("warn", text=f"80% of the task budget is used ({spent})")
                    self.wake("80% of the task budget is used", "Trim the remaining plan if it won't fit.")
                    continue
                self.check_steer()
                self.check_triggers(p)
                if st["finish"] and not running:
                    for nid, s in self.status.items():
                        if s == "pending":
                            self.set_status(nid, "skipped", "the lead finished the task")
                    why = f"finished: {st['finish']}"
                    break
                launched = False
                if not st.stop_requested() and not st["finish"] and frac < 1.0:
                    for n in self.ready(p):
                        if len(running) >= PARALLEL.get(self.dial, 2) and n["type"] != "human":
                            break
                        if n["type"] == "loop" and running:
                            break                        # the loop runs alone (it has its own workers)
                        self.set_status(n["id"], "running", n.get("title", ""))
                        running[pool.submit(self.run_node, n)] = n["id"]
                        launched = True
                        if n["type"] == "loop":
                            break
                if not running:
                    if launched:
                        continue
                    if self.triggers(p):           # armed triggers keep the task alive
                        time.sleep(IDLE_S)
                        continue
                    if self.all_settled(p):
                        why = "all nodes finished"
                        break
                    why = "nothing can run (failed inputs)"
                    break
                done_set, _ = wait(list(running), timeout=5, return_when=FIRST_COMPLETED)
                for f in done_set:
                    nid = running.pop(f)
                    try:
                        status, note = f.result()
                    except Exception as e:      # one broken node never kills the task
                        status, note = "failed", f"harness error: {e}\n{traceback.format_exc()[-800:]}"
                    self.finish_node(nid, status, note)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        st["phase"] = "stopped"
        st.emit("phase", phase="stopped", detail=why)
        try:
            from . import library
            p = pipeline.load(st.dir) or {"nodes": []}
            kept = library.retro(st.dir, p, why, self.status, st["request"] or p.get("task", ""), self.spent()[1])
            if kept:
                st.emit("log", text=f"saved this pipeline for reuse as {kept.stem}")
        except Exception:
            pass
        return why

    def ready(self, p: dict) -> list[dict]:
        status = self.status
        skip = set(self.state["skip"] or [])
        out = []
        trig = self.triggers(p)
        fired = self.state["trigger_fired"] or {}
        for n in p["nodes"]:
            nid = n["id"]
            if status.get(nid, "pending") != "pending" or nid in trig:
                continue
            if nid in skip:
                self.set_status(nid, "skipped", "branch not taken")
                continue
            needs = n.get("needs") or []
            ns = [("done" if fired.get(d) else "armed") if d in trig else status.get(d, "pending") for d in needs]
            if any(s not in pipeline.TERMINAL for s in ns):
                continue
            if any(s in ("failed", "stopped") for s in ns):
                self.set_status(nid, "skipped", "an input node failed")
                continue
            if needs and not any(s == "done" for s in ns):
                self.set_status(nid, "skipped", "no input node ran")
                continue
            out.append(n)
        return out

    def all_settled(self, p: dict) -> bool:
        s = self.status
        return all(s.get(n["id"], "pending") in pipeline.TERMINAL for n in p["nodes"] if n.get("type") != "trigger")

    # ------------------------------------------------------------------ triggers
    @staticmethod
    def triggers(p: dict) -> dict[str, dict]:
        return {n["id"]: n for n in p.get("nodes", []) if n.get("type") == "trigger"}

    @staticmethod
    def downstream(p: dict, nid: str) -> list[str]:
        out, frontier = [], {nid}
        while frontier:
            nxt = {n["id"] for n in p["nodes"] if set(n.get("needs") or []) & frontier and n["id"] not in out}
            out += sorted(nxt)
            frontier = nxt
        return out

    def _trigger_hit(self, t: dict, mark: dict) -> str:
        """Why trigger `t` fires now ("" if it doesn't). `mark` keeps what it saw last time."""
        on, now = t.get("on") or {}, time.time()
        if on.get("every_min"):
            mark.setdefault("t", now)
            if now - mark["t"] >= float(on["every_min"]) * 60:
                mark["t"] = now
                return f"every {on['every_min']:g} min"
        if on.get("file"):
            mt = max((f.stat().st_mtime for f in self.root.glob(on["file"]) if f.is_file()), default=0.0)
            first = "mtime" not in mark
            if mt > mark.get("mtime", 0.0):
                mark["mtime"] = mt
                if not first:
                    return f"{on['file']} changed"
        if on.get("failure"):
            failed = sum(1 for s in self.status.values() if s == "failed")
            first = "failed" not in mark
            if failed > mark.get("failed", 0):
                mark["failed"] = failed
                if not first:
                    return "a node failed"
        if on.get("message"):
            q = self.state.steer_queue()
            seen = mark.get("steer", len(q))     # first look: only messages from now on count
            mark["steer"] = len(q)
            word = str(on["message"]).lower()
            if any(word in str(m.get("text", "")).lower() for m in q[seen:]):
                return f"a message said {on['message']!r}"
        return ""

    def check_triggers(self, p: dict) -> None:
        trig = self.triggers(p)
        if not trig:
            return
        marks = self.state["trigger_marks"] or {}
        fired = self.state["trigger_fired"] or {}
        for tid, t in trig.items():
            mark = marks.setdefault(tid, {})
            why = self._trigger_hit(t, mark)
            if not why:
                continue
            fired[tid] = int(fired.get(tid, 0)) + 1
            again = [d for d in self.downstream(p, tid) if self.status.get(d) in pipeline.TERMINAL]
            for d in again:
                self.set_status(d, "pending", f"woken by {tid}")
            self.state["skip"] = [x for x in self.state["skip"] or [] if x not in again]
            self.state.emit("log", text=f"trigger {tid} fired ({why}): runs {', '.join(self.downstream(p, tid)) or 'nothing'}")
        self.state["trigger_marks"] = marks
        self.state["trigger_fired"] = fired

    def ensure_intent(self) -> None:
        """The intent card is confirmed in the review screen (or by `task new`); an unattended start
        asks with a deadline and auto-accepts, like the red-team question."""
        st = self.state
        it = guard.load(st.dir) or guard.save(st.dir, guard.draft(st["request"] or (pipeline.load(st.dir) or {}).get("task", "")))
        if it.get("confirmed_by"):
            return
        if guard.auto(st):
            guard.confirm(st.dir, "flag")
            return
        from .orchestrator import ASK_S
        ans = st.ask("INTENT", guard.card(it) + "\nAnswer ok, or send a correction (Steer chat or "
                     "`arx task answer intent \"…\"`).", float(mc_conf(self.task.cfg).get("intent_wait_s", ASK_S)),
                     kind="intent_ask")
        guard.confirm(st.dir, "user" if ans else "timeout", ans)

    def finish_node(self, nid: str, status: str, note: str) -> None:
        self.notes[nid] = note[-1500:]
        self.state["node_notes"] = self.notes
        self.set_status(nid, status, note.strip().splitlines()[-1] if note.strip() else "")
        p = pipeline.load(self.state.dir) or {"nodes": []}
        node = pipeline.nodes(p).get(nid, {})
        left = [n["id"] for n in p["nodes"] if self.status.get(n["id"], "pending") not in pipeline.TERMINAL]
        details = f"Node {nid} ({node.get('title', '')}) ended {status}.\nIts last words:\n{note[-800:]}\n"
        if not left:
            details += ("\nThat was the last node. Check the request is met: \"finish\" if it is, or add "
                        "the nodes still needed.\n")
        details += lead.read_outputs(self.root, node)
        self.wake(f"node {nid} {status}", details)

    # ------------------------------------------------------------------ the lead
    def wake(self, event: str, details: str) -> None:
        _, spent = self.spent()
        out = lead.wake(self.task, self.state, event, details, self.status, self.costs(), spent,
                        self.lead_overrides())
        for a in out.get("actions") or []:
            self.apply(a, str(out.get("note", "")))

    def apply(self, a: dict, note: str) -> None:
        st = self.state
        op = a.get("op")
        if op == "patch":
            p = pipeline.load(st.dir)
            q, probs = pipeline.apply_patch(p, a.get("ops") or [], self.status)
            if probs:
                st.emit("warn", text="lead patch refused: " + "; ".join(probs)[:300])
                self.wake("your patch was refused", "Problems: " + "; ".join(probs))
                return
            q = lead.clamp_new(q, p, self.dial)
            v = pipeline.save(st.dir, q, note=f"lead: {note[:200]}")
            st.emit("log", text=f"pipeline v{v}: {note[:200]}")
        elif op == "stop_node":
            nid = a.get("id", "")
            s = self.status.get(nid)
            if s == "pending":
                self.set_status(nid, "skipped", f"lead: {a.get('why', '')}")
            elif s == "running" and self._is_loop(nid):
                (st.dir / "STOP").write_text("lead")
                st.emit("log", text=f"lead stops the loop: {a.get('why', '')}")
        elif op == "ask_human":
            qs = list(st["lead_questions"] or [])
            qs.append({"q": a.get("question", ""), "t": time.time()})
            st["lead_questions"] = qs
            st.emit("needs_human", text=a.get("question", "")[:300])
        elif op == "finish":
            why = a.get("why") or note or "the lead finished the task"
            if not self.accepted(why):
                return
            st["finish"] = why
            if any(self._is_loop(n) and s == "running" for n, s in self.status.items()):
                (st.dir / "STOP").write_text("lead finished")

    def accepted(self, why: str) -> bool:
        """Task-level acceptance: before `finish` is honoured, a verifier checks the outputs against the
        intent card. A failure wakes the lead with the findings; after two failures the finish is honoured
        but marked (a warning, and the pipeline is not kept for reuse)."""
        st = self.state
        fails = int(st["acceptance_fails"] or 0)
        if self.mc.get("verify", "auto") == "off":
            return True
        if fails >= 2:
            st.emit("warn", text="finished without passing the acceptance check")
            return True
        it = guard.load(st.dir) or {}
        p = pipeline.load(st.dir) or {"nodes": []}
        outs = [o for n in p["nodes"] for o in (n.get("outputs") or []) + [x for j in n.get("jobs") or []
                                                                          for x in j.get("outputs") or []]]
        diff, _ = verify.node_diff(self.root, st["task_snap"])
        summary = "\n".join(f"- {n['id']} ({n.get('title', '')}): {self.status.get(n['id'], 'pending')}"
                            for n in p["nodes"])
        v = verify.run(self.task, st, "accept", "the whole task", f"{st['request'] or p.get('task', '')}\n\n"
                       f"The lead says it is finished: {why}\nSteps:\n{summary}",
                       list(it.get("success") or []) + ["the user's request is met"] +
                       ([f"fits the audience: {it['audience']}"] if it.get("audience") else []),
                       [o for o in dict.fromkeys(outs) if (self.root / o).exists()], diff, "strong")
        st["acceptance"] = "failed" if v["verdict"] == "fail" else "passed"
        if v["verdict"] == "fail":
            st["acceptance_fails"] = fails + 1
            self.wake("the acceptance check failed", "An independent check of the outputs against the intent "
                      "card found:\n" + verify.findings_text(v) + "\nPatch the pipeline to fix it, or ask the user.")
            return False
        return True

    def _is_loop(self, nid: str) -> bool:
        return pipeline.nodes(pipeline.load(self.state.dir) or {"nodes": []}).get(nid, {}).get("type") == "loop"

    def check_steer(self) -> None:
        q = self.state.steer_queue()
        seen = int(self.state["lead_steer_seen"] or 0)
        if len(q) > seen:
            self.state["lead_steer_seen"] = len(q)
            msgs = "\n".join(f"- {m.get('text') or m.get('msg') or m}" for m in q[seen:])
            self.wake("a message from the user", msgs)

    # ------------------------------------------------------------------ nodes
    def run_node(self, n: dict) -> tuple[str, str]:
        t = n["type"]
        if t == "agent":
            return self.run_agent_node(n, n["id"], n.get("task", ""), n.get("outputs") or [], n.get("done") or {})
        if t == "fanout":
            return self.run_fanout(n)
        if t == "loop":
            return self.run_loop(n)
        if t == "branch":
            return self.run_branch(n)
        if t == "human":
            return self.run_human(n)
        return "failed", f"unknown node type {t}"

    def inputs(self, n: dict) -> str:
        p = pipeline.load(self.state.dir) or {"nodes": []}
        ns = pipeline.nodes(p)
        parts = []
        for d in n.get("needs") or []:
            dn = ns.get(d, {})
            outs = ", ".join(dn.get("outputs") or []) or "(no files)"
            ans = self.state.dir / "answers" / f"{d}.txt"
            extra = f"\n  the user answered: {ans.read_text().strip()}" if ans.exists() else ""
            parts.append(f"- {d} ({dn.get('title', '')}): files {outs}{extra}\n  its summary: "
                         + " ".join(self.notes.get(d, "").split())[-600:])
        return "\n".join(parts) or "(none: you are a first step)"

    def check_done(self, done: dict, outputs: list[str]) -> tuple[bool, str]:
        missing = [f for f in (done.get("files") or outputs or []) if not (self.root / f).exists()]
        if missing:
            return False, "missing files: " + ", ".join(missing)
        cmd = str(done.get("command") or "").strip()
        if cmd:
            try:
                r = subprocess.run(cmd, shell=True, cwd=self.root, capture_output=True, text=True,
                                   timeout=CHECK_TIMEOUT)
            except subprocess.TimeoutExpired:
                return False, f"`{cmd}` timed out"
            if r.returncode != 0:
                return False, f"`{cmd}` exited {r.returncode}: {(r.stdout + r.stderr)[-800:]}"
        return True, ""

    def run_agent_node(self, n: dict, aid: str, job: str, outputs: list[str], done: dict,
                       title: str = "") -> tuple[str, str]:
        """Snapshot → agent → done-check → protection check → independent verifier, with one fix
        round (one effort level up) that gets only the failure or the verifier's findings."""
        from .orchestrator import prompt
        mc, st, title = self.mc, self.state, title or n.get("title", aid)
        effort = n.get("effort", "")
        ov = {"model": pipeline.model_for(n.get("tier") or "standard"), "effort": effort,
              "max_usd": n.get("budget_usd")}
        done_txt = []
        if done.get("command"):
            done_txt.append(f"`{done['command']}` exits 0")
        files = done.get("files") or outputs
        if files:
            done_txt.append("these files exist: " + ", ".join(files))
        c = n.get("contract") or {}
        snap = guard.snapshot(self.root, f"{aid}-{int(time.time())}") if mc.get("snapshots", True) else None
        if snap:
            st["node_snaps"] = {**(st["node_snaps"] or {}), aid: snap}
        protect = guard.protect_globs(self.root, n, done) if mc.get("protect", True) else []
        before = guard.hashes(self.root, protect)
        anchor = guard.render(guard.load(st.dir))
        msg = prompt("node", REQUEST=(pipeline.load(st.dir) or {}).get("task", ""),
                     TITLE=title, TASK=job, INPUTS=self.inputs(n),
                     OUTPUTS="\n".join(f"- {o}" for o in outputs) or "(see your step)",
                     DONE=" and ".join(done_txt) or "your step is complete", FEEDBACK="", INTENT=anchor,
                     CONTRACT=("\n## Acceptance criteria (an independent verifier checks these)\n"
                               + "\n".join(f"- {x}" for x in c["criteria"]) + "\n") if c.get("criteria") else "")
        final = not self.downstream(pipeline.load(st.dir) or {"nodes": []}, n["id"])
        kw = {"overrides": ov, "title": title, "mc": {"protect": guard.ALWAYS, "protect_files": list(before),
                                                      "require_files": files, "anchor": anchor}}
        res = run_agent(self.task, st, "node", f"n-{aid}", msg, self.root, **kw)
        self.add_cost(n["id"], res.cost)
        for attempt in (0, 1):
            ok, why = self.judge_node(n, aid, title, job, outputs, done, res, snap, before, protect, final)
            if ok or attempt or not res.session_id or res.limited or res.stuck:
                break
            ov["effort"] = EFFORT_UP.get(effort, "high")      # one fix round, one effort level up
            st.emit("agent_action", agent=f"n-{aid}", text=f"↻ check failed, retrying: {why[:100]}")
            res = run_agent(self.task, st, "node", f"n-{aid}", f"[arx] The check failed: {why}\n"
                            "Fix it, check again yourself, then stop.", self.root, resume=res.session_id, **kw)
            self.add_cost(n["id"], res.cost)
        defects = [d for d in mc_read(mdir(st.dir) / "defects.jsonl") if d.get("agent") == f"n-{aid}"]
        note = (res.text or "")[-1200:] + "".join(f"\n[defect reported] {d['path']}: {d['why']}" for d in defects)
        return ("done", note) if ok else ("failed", f"{why}\n{note}")

    def judge_node(self, n, aid, title, job, outputs, done, res, snap, before, protect, final) -> tuple[bool, str]:
        if not res.ok:
            return False, res.error or "the agent failed"
        bad = guard.changed(self.root, before, protect)
        if bad:                       # protected files changed anyway (a non-hook service, a script): undo
            if snap:
                guard.restore(self.root, snap, bad)
            self.state.emit("mc_block", agent=f"n-{aid}", trigger="protect", detail=", ".join(bad)[:300])
            incident(self.state, "protect", f"n-{aid}", "changed protected files: " + ", ".join(bad))
            return False, ("these files are protected (acceptance checks or intent) and were restored: "
                           + ", ".join(bad) + ". Use `arx note defect <path> \"why\"` if one is wrong.")
        ok, why = self.check_done(done, outputs)
        if not ok:
            return ok, why
        diff, changed = verify.node_diff(self.root, snap)
        if verify.wanted(self.mc.get("verify", "auto"), n, final, changed, res.level >= 2):
            tier = n.get("tier") or "standard"
            v = verify.run(self.task, self.state, aid, title, job, (n.get("contract") or {}).get("criteria") or [],
                           outputs, diff, tier)
            if v["verdict"] == "fail":
                return False, "an independent check found:\n" + verify.findings_text(v)
        return True, ""

    def run_fanout(self, n: dict) -> tuple[str, str]:
        jobs = n.get("jobs") or []
        with ThreadPoolExecutor(max(1, min(len(jobs), PARALLEL.get(self.dial, 2)))) as ex:
            res = list(ex.map(lambda kj: self.run_agent_node(
                n, f"{n['id']}-{kj[0] + 1}", kj[1]["task"], kj[1].get("outputs") or [], kj[1].get("done") or {},
                kj[1].get("title") or f"{n.get('title', n['id'])} #{kj[0] + 1}"), enumerate(jobs)))
        ok = sum(1 for s, _ in res if s == "done")
        need = int(n.get("need") or len(jobs))
        notes = "\n".join(f"[job {i + 1}: {s}] {t[-300:]}" for i, (s, t) in enumerate(res))
        return ("done" if ok >= need else "failed"), f"{ok}/{len(jobs)} jobs done\n{notes}"

    def run_loop(self, n: dict) -> tuple[str, str]:
        from .cli import _apply_overrides
        from .config import find_task
        from .orchestrator import Orchestrator
        orch = Orchestrator(self.task, self.state)
        if not (self.root / CONFIG_NAME).exists():
            if not orch.setup(n["task"]):
                return "failed", "intake could not build an evaluator for the loop"
        task = find_task(self.root)
        _apply_overrides(task, self.ov)
        if n.get("patience"):
            task.cfg["loop"]["patience"] = int(n["patience"])
        orch.task = task
        before = self.state["cost_usd"] or 0.0
        orch.run(int(n["generations"]) if n.get("generations") else None)
        self.add_cost(n["id"], float(self.state["cost_usd"] or 0.0) - float(before))
        stop = self.state.dir / "STOP"
        if stop.exists() and stop.read_text().startswith("lead"):
            stop.unlink()                        # the lead stopped the loop, not the task
        self.state["phase"] = "running"
        gens = int(self.state["generation"] or 0)
        return "done", (f"loop ended after {gens} generation(s); champion "
                        f"{str(self.state['champion'] or '')[:10]}, score {self.state['score']}")

    def run_branch(self, n: dict) -> tuple[str, str]:
        chosen: list[str] = []
        rule_txt = ""
        for rule in n.get("when") or []:
            hit = False
            if rule.get("command"):
                try:
                    hit = subprocess.run(rule["command"], shell=True, cwd=self.root, capture_output=True,
                                         timeout=CHECK_TIMEOUT).returncode == 0
                except subprocess.TimeoutExpired:
                    hit = False
            elif rule.get("file"):
                hit = (self.root / rule["file"]).exists()
            elif rule.get("else"):
                hit = True
            if hit:
                chosen = list(rule.get("goto") or [])
                rule_txt = rule.get("command") or rule.get("file") or "else"
                break
        others = {g for r in n.get("when") or [] for g in r.get("goto") or []} - set(chosen)
        self.state["skip"] = sorted(set(self.state["skip"] or []) | others)
        return "done", f"took {', '.join(chosen) or 'no branch'} ({rule_txt})"

    def run_human(self, n: dict) -> tuple[str, str]:
        qdir, adir = self.state.dir / "questions", self.state.dir / "answers"
        qdir.mkdir(exist_ok=True)
        adir.mkdir(exist_ok=True)
        ans = adir / f"{n['id']}.txt"
        (qdir / f"{n['id']}.json").write_text(json.dumps({
            "id": n["id"], "question": n.get("question", ""), "options": n.get("options") or [],
            "default": n.get("default", ""), "asked_at": time.time()}))
        self.state.emit("needs_human", text=f"{n['id']}: {n.get('question', '')} "
                                            f"(answer with: arx task answer {n['id']} \"...\")",
                             node=n["id"], options=n.get("options") or [])
        deadline = time.time() + float(n.get("timeout_min") or 60) * 60
        while not ans.exists() and time.time() < deadline and not self.state.stop_requested():
            time.sleep(2)
        if not ans.exists():
            ans.write_text(str(n.get("default", "")))
            return "done", f"no answer in time; used the default: {n.get('default', '')}"
        return "done", f"you answered: {ans.read_text().strip()}"


def answer(state_dir: Path, nid: str, text: str) -> None:
    if nid.lower() in ("intent", "redteam"):      # the setup questions (State.ask)
        Path(state_dir, f"{nid.upper()}_ANSWER").write_text(text.strip() + "\n")
        return
    d = Path(state_dir) / "answers"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{nid}.txt").write_text(text.strip() + "\n")

