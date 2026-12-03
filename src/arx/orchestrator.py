"""The autoresearch loop.

setup:   intake (research + evaluator + brief) -> doctor (mechanical) -> calibrate
         -> red-team -> harden -> base commit
loop:    per generation
         1. lead/ideator  : profile champion, research, update INSIGHTS, maybe add
                            shared infra (deps, tools, skills); emits K diverse ideas
         2. workers (xK)  : parallel, isolated worktrees, dev-eval tools, compaction
         3. cascade       : smoke eval (crash filter)
         4. gate A        : fresh seeds, paired vs champion, significance + per-profile guard
         5. merge         : if >=2 winners, port complementary ideas onto the best
         6. gate B        : *new* fresh seeds for finalists (beats winner's curse)
         7. promote       : best confirmed winner, or a code-deleting tie (simplicity)
         8. journal       : every attempt, its numbers and its learnings -> next ideator
"""
from __future__ import annotations

import json
import random
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path

import threading
import traceback

from . import gitops, presets, profile, providers, usage
from .agents import NUDGE, run_agent
from .config import CONFIG_NAME, Task, find_task, protected_patterns
from .doctor import calibrate, doctor
from .evaluator import fmt_delta, fresh_seeds, paired, run_matrix
from .metacog import append as mc_append, conf as mc_conf, guard, mdir
from .metacog.detect import MEASURE_RX
from .state import State

FALLBACK_IDEAS = [
    ("Attack the weakest profile", "exploit", "Find the workload profile / case type where the champion loses most and fix it."),
    ("Better core algorithm", "explore", "Replace the core approach with a stronger known algorithm from RESEARCH.md."),
    ("Tune and simplify", "exploit", "Tune constants/heuristics with measurements; delete code that doesn't pay for itself."),
    ("Speed for quality", "explore", "Make the solution faster, then spend the saved budget on more search/quality."),
    ("Combine near-misses", "exploit", "Combine ideas from near-miss attempts in the journal."),
    ("Fresh literature idea", "explore", "Search the web for a technique not yet tried and implement it."),
]


DIAG_SCOPE = {
    "agent": "An agent run failed. cwd is that agent's worktree with its partial work; its transcript "
             "is in the state dir under agents/. Find out why. If its code changes are salvageable, make "
             "them correct (keep the agent's idea; don't start new ones) and verify with `arx "
             "compare`. If the environment is broken, fix it (record new deps in {DEPS}).",
    "crash": "A candidate crashed in evaluation. cwd is a worktree at that candidate. Fix the bug(s) in the "
             "editable code while preserving the candidate's idea; verify `arx eval --n 3` passes "
             "on every profile, then `arx compare --n 5`.",
    "env": "The environment setup command from arx.toml failed. Fix the environment (toolchains, "
           "packages, the dependency file {DEPS}); do not modify the evaluator or the solution. Verify by "
           "re-running the setup command.",
    "eval": "The evaluator failed on the champion, which previously worked. Decide whether the environment "
            "broke (fix it) or the evaluator has a genuine bug (e.g. crashes on rare inputs). You may fix a "
            "genuine evaluator crash here, preserving its semantics exactly; verify with `arx doctor`.",
    "harness": "The orchestrator raised an exception (traceback above). You cannot change the harness code. "
               "Inspect and repair the workspace (git worktrees/branches/locks, disk space, permissions, "
               "corrupted files in the state dir) so the loop can continue; action=stop if impossible.",
    "setup": "Setup could not produce a valid task: `arx doctor` keeps failing. Fix the failing "
             "checks directly (evaluator, TASK.md, arx.toml, baseline, environment) and verify "
             "`arx doctor` passes.",
}


ASK_S = 600     # unattended questions (red-team, intent card) continue on their default after this
LESSONS_RULE = ("Mark every lesson you add or change with \"[candidate]\" at the start of its line: it is "
                "unverified until later runs that use it do no worse. Keep the marks on existing candidates.")


def prompt(name: str, **kw) -> str:
    text = resources.files("arx").joinpath(f"prompts/{name}.md").read_text()
    kw.setdefault("STEER_NEW", "")
    kw.setdefault("INTENT", "")
    for k, v in kw.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


def _short(s: str, n: int = 160) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


class Orchestrator:
    def __init__(self, task: Task, state: State | None = None):
        self.task = task
        self.state = state or State(task.state_dir)
        self.root = task.root
        self._diag_budget = int(task.cfg["loop"].get("max_diagnostics", 6))
        self._diag_lock = __import__("threading").Lock()

    # ================================================================ helpers
    def emit(self, _event: str, **kw):
        self.state.emit(_event, **kw)

    def phase(self, name: str, detail: str = ""):
        self.state["phase"] = name
        self.emit("phase", phase=name, detail=detail)

    def gate_params(self) -> tuple[int, int]:
        g = self.state["gate"] or {}
        e = self.task.cfg["eval"]
        return int(g.get("gate_n", e["gate_n"])), int(g.get("gate_repeats", e["gate_repeats"]))

    def reload(self):
        self.task = find_task(self.root)

    def _wt(self, name: str) -> Path:
        return self.state.dir / "worktrees" / name

    def _smoke_ok(self, commit: str) -> bool:
        """Smoke-eval a commit. Judge-engine tasks without hard checks have nothing to run
        (same rule as the candidate cascade), so there is nothing that can break."""
        cfg = self.task.cfg
        if self.task.judged and not cfg["eval"]["command"]:
            return True
        smoke = run_matrix(self.task, {"fix": commit}, {p: [x[0]] for p, x in fresh_seeds(self.task, 1).items()},
                           int(cfg["eval"]["smoke_n"]))
        return all(r.ok for rs in smoke["fix"].values() for r in rs)

    TRIAGE = [   # known failures get a fixed action, never an agent
        (usage.LIMIT_RX, "usage limit: waits for the reset (governor)"),
        (__import__("re").compile(r"overloaded|\b(429|529|50[234])\b|ECONNRESET|ETIMEDOUT|network|"
                                  r"temporarily unavailable", __import__("re").I), "transient API/network error: retried"),
        (__import__("re").compile(r"not logged in|invalid api key|authentication|unauthori[sz]ed|/login|"
                                  r"oauth token", __import__("re").I), "authentication: sign in again"),
        (__import__("re").compile(r"^timed out", __import__("re").I), "agent timed out: its partial work is kept"),
        (__import__("re").compile(r"run budget exhausted|stopped while waiting", __import__("re").I), "budget or stop"),
    ]

    def triage(self, kind: str, subject: str, details: str) -> dict | None:
        """Rule-based triage before any diagnostics agent (most failures are mechanical)."""
        if kind not in ("agent", "harness"):
            return None
        text = f"{subject}\n{str(details)[:4000]}"
        for rx, what in self.TRIAGE:
            if rx.search(text):
                rep = {"action": "skip", "diagnosis": what, "triaged": True}
                if what.startswith("authentication"):
                    rep["needs_human"] = "Agents cannot authenticate: run `claude` and sign in again."
                    self.state.write_text("NEEDS_HUMAN.md", f"[{time.ctime()}] {rep['needs_human']}\n")
                self.emit("diagnosis", area=kind, subject=_short(subject, 80), action="skip",
                          text=f"triaged, no agent: {what}", needs_human=rep.get("needs_human", ""))
                return rep
        return None

    def diagnose(self, kind: str, subject: str, details: str, cwd: Path, parent: str | None = None) -> dict:
        """Spin up the specialised diagnostics agent for any failure. Never recursive."""
        st = self.state
        tri = self.triage(kind, subject, details)
        if tri is not None:
            return tri
        with self._diag_lock:
            if self._diag_budget <= 0:
                self.emit("warn", text=f"diagnostics budget exhausted; not diagnosing {kind}: {_short(subject, 80)}")
                return {}
            self._diag_budget -= 1
            n = int(st["diagnoses"] or 0) + 1
            st["diagnoses"] = n
        deps = self.task.cfg["env"].get("deps_file") or "(none)"
        wt = None
        if cwd is None:  # work on a champion worktree; non-solution fixes join the champion line
            wt = cwd = gitops.add_worktree(self.root, self._wt(f"diag-{n}"), f"arx/diag-{n}", parent or st["champion"])
        try:
            res = run_agent(self.task, st, "diagnostics", f"diag-{n}",
                            prompt("diagnostics", KIND=kind, SUBJECT=subject, DETAILS=str(details)[-8000:],
                                   SCOPE=DIAG_SCOPE[kind].replace("{DEPS}", deps), CWD=cwd,
                                   STATE_DIR=st.dir, EDITABLE=", ".join(self.task.cfg["task"]["editable"])),
                            cwd, report_file=".arx_diag.json",
                            env={"ARX_PARENT_COMMIT": parent or st["champion"] or ""},
                            title=f"diagnose {kind}: {_short(subject, 50)}")
            if wt is not None:
                cfg = self.task.cfg
                commit, _ = gitops.commit_paths(wt, ["**"], protected_patterns(cfg) + list(cfg["task"]["editable"]),
                                                f"arx: diagnostics fix ({kind})")
                if commit and self._smoke_ok(commit):
                    old = st["champion"]
                    st["champion"] = commit
                    gitops.set_branch(self.root, "arx/champion", commit)
                    self.emit("infra", files=gitops.changed_files(self.root, old, commit)[:10])
        finally:
            if wt is not None:
                gitops.remove_worktree(self.root, wt)
        rep = res.report or {"action": "skip", "diagnosis": res.error or "diagnostics agent failed"}
        self.emit("diagnosis", area=kind, subject=_short(subject, 80), action=rep.get("action"),
                  text=_short(rep.get("root_cause") or rep.get("diagnosis"), 200),
                  needs_human=rep.get("needs_human", ""))
        if rep.get("needs_human"):
            st.write_text("NEEDS_HUMAN.md", f"[{time.ctime()}] {kind}: {rep['needs_human']}\n")
        return rep

    def env_setup(self, cwd: Path, why: str, _retry: bool = True) -> bool:
        cmd = self.task.cfg["env"].get("setup")
        if not cmd:
            return True
        self.emit("log", text=f"env setup ({why})")
        r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                           env={**__import__("os").environ, "ARX_WORKSPACE": str(self.root)})
        if r.returncode != 0:
            self.emit("warn", text=f"env setup failed ({why}): {_short(r.stderr[-400:], 300)}")
            if _retry:
                rep = self.diagnose("env", f"env setup failed ({why})",
                                    f"$ {cmd}\n{r.stdout[-2000:]}\n{r.stderr[-4000:]}", self.root)
                if rep.get("action") in ("retry", "continue"):
                    return self.env_setup(cwd, why, _retry=False)
        return r.returncode == 0

    # ================================================================ setup
    def redteam_rounds(self) -> int:
        """Red-team is situational: it pays off when the goal can be gamed (a hack, cheat or
        shortcut toward one score), not for general tasks. off | auto | on; auto runs it only
        when intake flags the goal as gameable and the user doesn't decline within 10 minutes."""
        st, s = self.state, self.task.cfg["setup"]
        mode = str(s.get("redteam", "auto")).lower()
        depth = str(s.get("redteam_depth", "agent"))
        rounds = max(1, int(s.get("redteam_rounds") or 1))
        if mode == "off":
            self.emit("log", text="red-team off")
            return 0
        if mode == "auto":
            rep = st["intake"] or {}
            if not rep.get("gameable"):
                self.emit("log", text="red-team skipped: intake found nothing to game (turn it on with --redteam)")
                return 0
            why = _short(rep.get("gameable_why") or "intake flagged the goal as gameable", 200)
            answer = st.ask("REDTEAM", f"red-team? {why}  (y/n in the Steer chat; runs in 10 min if no answer)",
                            ASK_S, kind="redteam_ask").lower()
            if answer.startswith("n"):
                self.emit("log", text="red-team declined")
                return 0
        if depth == "scripted":
            self.emit("log", text="red-team: scripted checks only at this preset (doctor's seed and protection checks)")
            return 0
        return rounds

    def ensure_intent(self, background: bool = False) -> None:
        """Draft the intent card (from intake's report) and get it confirmed: `--intent auto` accepts it
        now; otherwise the user is asked (TUI, Steer chat, phone) and it auto-accepts after the wait.
        In the background the ask overlaps red-team and calibration; generation 1 waits for it."""
        st = self.state
        it = guard.load(st.dir)
        if it is None and st["request"]:
            rep = st["intake"] or {}
            it = guard.save(st.dir, guard.draft(st["request"], rep.get("intent"), bool(rep.get("gameable"))))
        if not it or it.get("confirmed_by"):
            return
        if guard.auto(st):
            guard.confirm(st.dir, "flag")
            return
        if background:
            self._intent = threading.Thread(target=self.ensure_intent, daemon=True)
            self._intent.start()
            return
        wait = float(mc_conf(self.task.cfg).get("intent_wait_s", ASK_S))
        ans = st.ask("INTENT", guard.card(it) + "\nAnswer ok, or send a correction (Steer chat or "
                     "`arx task answer intent \"…\"`).", wait, kind="intent_ask")
        it = guard.confirm(st.dir, "user" if ans else "timeout", ans)
        self.emit("log", text="intent card " + ("confirmed by you" if ans else "auto-accepted (not reviewed)"))

    def setup(self, request: str) -> bool:
        st, root = self.state, self.root
        st["request"] = request
        st["started_at"] = st["started_at"] or time.time()
        s = self.task.cfg["setup"]
        manifest = gitops.git(root, "ls-files")
        manifest = "\n".join("  " + l for l in manifest.splitlines()[:300]) or "  (empty)"
        tmpl = resources.files("arx").joinpath("templates/arx.toml").read_text()

        # ---- 1. intake, verified by doctor (agent's done-condition is re-checked here)
        session, ok = None, False
        if (root / CONFIG_NAME).exists():   # user brought a ready task: verify instead of rebuilding
            try:
                self.reload()
                if not [c for c in doctor(self.task) if c.status == "fail"]:
                    ok = True
                    self.emit("log", text="existing arx.toml passes doctor; skipping intake")
            except Exception as e:
                self.emit("warn", text=f"existing config unusable ({e}); running intake")
        if not ok:
            self.phase("intake", "researching the task and building the evaluator")
        msg = prompt("intake", REQUEST=request, ROOT=root, MANIFEST=manifest, TOML_TEMPLATE=tmpl,
                     LIBRARY=profile.catalog_text())
        for attempt in range(0 if ok else int(s["intake_attempts"])):
            res = run_agent(self.task, st, "intake", f"intake-{attempt+1}", msg, root,
                            report_file=".arx_intake.json", resume=session,
                            title="research + build evaluator")
            session = res.session_id or session
            if res.report:
                st["intake"] = res.report
            if not (root / CONFIG_NAME).exists():
                problems = f"{CONFIG_NAME} was not created."
            else:
                try:
                    self.reload()
                    checks = doctor(self.task)
                    problems = "\n".join(f"✗ {c.name}: {c.detail}" for c in checks if c.status == "fail")
                except Exception as e:  # bad toml etc.
                    problems = f"config error: {e}"
            self.emit("doctor", ok=not problems, text=problems[:2000])
            if not problems:
                ok = True
                break
            msg = ("[harness] `arx doctor` still fails:\n" + problems +
                   "\nFix these, re-run `arx doctor`, and re-write the hand-off file.")
        if not ok and (root / CONFIG_NAME).exists():
            rep = self.diagnose("setup", "doctor still failing after intake", problems, root)
            try:
                self.reload()
                ok = not [c for c in doctor(self.task) if c.status == "fail"]
            except Exception:
                ok = False
        if not ok:
            self.phase("failed", "intake could not produce a valid evaluator (see NEEDS_HUMAN.md / events)")
            return False
        self.ensure_intent(background=True)
        chosen = profile.install_task_skills(self.task.cfg, root)
        if chosen or self.task.cfg["agents"].get("plugins"):
            self.emit("log", text="task skills: " + ", ".join(chosen) + " · plugins: "
                      + ", ".join(self.task.cfg["agents"].get("plugins", [])))
        st["intake_session"] = session
        gitops.ensure_repo(root)
        gitops.commit_all(root, "arx: intake (evaluator, brief, research)")
        self.env_setup(root, "initial")

        # ---- 2. red-team -> harden: off unless asked for, or intake flags a gameable goal
        rounds = self.redteam_rounds()
        for rnd in range(rounds):
            self.phase("redteam", f"round {rnd+1}: trying to cheese the evaluator")
            base = gitops.head(root)
            wt = gitops.add_worktree(root, self._wt(f"redteam-{rnd}"), f"arx/redteam-{rnd}", base)
            res = run_agent(self.task, st, "redteam", f"redteam-{rnd+1}",
                            prompt("redteam", EDITABLE=", ".join(self.task.cfg["task"]["editable"])),
                            wt, report_file=".arx_redteam.json",
                            env={"ARX_PARENT_COMMIT": base}, title="break the evaluator")
            gitops.remove_worktree(root, wt)
            rep = res.report or {}
            st.write_text(f"REDTEAM-{rnd+1}.json", json.dumps(rep, indent=2))
            serious = [x for x in rep.get("exploits", []) if str(x.get("severity", "")).lower() in ("high", "medium")]
            self.emit("redteam", exploits=len(rep.get("exploits", [])), serious=len(serious))
            if not serious and not rep.get("other_issues"):
                break
            self.phase("harden", f"fixing {len(serious)} exploit(s)")
            fix = ("[harness] A red-team agent attacked your evaluator. Report:\n```json\n"
                   + json.dumps(rep, indent=2)[:12000] + "\n```\nFix every high/medium exploit in the "
                   "evaluator (never by making the task easier), address other issues if they are real, "
                   "re-run `arx doctor` until it passes, and re-write the hand-off file.")
            for attempt in range(int(s["intake_attempts"])):
                res = run_agent(self.task, st, "intake", f"harden-{rnd+1}-{attempt+1}", fix, root,
                                report_file=".arx_intake.json", resume=st["intake_session"],
                                title="harden evaluator")
                st["intake_session"] = res.session_id or st["intake_session"]
                self.reload()
                fails = [c for c in doctor(self.task) if c.status == "fail"]
                if not fails:
                    break
                fix = "[harness] doctor fails:\n" + "\n".join(f"✗ {c.name}: {c.detail}" for c in fails)
            gitops.commit_all(root, f"arx: harden evaluator (round {rnd+1})")

        # ---- 3. calibrate the gate
        self.phase("calibrate", "measuring evaluator noise and speed")
        self.reload()
        cx = (st["intake"] or {}).get("judge_complexity")
        if cx and self.task.judged:
            st["judge_complexity"] = max(1, min(3, int(cx)))
        cal = calibrate(self.task, on_progress=lambda p: self.emit("log", text=f"calibrated profile {p}"))
        st["gate"] = cal
        self.emit("calibrated", **{k: v for k, v in cal.items() if k != "profiles"})

        base = gitops.head(root)
        st["base_commit"] = base
        st["engine"] = self.task.cfg["task"]["engine"]
        st["champion"] = base
        st["champion_title"] = "baseline"
        gitops.set_branch(root, "arx/champion", base)
        self.phase("ready", "setup complete")
        return True

    # ================================================================ loop
    def run(self, generations: int | None = None) -> None:
        st, L = self.state, self.task.cfg["loop"]
        if not st["champion"]:
            st["base_commit"] = st["champion"] = gitops.head(self.root)
            gitops.set_branch(self.root, "arx/champion", st["champion"])
        st["started_at"] = st["started_at"] or time.time()
        (st.dir / "STOP").unlink(missing_ok=True)
        gitops.git(self.root, "worktree", "prune", check=False)
        shutil.rmtree(st.dir / "tmp", ignore_errors=True)
        (st.dir / "tmp").mkdir(exist_ok=True)
        self.env_setup(self.root, "resume")
        limit = generations if generations is not None else int(L["generations"])
        done = failures = 0
        t = getattr(self, "_intent", None)
        t.join() if t else self.ensure_intent()
        self._anchor = guard.render(guard.load(st.dir))
        self.phase("running")
        while True:
            why = self._should_stop(done, limit)
            if why:
                if done and self.task.cfg["loop"].get("retrospective", True) and self.retro_worthwhile():
                    self.retrospective()
                try:
                    from .metacog.report import archive
                    archive(st.dir, self.task.name)
                except OSError:
                    pass
                self.phase("stopped", why)
                return
            self.reload_live()
            self._diag_budget = int(self.task.cfg["loop"].get("max_diagnostics", 6))
            five, week = float(self.task.cfg["loop"].get("max_five_hour_pct") or 0), \
                float(self.task.cfg["loop"].get("max_seven_day_pct") or 0)
            on_plan = providers.for_state(self.state.dir).id == providers.DEFAULT
            if on_plan and not usage.wait_until_allowed(self.state, five, week):
                continue                     # stop requested while paused: _should_stop ends the run
            try:
                self.generation()
                failures = 0
            except Exception as e:
                failures += 1
                tb = traceback.format_exc()
                self.emit("warn", text=f"generation crashed: {e}")
                gitops.git(self.root, "worktree", "prune", check=False)
                rep = self.diagnose("harness", f"generation {self.state['generation']} crashed: {e}",
                                    tb + "\n\n$ git status\n" + gitops.git(self.root, "status", "--short", check=False),
                                    self.root)
                if rep.get("action") == "stop" or failures >= 3:
                    self.phase("stopped", f"unrecoverable error: {_short(rep.get('root_cause') or str(e), 120)}")
                    return
            done += 1

    def reload_live(self) -> None:
        """Pick up preset changes from the TUI dial / `arx start --profile` at a generation
        boundary (never mid-agent), and step down one preset while the 5-hour window is above
        70% (auto-downshift), stepping back up after the reset."""
        from .cli import _apply_overrides
        st = self.state
        try:
            ov = json.loads(st.read_text("overrides.json") or "{}")
        except ValueError:
            ov = {}
        chosen = presets.normalize(ov.get("profile") or self.task.cfg["loop"].get("profile"))
        want = chosen
        if self.task.cfg["loop"].get("auto_downshift", True) and ov.get("auto_downshift", True) is not False:
            p5 = usage.pct(usage.read(st.dir))
            if p5 is not None and p5 >= usage.DOWNSHIFT_AT:
                want = presets.step_down(chosen)
        if want != (ov.get("effective_profile") or chosen):
            if want != chosen:
                self.emit("log", text=f"auto-downshift: 5-hour window above {usage.DOWNSHIFT_AT:.0f}%, "
                                      f"running {presets.LABELS[want]} instead of {presets.LABELS[chosen]}")
            else:
                self.emit("log", text=f"back to {presets.LABELS[chosen]}")
        if want != chosen:
            ov["effective_profile"] = want
        else:
            ov.pop("effective_profile", None)
        st.write_text("overrides.json", json.dumps(ov))
        try:
            self.task = find_task(self.root)
            _apply_overrides(self.task, ov)
        except Exception as e:
            self.emit("warn", text=f"could not reload settings: {e}")
        st["profile"] = self.task.cfg["loop"].get("profile")

    def _should_stop(self, done: int, limit: int) -> str:
        st, L = self.state, self.task.cfg["loop"]
        if st.stop_requested():
            return "stop requested"
        if limit and done >= limit:
            return f"completed {done} generation(s)"
        if L["patience"] and st["stagnation"] >= int(L["patience"]):
            return f"no improvement for {st['stagnation']} generations"
        if int(st["ceiling_gens"] or 0) >= 2:
            return f"plateau: workers report a ceiling ({_short(st['ceiling_note'], 100)})"
        if L["max_total_usd"] and st["cost_usd"] >= float(L["max_total_usd"]):
            return f"budget reached (${st['cost_usd']:.2f})"
        if L["max_hours"] and time.time() - st["started_at"] >= float(L["max_hours"]) * 3600:
            return "time limit reached"
        if L.get("target") is not None and st["score"] is not None and not self.task.judged:
            if self.task.sign * (float(st["score"]) - float(L["target"])) >= 0:
                return f"target {L['target']} reached (score {st['score']:.6g})"
        return ""

    # ---------------------------------------------------------------- generation
    def generation(self) -> None:
        st, cfg = self.state, self.task.cfg
        gen = int(st["generation"]) + 1
        st["generation"] = gen
        K = self.workers_for(gen)
        self.emit("gen_start", gen=gen, champion=st["champion"], workers=K, profile=cfg["loop"].get("profile"))
        notes = st.take_steer(gen)
        self._steer_new = ("NEW operator notes for this generation (they take priority):\n"
                           + "\n".join(f"- {n}" for n in notes) + "\n") if notes else ""
        if notes:
            self.emit("steer_delivered", gen=gen, n=len(notes))

        ideas = self.ideate(gen, K)
        champ = st["champion"]
        parents = self.pick_parents(K, champ)

        self.phase("running", f"gen {gen}: {K} workers")
        with ThreadPoolExecutor(K) as ex:
            cands = list(ex.map(lambda a: self.work(gen, *a), zip(range(1, K + 1), ideas, parents)))

        live = [c for c in cands if c["commit"]]
        for c in cands:
            if not c["commit"]:
                c["status"] = "no_change"
        self.ensure_deps(live, champ)

        # ---- cascade 1: smoke (hard checks in the judge engine; skipped if none)
        if live and (not self.task.judged or cfg["eval"]["command"]):
            self.phase("running", f"gen {gen}: smoke test")
            smoke = run_matrix(self.task, {c["id"]: c["commit"] for c in live},
                               {p: [s[0]] for p, s in fresh_seeds(self.task, 1).items()},
                               int(cfg["eval"]["smoke_n"]), trusted=champ)
            for c in live:
                bad = [r for rs in smoke[c["id"]].values() for r in rs if not r.ok]
                if bad:
                    c["status"] = "crash"
                    c["error"] = _short(bad[0].error + " " + bad[0].stderr_tail, 400)
                    c["_crash_detail"] = "\n\n".join(f"[profile {r.profile} seed {r.seed}] {r.error}\n"
                                                      f"stderr:\n{r.stderr_tail}\nstdout:\n{r.stdout_tail}" for r in bad[:3])
            crashed = [c for c in live if c.get("status") == "crash"]
            if crashed:
                with ThreadPoolExecutor(len(crashed)) as ex:
                    list(ex.map(lambda c: self.repair(gen, c), crashed))
            live = [c for c in live if c.get("status") != "crash"]

        # ---- gate A
        winners: list[dict] = []
        if live:
            winners = self.gate(gen, "A", champ, live)

        # ---- merge
        if cfg["loop"]["merge"] and len(winners) >= 2 and self.merge_worthwhile(winners):
            m = self.merge(gen, winners)
            if m:
                cands.append(m)
                if cfg["eval"]["confirm"]:
                    winners.insert(0, m)      # judged on gate B with the rest
                elif self.gate(gen, "A", champ, [m]):
                    winners.insert(0, m)

        # ---- gate B (confirmation) + promotion
        promoted = self.confirm_and_promote(gen, champ, winners, live)

        st["last_promoted"] = bool(promoted)
        # plateau signal: a worker that found the goal capped says so; two generations in a row stop
        ceil = [_short(c.get("report", {}).get("ceiling"), 160) for c in cands
                if isinstance(c.get("report"), dict) and str(c["report"].get("ceiling") or "").strip()
                and self.ceiling_backed(c["report"])]
        st["ceiling_gens"] = 0 if promoted or not ceil else int(st["ceiling_gens"] or 0) + 1
        if ceil:
            st["ceiling_note"] = ceil[0]
            self.emit("log", text=f"gen {gen}: worker reports a ceiling: {ceil[0]}")
        if promoted:
            st["stagnation"] = 0
        elif not cands or not all(c.get("limited") for c in cands):
            st["stagnation"] = int(st["stagnation"] or 0) + 1
        else:   # every worker hit the usage limit: nothing was tried, so it is not stagnation
            self.emit("log", text=f"gen {gen}: no worker ran (usage limit); not counted toward patience")
        for c in cands:
            st.journal_add({k: v for k, v in c.items() if k not in ("wt",)})
        self.write_journal_md()
        self.emit("gen_end", gen=gen, promoted=bool(promoted), champion=st["champion"])

    def ceiling_backed(self, rep: dict) -> bool:
        """A ceiling claim stops the task on the second report, so it must cite runs that exist."""
        runs = [r for r in rep.get("ceiling_runs") or [] if isinstance(r, str) and r.strip()]
        return any((self.state.dir / "runs" / f"{r.strip()}.json").exists() for r in runs)

    def workers_for(self, gen: int) -> int:
        """Adaptive width: sequential refinement wins on easy steps, breadth when stuck.
        1 (workers_min) while each generation promotes, the preset's default otherwise,
        workers_max after 2 stale generations."""
        L, st = self.task.cfg["loop"], self.state
        k, lo, hi = int(L["workers"]), int(L.get("workers_min") or 1), int(L.get("workers_max") or L["workers"])
        lo, hi = min(lo, k), max(hi, k)
        if gen > 1 and int(st["stagnation"] or 0) >= 2:
            return hi
        if gen > 1 and st["last_promoted"]:
            return lo
        return k

    def lead_due(self, gen: int) -> bool:
        policy = str(self.task.cfg["loop"].get("lead") or "always")
        stale = int(self.state["stagnation"] or 0)
        if policy == "always":
            return True
        if policy == "first":
            return gen == 1
        if policy == "every_2":
            return gen == 1 or gen % 2 == 1 or stale >= 2
        return gen == 1 or (stale >= 2 and stale % 2 == 0)     # first_and_stuck

    def apply_insights(self, rep: dict) -> None:
        """INSIGHTS.md is updated by delta (append / drop lines), never rewritten whole:
        rewrites cost output tokens and lose detail over time (ACE)."""
        st = self.state
        if rep.get("insights") and not rep.get("insights_add"):   # an old-style full rewrite
            st.write_text("INSIGHTS.md", rep["insights"])
            return
        lines = st.read_text("INSIGHTS.md").splitlines()
        drop = {str(x).strip() for x in rep.get("insights_drop") or []}
        lines = [l for l in lines if l.strip().lstrip("- ").strip() not in drop and l.strip() not in drop]
        for x in rep.get("insights_add") or []:
            x = " ".join(str(x).split())
            if x and not any(x in l for l in lines):
                lines.append(f"- {x}")
        st.write_text("INSIGHTS.md", "\n".join(lines[-80:]) + "\n")

    def plan(self, gen: int, K: int) -> list[dict]:
        """A cheap planner call (no worktree, no web) for generations that don't need the lead."""
        st = self.state
        d = st.dir / "tmp" / f"planner-g{gen}"
        d.mkdir(parents=True, exist_ok=True)
        research = self.root / "RESEARCH.md"
        if research.exists():
            shutil.copy2(research, d / "RESEARCH.md")
        self.phase("running", f"gen {gen}: planning {K} idea(s)")
        res = run_agent(self.task, st, "planner", f"g{gen}-plan",
                        prompt("planner", GEN=gen, K=K, STATE_DIR=st.dir, STAGNATION=st["stagnation"] or 0,
                               STEER_NEW=getattr(self, "_steer_new", "")),
                        d, report_file=".arx_ideas.json", title="plan next ideas")
        shutil.rmtree(d, ignore_errors=True)
        rep = res.report or {}
        self.apply_insights(rep)
        return [i for i in rep.get("ideas", []) if isinstance(i, dict) and i.get("title")]

    # ---------------------------------------------------------------- 1. ideate
    def ideate(self, gen: int, K: int) -> list[dict]:
        st, cfg = self.state, self.task.cfg
        ideas: list[dict] = []
        if cfg["loop"]["ideator"] and not self.lead_due(gen):
            ideas = self.plan(gen, K)
        elif cfg["loop"]["ideator"]:
            self.phase("running", f"gen {gen}: research lead planning")
            champ = st["champion"]
            wt = gitops.add_worktree(self.root, self._wt(f"g{gen:03d}-lead"), f"arx/g{gen:03d}-lead", champ)
            ctx = cfg["task"].get("context") or []
            res = run_agent(self.task, st, "ideator", f"g{gen}-lead",
                            prompt("ideator", GEN=gen, K=K, STATE_DIR=st.dir,
                                   STAGNATION=st["stagnation"] or 0,
                                   INFRA=", ".join(cfg["env"]["infra"]),
                                   DEPS=cfg["env"].get("deps_file") or "(none)",
                                   CONTEXT=("- Extra context to consult: " + ", ".join(ctx)) if ctx else "",
                                   STEER_NEW=getattr(self, "_steer_new", "")),
                            wt, report_file=".arx_ideas.json",
                            env={"ARX_PARENT_COMMIT": champ}, title="profile, research, plan")
            rep = res.report or {}
            self.apply_insights(rep)
            ideas = [i for i in rep.get("ideas", []) if isinstance(i, dict) and i.get("title")]
            self.commit_infra(gen, wt, champ)
            gitops.remove_worktree(self.root, wt)
        fb = [dict(title=t, kind=k, hypothesis=h, plan=h) for t, k, h in FALLBACK_IDEAS]
        random.shuffle(fb)
        while len(ideas) < K:
            ideas.append(fb[len(ideas) % len(fb)])
        self.emit("ideas", gen=gen, ideas=[_short(i["title"], 60) for i in ideas[:K]])
        return ideas[:K]

    def commit_infra(self, gen: int, wt: Path, champ: str) -> None:
        """Shared infrastructure the lead added (deps, tools, skills, research notes)
        joins the champion line — never the evaluator or the solution."""
        cfg = self.task.cfg
        include = list(cfg["env"]["infra"]) + ([cfg["env"]["deps_file"]] if cfg["env"].get("deps_file") else [])
        exclude = protected_patterns(cfg) + [p for p in cfg["task"]["editable"] if p != cfg["env"].get("deps_file")]
        entry = next((t for t in cfg["eval"]["command"].split() if (self.root / t).is_file()), None)
        if entry:
            exclude.append(entry)
            if str(Path(entry).parent) != ".":
                exclude.append(str(Path(entry).parent) + "/**")
        commit, _ = gitops.commit_paths(wt, include, exclude, f"arx: g{gen} lead infra")
        if not commit:
            return
        if cfg["env"].get("deps_file") and cfg["env"]["deps_file"] in gitops.changed_files(self.root, champ, commit):
            self.env_setup(wt, "lead added dependencies")
        if self._smoke_ok(commit):
            self.state["champion"] = commit
            gitops.set_branch(self.root, "arx/champion", commit)
            files = gitops.changed_files(self.root, champ, commit)
            self.emit("infra", gen=gen, files=files[:10])
        else:
            self.emit("warn", text="lead's infra changes broke the smoke eval; discarded")

    # ---------------------------------------------------------------- parents
    def pick_parents(self, K: int, champ: str) -> list[str]:
        frac = float(self.task.cfg["loop"]["explore_frac"])
        near = [j for j in self.state.journal()[-60:]
                if j.get("status") == "near_miss" and j.get("commit")]
        children = {}
        for j in self.state.journal():
            children[j.get("parent")] = children.get(j.get("parent"), 0) + 1
        near.sort(key=lambda j: (children.get(j["commit"], 0), -(j.get("gateA", {}).get("mean") or 0)))
        n_explore = min(len(near), int(round(K * frac)))
        return [near[i]["commit"] for i in range(n_explore)] + [champ] * (K - n_explore)

    # ---------------------------------------------------------------- 2. work
    def work(self, gen: int, i: int, idea: dict, parent: str) -> dict:
        st, cfg = self.state, self.task.cfg
        aid = f"g{gen}-w{i}"
        c = {"id": aid, "gen": gen, "parent": parent, "idea": idea, "commit": None,
             "status": "pending", "t": time.time()}
        wt = None
        try:
            wt = gitops.add_worktree(self.root, self._wt(f"g{gen:03d}-w{i}"), f"arx/g{gen:03d}-w{i}", parent)
            res = run_agent(self.task, st, "worker", aid,
                            prompt("worker", AGENT=aid, GEN=gen, PARENT=gitops.short(parent),
                                   TITLE=idea.get("title", ""), HYPOTHESIS=idea.get("hypothesis", ""),
                                   PLAN=idea.get("plan", ""), STATE_DIR=st.dir,
                                   EDITABLE=", ".join(cfg["task"]["editable"]),
                                   DEPS=cfg["env"].get("deps_file") or "(none)",
                                   STEER_NEW=getattr(self, "_steer_new", ""),
                                   INTENT=getattr(self, "_anchor", "")),
                            wt, report_file=".arx_report.json",
                            env={"ARX_PARENT_COMMIT": parent}, title=idea.get("title", ""),
                            mc={"nudge": True, "anchor": getattr(self, "_anchor", "")})
            rep0 = res.report or {}
            max_turns = int(self.task.agent_cfg("worker").get("max_turns", 150))
            if (res.ok and res.session_id and not res.hooked and not res.stuck   # else the Stop hook nudged in-session
                    and res.measurements < 2 and res.turns < max_turns // 4
                    and str(rep0.get("result", "")).lower() != "improved"):
                self.emit("agent_action", agent=aid, text="↻ nudged: measured too little before giving up")
                more = run_agent(self.task, st, "worker", aid, NUDGE, wt, report_file=".arx_report.json",
                                 env={"ARX_PARENT_COMMIT": parent}, resume=res.session_id,
                                 title=idea.get("title", ""))
                more.cost += res.cost
                more.turns += res.turns
                more.measurements += res.measurements
                more.report = more.report or rep0 or None
                res = more
            c["limited"] = res.limited
            if res.stuck:
                c["stuck"] = res.stuck     # metacognition ended it: a lost worker, not a harness failure
            elif not res.ok and not res.limited:
                d = self.diagnose("agent", f"worker {aid} failed: {_short(res.error, 120)}",
                                  f"error: {res.error}\nlast message: {res.text[-2000:]}\n"
                                  f"transcript: {st.dir / 'agents' / (aid + '.jsonl')}", wt, parent)
                c["diagnosis"] = d
            rep = res.report or {}
            c.update(report=rep, cost=res.cost, turns=res.turns, compactions=res.compactions,
                     agent_error=res.error)
            commit, left = gitops.commit_editable(wt, cfg, f"{aid}: {_short(rep.get('title') or idea.get('title'), 70)}")
            c["commit"], c["ignored_changes"] = commit, left[:20]
            if commit:
                c["lines"] = gitops.numstat(self.root, parent, commit)
        except Exception as e:  # one broken worker must never kill the generation
            c["status"], c["error"] = "error", _short(str(e), 300)
            self.emit("warn", text=f"{aid}: {e}")
        finally:
            if wt is not None:
                gitops.remove_worktree(self.root, wt)
        return c

    def repair(self, gen: int, c: dict) -> None:
        """Diagnostics agent fixes a crashing candidate (bug, not idea), then re-smoke it."""
        cfg = self.task.cfg
        wt = gitops.add_worktree(self.root, self._wt(f"g{gen:03d}-fix-{c['id']}"), f"arx/g{gen:03d}-fix-{c['id']}",
                                 c["commit"])
        try:
            rep = self.diagnose("crash", f"candidate {c['id']} ({_short(c['idea'].get('title'), 60)}) crashed",
                                c.pop("_crash_detail", c.get("error", "")), wt, c["commit"])
            fixed, _ = gitops.commit_editable(wt, cfg, f"{c['id']}: diagnostics fix")
        finally:
            gitops.remove_worktree(self.root, wt)
        c["diagnosis"] = rep
        if not fixed:
            return
        smoke = run_matrix(self.task, {"fix": fixed}, {p: [s[0]] for p, s in fresh_seeds(self.task, 1).items()},
                           int(cfg["eval"]["smoke_n"]), trusted=self.state["champion"])
        if all(r.ok for rs in smoke["fix"].values() for r in rs):
            c["commit"], c["status"], c["repaired"] = fixed, "pending", True
            c["lines"] = gitops.numstat(self.root, c["parent"], fixed)
            self.emit("log", text=f"{c['id']} repaired by diagnostics")

    def ensure_deps(self, cands: list[dict], champ: str) -> None:
        deps = self.task.cfg["env"].get("deps_file")
        if not deps:
            return
        for c in cands:
            if deps in gitops.changed_files(self.root, c["parent"], c["commit"]):
                tmp = Path(__import__("tempfile").mkdtemp(dir=self.state.dir / "tmp"))
                gitops.export_commit(self.root, c["commit"], tmp)
                self.env_setup(tmp, f"{c['id']} added dependencies")
                shutil.rmtree(tmp, ignore_errors=True)

    # ---------------------------------------------------------------- 4. gate
    def _abs_score(self, results: dict) -> float | None:
        """Weighted absolute score (the evaluator's own units) from one source's gate runs."""
        num = den = 0.0
        for prof, w in self.task.profiles.items():
            ok = [r.score for r in results.get(prof, []) if r is not None and r.ok]
            if ok:
                num += w * sum(ok) / len(ok); den += w
        return num / den if den else None

    def judge_gate(self, gen: int, tag: str, champ: str, cands: list[dict]) -> list[dict]:
        from . import judge
        start, top, _ = judge.panels(self.task, self.state)
        span = f"{start}" if start == top else f"{start}→{top}"
        self.phase("running", f"gen {gen}: gate {tag} ({len(cands)} candidates × {span} blind judges)")

        def one(c):
            tag_c = f"g{gen}{tag}-{c['id'].split('-')[-1]}"
            samples, verdicts = judge.judge_pair(self.task, self.state, champ, c["commit"], start, tag_c,
                                                 trusted=champ)
            # add judges two at a time only while the verdict could still flip
            while len(verdicts) < top and not judge.decisive(self.task, samples):
                more_s, more_v = judge.judge_pair(self.task, self.state, champ, c["commit"],
                                                  min(2, top - len(verdicts)), tag_c, trusted=champ,
                                                  start_index=len(verdicts))
                samples, verdicts = samples + more_s, verdicts + more_v
                if not more_v:
                    break
            s = judge.stats(self.task, samples)
            s["summaries"] = [_short(v.get("summary"), 160) for v in verdicts if v.get("summary")]
            return c, s
        winners = []
        with ThreadPoolExecutor(max(1, len(cands))) as ex:
            for c, s in ex.map(one, cands):
                c[f"gate{tag}"] = s
                if tag == "A":
                    c["status"] = "win" if s["verdict"] == "win" else s["verdict"]
                self.emit("gate", gate=tag, cand=c["id"], title=_short((c.get("report") or {}).get("title")
                                                                         or c["idea"].get("title"), 60),
                          mean=s["mean"], se=s["se"], verdict=s["verdict"])
                if s["verdict"] == "win":
                    winners.append(c)
        winners.sort(key=lambda c: c[f"gate{tag}"]["mean"], reverse=True)
        return winners

    def gate(self, gen: int, tag: str, champ: str, cands: list[dict]) -> list[dict]:
        if self.task.judged:
            return self.judge_gate(gen, tag, champ, cands)
        n, reps = self.gate_params()
        self.phase("running", f"gen {gen}: gate {tag} ({len(cands)} candidates × {n}×{reps} cases/profile)")
        seeds = fresh_seeds(self.task, reps)
        total = [0]

        def prog(done, tot, name, r):
            total[0] = tot
            self.emit("eval_progress", gate=tag, done=done, total=tot)

        mat = run_matrix(self.task, {"__champion__": champ, **{c["id"]: c["commit"] for c in cands}},
                         seeds, n, on_progress=prog, trusted=champ)
        self.state["score"] = self._abs_score(mat["__champion__"])
        champ_bad = [r for rs in mat["__champion__"].values() for r in rs if not r.ok]
        if champ_bad:
            r = champ_bad[0]
            self.diagnose("eval", f"evaluator failed on the champion at gate {tag}",
                          f"[profile {r.profile} seed {r.seed} n {r.n}] {r.error}\nstderr:\n{r.stderr_tail}\n"
                          f"stdout:\n{r.stdout_tail}", None, champ)
        winners = []
        for c in cands:
            s = paired(self.task, mat["__champion__"], mat[c["id"]])
            s["abs"] = self._abs_score(mat[c["id"]])
            c[f"gate{tag}"] = s
            if tag == "A":
                c["status"] = "win" if s["verdict"] == "win" else s["verdict"].split(":")[0]
                self.pair_prediction(c, s)
            self.emit("gate", gate=tag, cand=c["id"], title=_short((c.get("report") or {}).get("title")
                                                                     or c["idea"].get("title"), 60),
                      mean=s["mean"], se=s["se"], verdict=s["verdict"])
            if s["verdict"] == "win":
                winners.append(c)
        winners.sort(key=lambda c: c[f"gate{tag}"]["mean"], reverse=True)
        return winners

    def pair_prediction(self, c: dict, s: dict) -> None:
        """Free calibration data: the worker's claim (dev delta, p_gate_win) and the idea's
        prediction, paired with what gate A measured on unseen cases."""
        rep = c.get("report") or {}
        m = MEASURE_RX.search("overall " + str(rep.get("dev_delta") or ""))
        try:
            p = float(rep["p_gate_win"]) if rep.get("p_gate_win") not in (None, "") else None
        except (TypeError, ValueError):
            p = None
        role = "merger" if c["idea"].get("kind") == "merge" else "worker"
        mean = s.get("mean")
        mc_append(mdir(self.state.dir) / "predictions.jsonl", {
            "t": time.time(), "kind": "gate", "agent": c["id"], "role": role,
            "model": self.task.agent_cfg(role).get("model", ""), "claimed": float(m.group(1)) if m else None,
            "p_win": p, "predicts": c["idea"].get("predicts"), "delta": mean * 100 if mean is not None else None,
            "se": (s.get("se") or 0) * 100, "won": s["verdict"] == "win"})

    # ---------------------------------------------------------------- 5. merge
    def merge_worthwhile(self, winners: list[dict]) -> bool:
        """Porting diffs only pays when the winners improve different profiles: overlapping
        gains rarely stack. With a single profile (or the judge engine) only Thorough/Max merge."""
        profiles = list(self.task.profiles)
        if len(profiles) < 2 or self.task.judged:
            return self.task.cfg["loop"].get("profile") in ("thorough", "max", "custom")

        def best(c):
            ps = (c.get("gateA") or {}).get("profiles") or {}
            return max(ps, key=lambda p: (ps[p] or {}).get("mean") or 0, default=None)
        return len({best(w) for w in winners[:4]}) > 1

    def merge(self, gen: int, winners: list[dict]) -> dict | None:
        st, cfg = self.state, self.task.cfg
        best, others = winners[0], winners[1:4]
        aid = f"g{gen}-merge"
        blocks = []
        for w in others:
            rep = w.get("report") or {}
            blocks.append(f"### {w['id']}: {rep.get('title') or w['idea'].get('title')} "
                          f"(gate A {fmt_delta(w['gateA']['mean'], w['gateA']['se'])})\n"
                          f"Summary: {rep.get('summary', '')}\n```diff\n"
                          f"{gitops.diff(self.root, w['parent'], w['commit'], 12000)}\n```")
        c = {"id": aid, "gen": gen, "parent": best["commit"], "commit": None, "status": "pending",
             "idea": {"title": "merge of " + ", ".join(w["id"] for w in winners[:4]), "kind": "merge"}}
        wt = gitops.add_worktree(self.root, self._wt(f"g{gen:03d}-merge"), f"arx/g{gen:03d}-merge", best["commit"])
        try:
            res = run_agent(self.task, st, "merger", aid,
                            prompt("merger", GEN=gen, BEST=f"{best['id']} ({gitops.short(best['commit'])})",
                                   WINNERS="\n\n".join(blocks), EDITABLE=", ".join(cfg["task"]["editable"])),
                            wt, report_file=".arx_report.json",
                            env={"ARX_PARENT_COMMIT": best["commit"]}, title=c["idea"]["title"])
            c.update(report=res.report or {}, cost=res.cost, turns=res.turns)
            c["commit"], _ = gitops.commit_editable(wt, cfg, f"{aid}: merge")
        finally:
            gitops.remove_worktree(self.root, wt)
        if not c["commit"]:
            c["status"] = "no_change"
            return None
        c["lines"] = gitops.numstat(self.root, best["parent"], c["commit"])
        c["status"] = "merge"
        return c

    # ---------------------------------------------------------------- 6/7. confirm + promote
    def confirm_and_promote(self, gen: int, champ: str, winners: list[dict], live: list[dict]) -> dict | None:
        st, L, E = self.state, self.task.cfg["loop"], self.task.cfg["eval"]
        # Simplicity: equal-or-better score with net code deletion.
        simpler = []
        if L["simplicity"]:
            simpler = [c for c in live if c.get("status") == "near_miss"
                       and c["gateA"]["mean"] >= 0 and (c.get("lines") or (0, 0))[0] < (c.get("lines") or (0, 0))[1]]
        finalists = winners[:3] + [c for c in simpler[:1] if c not in winners]
        if not finalists:
            return None
        if E["confirm"]:
            self.gate(gen, "B", champ, finalists)
            confirmed = [c for c in finalists if c.get("gateB", {}).get("verdict") == "win"
                         and (c.get("status") in ("win", "merge"))]
            key = "gateB"
        else:
            confirmed = [c for c in finalists if c.get("status") in ("win", "merge")]
            key = "gateA"
        choice = max(confirmed, key=lambda c: c[key]["mean"], default=None)
        kind = "improvement"
        if choice is None and simpler:
            ok = [c for c in simpler if c in finalists and c.get(key, {}).get("mean", -1) >= 0]
            choice = ok[0] if ok else None
            kind = "simplification"
        for c in finalists:
            if c is not choice and c.get("status") in ("win", "merge"):
                c["status"] = "unconfirmed" if key == "gateB" else c["status"]
        if choice is None:
            return None
        gain = max(0.0, choice[key]["mean"]) if kind == "improvement" and not self.task.judged else 0.0
        choice["status"] = "promoted"
        st["champion"] = choice["commit"]
        if choice[key].get("abs") is not None:
            st["score"] = choice[key]["abs"]
        st["champion_title"] = _short((choice.get("report") or {}).get("title") or choice["idea"].get("title"), 80)
        st["promotions"] = int(st["promotions"] or 0) + 1
        st["cum_gain"] = (1 + float(st["cum_gain"] or 0)) * (1 + gain) - 1
        hist = st["history"] or []
        hist.append({"gen": gen, "commit": choice["commit"], "id": choice["id"], "kind": kind,
                     "delta": choice[key]["mean"], "se": choice[key]["se"], "cum_gain": st["cum_gain"],
                     "title": st["champion_title"], "t": time.time()})
        st["history"] = hist
        gitops.set_branch(self.root, "arx/champion", choice["commit"])
        self.emit("promote", gen=gen, cand=choice["id"], how=kind, mean=choice[key]["mean"],
                  se=choice[key]["se"], title=st["champion_title"], cum_gain=st["cum_gain"])
        return choice

    # ---------------------------------------------------------------- cross-run learning
    def retro_worthwhile(self) -> bool:
        """Only distill a skill when there is something to learn: a promotion, or a failure
        the diagnostics or triage had not seen before (usage-limit failures teach nothing)."""
        st = self.state
        if int(st["promotions"] or 0) > 0:
            return True
        crashes = [j for j in st.journal() if j.get("status") in ("crash", "error") and not j.get("limited")]
        if crashes:
            return True
        self.emit("log", text="retrospective skipped: no promotion and no new kind of failure")
        return False

    def retrospective(self) -> None:
        """Distill transferable lessons into a library skill (Hermes-style learning loop)."""
        from .profile import LEARNED
        st = self.state
        LEARNED.mkdir(parents=True, exist_ok=True)
        quarantine = mc_conf(self.task.cfg).get("lessons", "quarantine") == "quarantine"
        self.phase("retrospective", "distilling lessons into your skill library")
        try:
            res = run_agent(self.task, st, "retro", "retro",
                            prompt("retro", STATE_DIR=st.dir, WORKSPACE=self.root,
                                   BASE=st["base_commit"], CHAMPION=st["champion"], RUN=self.root.name,
                                   STATUS="candidate" if quarantine else "validated", TODAY=time.strftime("%Y-%m-%d"),
                                   REVIEW_BY=time.strftime("%Y-%m-%d", time.localtime(time.time() + 60 * 86400)),
                                   LESSONS_RULE=LESSONS_RULE if quarantine else ""),
                            LEARNED, report_file=".arx_retro.json", title="retrospective")
            rep = res.report or {}
            (LEARNED / ".arx_retro.json").unlink(missing_ok=True)
            if rep.get("action") in ("created", "updated"):
                self.emit("log", text=f"library skill {rep['action']}: {rep.get('skill')}")
                mc_append(profile.HOME / "metacog" / "lessons.jsonl", {
                    "t": time.time(), "skill": rep.get("skill"), "run": self.root.name, "action": rep["action"],
                    "status": "candidate" if quarantine else "validated"})
        except Exception as e:
            self.emit("warn", text=f"retrospective failed: {e}")

    # ---------------------------------------------------------------- 8. journal
    def write_journal_md(self) -> None:
        st = self.state
        rows = st.journal()
        out = [f"# Journal — champion {gitops.short(st['champion'])} ({st['champion_title']}), "
               f"cumulative gain {fmt_delta(st['cum_gain'] or 0, None)}\n",
               "## Champion lineage"]
        for h in st["history"] or []:
            out.append(f"- g{h['gen']} {h['id']} [{h['kind']}] {fmt_delta(h['delta'], h['se'])}: {h['title']}")
        out.append("\n## Attempts (newest first). Δ = paired relative gain vs champion; A/B = gates.")
        for j in reversed(rows[-80:]):
            rep = j.get("report") or {}
            a, b = j.get("gateA") or {}, j.get("gateB") or {}
            out.append(
                f"- **{j['id']}** [{j.get('status')}] {j['idea'].get('kind', '')}: "
                f"{_short(rep.get('title') or j['idea'].get('title'), 90)} | "
                f"A {fmt_delta(a.get('mean'), a.get('se'))} B {fmt_delta(b.get('mean'), b.get('se'))} | "
                f"dev {rep.get('dev_delta', '?')} | lines +{(j.get('lines') or (0, 0))[0]}/-{(j.get('lines') or (0, 0))[1]}"
                + (f"\n  - learnings: {_short(rep.get('learnings'), 300)}" if rep.get("learnings") else "")
                + (f"\n  - error: {_short(j.get('error') or j.get('agent_error'), 200)}"
                   if j.get("error") or j.get("agent_error") else ""))
        st.write_text("JOURNAL.md", "\n".join(out) + "\n")
