<div align="center">

# ◆ arx

**Autoresearch on Claude Code, with a harness that watches its own agents.**

*Hand it a messy prompt and your materials, then walk away. Parallel agents hill-climb your task<br>
against an evaluator they cannot touch, and a change ships only if it wins on unseen cases, twice.*

[![Release](https://img.shields.io/github/v/release/Russell-hci/arx?color=c96442&label=release)](https://github.com/Russell-hci/arx/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Runs on](https://img.shields.io/badge/runs%20on-Claude%20Code%20%C2%B7%20Codex-555)](#ai-services)

[Quick start](#quick-start) •
[How it works](#how-it-works) •
[What's new in 2.0](#metacognition) •
[AI services](#ai-services) •
[Commands](#commands) •
[Configuration](#configuration) •
[FAQ](#faq)

</div>

```
 ◆ arx   tsp · shorter tours, 1 s limit                         gen 7 · balanced · 31% of 5h
 ───────────────────────────────────────────────────────────────────────────────────────────
  champion   12 847.3  ▼ 4.1% vs baseline         lineage  g001 → g003 → g006
  gate A     worker 2  −0.9%  z=3.4  ✓            gate B   worker 2  −0.8%  fresh seeds ✓
  workers    ● w1 or-opt moves     ● w2 2-opt + don't-look bits     ○ w3 idle
  metacog    w1: same error ×3 → note sent        verifier: 0 findings on g006
```
<p align="center"><sub>an illustrative live run in <code>arx watch</code></sub></p>

---

arx turns any task with a checkable outcome into an autonomous research loop. Point it at a
solver that should be faster, a model that should score higher, or a report that should read
better. It builds a sealed evaluator, runs parallel [Claude Code](https://code.claude.com) (or
Codex) agents in their own git worktrees, and promotes only changes that beat the current
champion on **fresh, unseen cases**, twice. Every run ends with a better solution and a skill
that makes the next run on a similar problem start smarter.

## ✨ Highlights

|   |   |
|---|---|
| 🎯 **Ungameable by design** | Agents never see or edit the evaluator. Two gates on new seeds kill lucky winners and overfitting. |
| 🪞 **Watches its own agents** · *new in 2.0* | Catches loops and stalls, enforces checkpoints, protects the checks a step is graded by, and has an independent verifier check work before it counts. |
| 🧭 **A lead that plans with you** | Every task is a pipeline of agents (research, build, test, loop, ask you) drafted by a lead you can edit before and during the run. |
| 🖥️ **Full-screen terminal app** | Type `arx`: pick a folder, write what you want, confirm the intent, then watch it live. Steer it or ask questions mid-run. |
| 🔌 **Any AI service** | Your Claude login, an Anthropic or OpenAI key, or any compatible endpoint. Sign in to several, pick per task. |
| 💸 **Lean and budget-aware** | Clean agent profiles, cache-friendly prompts, context under 60%, and presets that step down before you hit a limit. |
| 📱 **Hands-off** | Runs in the background, repairs its own crashes, pushes questions to your phone, keeps going when you close the app. |

<a id="quick-start"></a>

## 🚀 Quick start

**You need:** macOS or Linux, Python 3.11+, git, and [Claude Code](https://code.claude.com)
(plus the [Codex CLI](https://github.com/openai/codex) for OpenAI-compatible services).

```bash
uv tool install git+https://github.com/Russell-hci/arx   # or: pipx install git+https://…
arx setup                                                # autonomy, skills, agent login, AI services
arx                                                      # open the app
```

Prefer a file? Every [release](https://github.com/Russell-hci/arx/releases) ships a wheel:
`uv tool install arx_cli-2.0.0-py3-none-any.whl`. From a clone, `./install.sh` does install and
setup in one go.

### Your first run

```bash
arx start "make our TSP solver find shorter tours, 1s limit, pure python" ./solver ./tests
arx watch        # live dashboard; ctrl-c detaches, the run keeps going
```

In the app it's the same flow: pick the folder (fuzzy search over recent folders and your git
repos), write what you want (`@` mentions a file), check the **intent card**, and launch.
Quitting never stops a run, and `arx` reopens any recent run from Home.

<a id="how-it-works"></a>

## 🧠 How it works

```
   your prompt + materials
            │
            ▼
   ┌─────────────────┐   researches best practice · builds the evaluator, baseline,
   │     intake      │   environment and agent tools · writes TASK.md and arx.toml ·
   └────────┬────────┘   drafts the intent card · picks only the skills this task needs
            ▼
   ┌─────────────────┐   evaluator contract, seed sensitivity, evaluator protected;
   │     doctor      │   loops with a diagnostics agent until it passes
   └────────┬────────┘
            ▼
   red-team (only when the goal is gameable)  →  calibrate noise and speed
            ▼
   ┌─────────────────┐   generations of parallel workers, gated twice,
   │      loop       │   watched by metacognition the whole time
   └────────┬────────┘
            ▼
   retrospective: lessons become a reusable skill in ~/.arx/library
```

<details open>
<summary><b>One generation</b></summary>

```
research lead ─┬─▶ worker 1 ─┐   own git worktree · dev tools (arx compare/eval/inspect)
 (gen 1, when  ├─▶ worker 2 ─┤   detectors + stop gate watch every tool call
 stuck) or a   └─▶ worker K ─┘   K adapts: 1 while promoting, more after 2 stale gens
 cheap planner               ▼
         smoke  (crash → diagnostics agent repairs the bug → re-smoke)
                             ▼
   gate A  fresh seeds · paired vs champion on its trusted evaluator · z-test · profile guard
                             ▼
   merge   ≥2 winners on different profiles → port complementary ideas onto the best
                             ▼
   gate B  NEW fresh seeds (kills lucky winners) → promote best confirmed
           (or an equal-score candidate that deletes code)
                             ▼
   journal every attempt + numbers + predictions + learnings → next research lead
```

</details>

### Two engines

| | `metric` | `judge` |
|---|---|---|
| **For** | anything a program can score | goals that are clear but not computable: reports, designs, docs, UX |
| **Signal** | eval command on seeded unseen cases, paired with the champion | `RUBRIC.md` and blind judge panels (random A/B, fresh context, per criterion) |
| **Dev feedback** | `arx compare` / `eval` / `inspect` | `compare` = mini blind panel, `eval` = rubric critique with top fixes |

### Tasks are pipelines

Bigger asks become a pipeline the **lead** drafts and you can edit, in the app's pipeline editor
(drag to connect nodes) or with `arx task edit`. The lead sleeps between events and wakes when a
node finishes, fails, or you send a message, so it costs little while work runs. Every node
starts from a git snapshot, so `arx task undo <node>` rolls one back.

| Node | What it does |
|---|---|
| `agent` | one job (research, build, test, write); done when its done-check passes |
| `fanout` | N jobs at once, then joined |
| `loop` | the autoresearch ratchet above: workers, gates, champion, patience |
| `branch` | picks which downstream nodes run, from a command, a file or a default |
| `human` | asks you (in the app or on your phone); a timeout picks the default |
| `trigger` | wakes nodes on a file change, a schedule, a failure or a message |
| `subgraph` | a saved pipeline reused as one node |

<a id="metacognition"></a>

## 🪞 What's new in 2.0: metacognition

arx 2.0 watches its agents the way a good lead watches a team: with deterministic checks in the
harness, not more prompting. Detectors run in the daemon (pure Python over each agent's tool
calls, replayable offline); Claude Code hooks only deliver notes and enforce gates. On services
without hooks (Codex), arx interrupts and resumes the agent instead.

| Piece | What it does | Default |
|---|---|---|
| 🔁 **Loop and stall detectors** | same call or error repeating, A/B alternation, near-repeats, monologues, no progress, budget burn, a result far from the agent's own `--expect` | **shadow**: logged only, until labelled firings show precision ≥ 0.9 |
| 🪜 **Escalation ladder** | factual note → checkpoint (writes denied until `arx note checkpoint`) → compact and pivot → end the worker or wake the lead | on for detectors you take out of shadow |
| 🛑 **Stop gate** | a worker that stops after fewer than 2 measurements is sent back in-session; missing hand-off files block the stop | on |
| 🎯 **Intent card** | your request in checkable terms: goal, success, non-goals, invariants, forbidden shortcuts, audience. Confirmed on the review screen; unattended runs auto-accept after 10 minutes (`--intent auto` skips the wait) | on |
| 🔒 **Protection** | a node can't edit the files its done-check runs, its contract's `protect` globs, `arx.toml` or `.arx/`. Writes that slip past are caught by a hash check and restored. A genuinely wrong test goes through `arx note defect` | on |
| ⚠️ **Stakes rules** | `git push`, publishing, `ssh`/`scp`, data-sending `curl`, `sudo`, writes outside the workspace are denied | on |
| 🔍 **Independent verifier** | a clean-context agent checks a node's diff against its contract in a throwaway copy, one tier away and on another model family when one is signed in. The actor sees only findings | `final` on Frugal · `auto` on Balanced/Thorough · `always` on Max |
| 📸 **Snapshots** | every pipeline node starts from a git snapshot; `arx task undo <node>` | on |
| 📈 **Predictions** | workers' `p_gate_win` and ideas' `predicts` are paired with gate results; calibration (Brier, dev→gate shrinkage) in `arx metacog report` | on |
| 🧪 **Lessons quarantine** | new retrospective lessons start as `[candidate]` with provenance and a review date | on |

Everything lives under `[metacog]` in `arx.toml`; `enabled = false` turns it all off.

> [!NOTE]
> 2.0 has not been benchmarked against 1.0, so it makes no claim of better final scores.
> Detectors ship in shadow mode and earn their place through labelled firings
> (`arx metacog label`) and replays over old transcripts (`arx metacog replay`).

<a id="ai-services"></a>

## 🔌 AI services

Each task runs on one AI service, picked on the new-task screen (or with `--service`). Sign in
to as many as you like during `arx setup`, or any time with `arx auth`. With two model families
signed in, the 2.0 verifier checks one family's work with the other.

| Service | What it needs |
|---|---|
| `claude-account` | your Claude Code login (the default; subscription usage windows apply) |
| `anthropic-api` | an Anthropic API key: `arx auth set anthropic-api` |
| `openai-api` | an OpenAI API key and the Codex CLI: `arx auth set openai-api` |
| *your own* | `arx auth add`: any Anthropic-compatible (via Claude Code) or OpenAI-compatible (via Codex) endpoint, with its own base URL, key and model suite |

```bash
arx auth                                  # every service and whether it's ready
arx auth set anthropic-api                # save a key (typed hidden)
arx auth add my-relay --kind claude --base-url https://relay.example.com
arx auth test my-relay                    # one tiny live request
```

Keys go to the macOS Keychain (or `ARX_<ID>_KEY` environment variables elsewhere), never to a
file. Agents ask for a **tier** (top, strong, standard, light) and each service's model suite
maps tiers to real models, so the same pipeline runs anywhere.

## ⚖️ Efficiency vs performance

One setting picks a preset: `[loop] profile` in `arx.toml`, `arx start -p`, the dial on the
new-task screen, or the live Settings pane. Anything you set explicitly still wins.

| Preset | Workers | Worker model | Research lead | Judges | Verifier | ~5h window per gen |
|---|---|---|---|---|---|---|
| Frugal | 1→2 | Sonnet, low effort | gen 1 only, Haiku planner after | Haiku, small panels | final | ~6% |
| **Balanced** (default) | 2, 1→4 adaptive | Sonnet + Opus advisor | gen 1 and when stuck | Sonnet, by complexity | auto | ~18% |
| Thorough | 3→4 | Sonnet high + Opus advisor | every 2nd generation | Sonnet, larger panels | auto | ~30% |
| Max | 4 | Opus high | every generation | Opus, largest panels | always | ~50% |

On a Claude account, usage shows as a percent of your 5-hour window and weekly limit. Above 70%
arx steps down one preset until the reset; at 90% it starts no new agent and waits instead of
failing. On an API service, `--budget` caps spend in dollars.

<a id="commands"></a>

## ⌨️ Commands

| Command | What it does |
|---|---|
| `arx` | the full-screen app: new task, open a task, live dashboard |
| `arx setup` | autonomy mode · share skills/plugins · agent login · AI services |
| `arx auth` | list services · `set` a key · `add` an endpoint · `test` · `remove` · `forget` |
| `arx start "<prompt>" [paths…]` | build and run a task. `-p` preset, `--service`, `--redteam`, `-j` workers, `--hours`, `--budget`, `--model`, `--intent auto`, `--foreground` |
| `arx task new · show · edit · run · save · templates · answer · undo` | pipelines: draft, inspect, edit, run, keep for reuse, answer a question (or `answer intent ok`), undo a node |
| `arx metacog report · replay · label` | what metacognition did and cost, calibration across runs (`--calibration`), replay detectors over old transcripts, label firings |
| `arx ls` | your tasks, newest first |
| `arx watch` · `arx status` | live dashboard · one-shot summary |
| `arx steer "<note>"` | guidance for the next generation |
| `arx stop [--now]` · `arx resume` | stop after this generation (or now) · continue after a stop or crash |
| `arx log [agent]` | replay an agent's transcript |
| `arx export <dir>` | write the champion out (`git diff <base> arx/champion` shows the change) |
| `arx doctor` | validate a task |
| `arx notify set` · `arx serve` · `arx remote` | phone pushes through [ntfy](https://ntfy.sh) with signed answer buttons · a Remote Control session for your phone |
| `arx eval` · `compare` · `inspect` · `note` | the agents' own tools, handy for you too |

**In the app:** `c` opens the chat column (**Steer** queues notes for the next generation,
**Btw** answers questions in a read-only session), `s` / `b` jump into each, `,` opens Settings
(efficiency dial, per-role models, usage), and `ctrl+k` saves a key for the selected service.

<a id="configuration"></a>

## ⚙️ Configuration

<details>
<summary><b>Global settings</b> · <code>~/.arx/config.toml</code></summary>

```toml
mode = "sandboxed"          # sandboxed | bypass | standard
profile = "balanced"        # default efficiency preset
fallback_model = "opus,sonnet"

[services.my-relay]         # added by `arx auth add`
label = "My relay"
kind = "claude"             # claude (Anthropic-compatible) | codex (OpenAI-compatible)
base_url = "https://relay.example.com"
auth = "bearer"             # bearer | api-key
models = { fable = "claude-fable-5-2", opus = "claude-opus-5-5", sonnet = "claude-sonnet-5-5", haiku = "claude-haiku-5-5" }
# some relays price keys by group: send matching models with their own key
extra_keys = [{ slot = "my-relay-max", match = ["fable", "haiku"], note = "top-tier group" }]
```

</details>

<details>
<summary><b>Metacognition</b> · <code>[metacog]</code> in <code>arx.toml</code></summary>

```toml
[metacog]
enabled = true
detect = true               # stream detectors over every agent's tool calls
hooks = "auto"              # auto | off
stop_gate = true
protect = true              # intent, contracts and done-check files are write-protected
verify = "auto"             # off | final | auto | always
verify_tier = "auto"        # auto (one tier away) | light | standard | strong
verify_service = "auto"     # auto (another model family if signed in) | same | a service id
stakes = "rules"            # off | rules
snapshots = true
predict = "pairing"         # off | pairing | require
shadow = ["repeat_exact", "repeat_error", "alternation", "near_loop",
          "monologue", "no_progress", "budget_burn", "surprise"]   # log only, never act
intent_wait_s = 600
lessons = "quarantine"      # off | quarantine
```

</details>

<details>
<summary><b>Autonomy modes</b></summary>

- `sandboxed` (default where available): bash runs without prompts inside Claude Code's OS
  sandbox (Seatbelt or bubblewrap). Writes are limited to the workspace and caches, network
  to package registries.
- `bypass`: no limits at all. Use only on a VM, container or spare machine.
- `standard`: edits plus allow-listed tools; anything else is denied.

</details>

<details>
<summary><b>Workspace layout</b></summary>

| Path | Contents |
|---|---|
| `TASK.md` | the task brief |
| `RESEARCH.md` | intake's research notes |
| `RUBRIC.md` | judge engine only |
| `eval/` | the evaluator |
| `tools/` | agent tooling |
| `.arx/` | state: `pipeline.json`, `events.jsonl`, `journal.jsonl`, `JOURNAL.md`, `INSIGHTS.md`, `STEER.md`, `agents/*.jsonl`, `costs.jsonl`, `runs/` |

Branches: `arx/champion` plus one `arx/gNNN-*` branch per attempt.

If your materials already contain a valid `arx.toml`, intake is skipped. The evaluator
contract: given `{seed} {n} {profile}`, the command prints `{"score": mean, "cases": [...]}` as
its last line, plus `"valid": false` if the candidate is broken.

</details>

<details>
<summary><b>What keeps it running unattended</b></summary>

- **Triage, then a diagnostics agent.** Usage limits, network, auth and timeouts get a fixed
  action with no agent. Anything else goes to a diagnostics agent that fixes, verifies and
  returns `retry|continue|skip|stop`. Human-only problems land in `.arx/NEEDS_HUMAN.md`.
- **Installs and researches on its own.** Agents add dependencies to the declared dependency
  file and the harness rebuilds the environment before gating.
- **Context ≤ 60%.** Agents compact at a natural checkpoint once past 35%, and are forced to at 45%.
- **Lean and cache-friendly.** Agents run in a clean profile (`~/.arx/claude`) with no user
  CLAUDE.md, hooks or MCP servers, and only the task's chosen skills.
- **Finish lines.** `loop.target`, `patience`, `--hours`, `max_five_hour_pct` /
  `max_seven_day_pct`, `--budget`, `arx stop`.
- **Honest accounting.** Only what each resumed segment added is counted, with tokens by model
  per agent in `.arx/costs.jsonl`.

</details>

<a id="faq"></a>

## ❓ FAQ

<details>
<summary><b>Does it need a paid plan?</b></summary>

It runs on whatever you sign in with: a Claude subscription (arx paces itself to stay under your
5-hour and weekly windows) or any API key (pay per token, capped with `--budget`).
</details>

<details>
<summary><b>Can the agents cheat the evaluator?</b></summary>

They can't read or edit it, every gate uses fresh seeds, and a change has to win twice on cases
nobody has seen. In 2.0 the files a step is graded by are write-protected too, and an
independent verifier reviews the work. When the goal itself is gameable, a red-team agent probes
it first.
</details>

<details>
<summary><b>Will metacognition slow my runs down?</b></summary>

The detectors are plain Python over tool calls, so they cost no tokens, and they start in shadow
mode. The verifier is the part that spends tokens; set `verify = "final"` or `"off"` to trim it.
`arx metacog report` shows exactly what each piece did and cost.
</details>

<details>
<summary><b>Is it safe to run on my laptop?</b></summary>

Use `sandboxed` mode; 2.0 also denies pushes, publishing and writes outside the workspace. Gate
evaluations still run candidate code outside Claude Code's sandbox, so only use `bypass` on
machines you can afford to have modified.
</details>

## License

[MIT](LICENSE)
