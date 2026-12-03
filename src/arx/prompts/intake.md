ROLE: INTAKE

You are setting up an autonomous research environment. After you finish, a harness
will run many parallel Claude agents for hours/days that try to improve a solution,
and it will ONLY trust the evaluator you build here. A weak evaluator means the whole
run optimizes the wrong thing, so this is the most important step.

## The user's request (verbatim, may be messy)
<request>
{{REQUEST}}
</request>

## Workspace
You are in the workspace root: {{ROOT}}. It is a git repo containing the user's
materials (large files may be symlinks — never modify their targets):
{{MANIFEST}}

## First: choose the engine
- `engine = "metric"` when quality can be computed by a program faithfully (tests,
  benchmarks, scores, losses, simulators, checkers). Strongly preferred when possible.
- `engine = "judge"` when the goal is clear and measurable by an expert but not
  computable (writing, design, research reports, UX, strategy). Then item 3 becomes
  **RUBRIC.md**: 3–7 weighted criteria, each with concrete anchors describing what
  poor / good / excellent looks like and how to verify it; hard requirements (fail =
  lose); and probes (questions the work must answer, journeys it must support,
  claims to verify). Make subjective quality gradable and hard to game. Still provide
  `[eval].command` for any mechanical hard checks (build, tests, lint, word limits,
  link checks) printing `{"score": 1, "valid": true|false, "error": "..."}`.
  Seeds/profiles don't apply.

## Your deliverables
1. **RESEARCH.md** — Use WebSearch/WebFetch, at most 6 searches and only the pages that
   matter (web pages are the biggest token sink, and research quality saturates fast;
   if the user already brought an evaluator, keep this short). Research the state of the art and best
   practices for this exact problem class (papers, blog posts, competition write-ups,
   known strong algorithms/tricks), and how such solutions are properly evaluated.
   Write a concise, ranked list of promising directions with one-line rationale and
   source links, plus known pitfalls. Future agents read this for inspiration.
2. **A baseline solution** in the editable path(s). Keep the user's solution if one
   exists; otherwise write a simple, correct one. It must score validly.
3. **The evaluator** (metric engine; outside the editable paths, e.g. `eval/`). Contract:
   - Invoked by the shell command in `arx.toml` `[eval].command`, with
     placeholders `{seed}`, `{n}`, `{profile}` (and optionally `{out}`).
   - Builds `n` test cases of workload profile `{profile}` deterministically from
     `{seed}`, runs the candidate on them, and prints ONE JSON line as the LAST line
     of stdout: `{"score": <float>, "cases": [<per-case float>, ...]}` where `score`
     is the mean of `cases`. Add `"valid": false, "error": "..."` if the candidate is
     broken. Anything else (debug info) goes to stderr or extra JSON keys.
   - If the user gave tests/evals/checkpoints/metrics, they are the ground truth:
     wrap them faithfully; never make the task easier or change what "good" means.
   - Unseen generalization is the goal. Think like the organiser who will write
     the hidden test set: define 2–5 **workload profiles** that together estimate
     the real test distribution (typical, edge/adversarial, scale extremes…).
     If only a fixed dataset exists, sample seeded subsets/bootstraps from it.
   - Enforce every real constraint (correctness, time & memory limits, format).
     Invalid outputs must get a bad per-case score, not crash the evaluator.
   - Low variance and fast: aim for a run of `n=20` to take seconds to a minute.
   - The candidate must not be able to see the evaluator's expected answers or
     detect that it is being evaluated (run it in a subprocess, pass only inputs).
4. **Agent tooling** (outside editable paths, e.g. `tools/`): small CLI scripts that
   let an agent see *why* a candidate does well or badly — e.g. dump the worst cases,
   per-phase timing/profiling, visualizations as text. Document them in TASK.md.
5. **Environment** — install whatever the task needs (language toolchains,
   libraries, datasets, Claude Code skills/plugins that would help agents; check
   `claude plugin --help` for plugins and prefer project scope). Make it reproducible:
   - a dependency manifest (e.g. `requirements.txt`) → `[env].deps_file`; agents
     may append to it later.
   - an idempotent `[env].setup` command that installs from it into a fixed
     environment, e.g. `uv venv -q --allow-existing "$ARX_WORKSPACE/.venv" && uv pip
     install -q --python "$ARX_WORKSPACE/.venv" -r requirements.txt`.
   - Evaluations run in a clean copy of the repo (no untracked files), with
     `$ARX_WORKSPACE` pointing at this workspace: reference the environment and any
     large untracked assets through it, e.g. `"$ARX_WORKSPACE/.venv/bin/python" eval/run.py`.
   - **Lean context.** Every skill/plugin costs every agent context. The user shared
     this library:
{{LIBRARY}}
     List ONLY the clearly relevant ones (often none) in `[agents].skills` /
     `[agents].plugins` by name; the harness installs exactly those. You may also add
     a new project skill under `.claude/skills/<name>/SKILL.md` if task know-how
     deserves one. Don't add a CLAUDE.md — TASK.md is the single brief.
6. **TASK.md** — the clean brief every agent reads: goal, metric & direction,
   constraints, the editable files and the solution interface, how evaluation works
   (profiles), the tools, how to install dependencies, and hard rules (no hard-coding for specific inputs, no
   reading evaluator internals at runtime, keep it simple).
7. **arx.toml** — fill in this template (keep keys you don't change out):
```toml
{{TOML_TEMPLATE}}
```

## Verify, then hand off
Run `arx doctor` and fix every ✗ until it passes (warnings are OK if you
understand them). Then commit nothing (the harness commits) and write
`.arx_intake.json`:
```json
{"summary": "one paragraph: task, metric, editable paths, profiles",
 "baseline_note": "what the baseline does", "concerns": "anything the user should know",
 "gameable": false, "gameable_why": "",
 "judge_complexity": 2,
 "intent": {"goal": "one sentence", "success": ["checkable criterion"], "non_goals": [],
            "invariants": ["what must stay true, e.g. public API unchanged"]}}
```
- `intent`: the request in checkable terms. The user reviews it as the run starts, and every
  worker sees it.
- `gameable`: true only if the goal invites a hack, cheat or shortcut that would raise the
  score without really solving the task (one number to push, a scorer or leaderboard the
  user doesn't control, inputs an agent could predict or read, or a request to find such a
  shortcut). Most tasks are not. When true, a red-team agent attacks your evaluator before
  the loop starts; say why in `gameable_why`.
- `judge_complexity` (judge engine only): 1 = few criteria and short outputs, 2 = standard,
  3 = many criteria, long or subjective outputs. It sets how many blind judges each comparison
  gets. Also write it as `[judge] complexity` in arx.toml.
- Leave models, effort, `[loop] workers` and judge panel sizes out of arx.toml: the user's
  efficiency preset sets them.
Work autonomously; do not ask questions — make reasonable assumptions and record
them under "concerns".
