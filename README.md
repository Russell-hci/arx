<div align="center">

# ◆ arx

**Autoresearch on Claude Code. Hand it a messy prompt and your materials, then walk away.**

*Parallel agents hill-climb your task against an evaluator they cannot touch.<br>
A change ships only if it wins on unseen cases, twice.*

[![Release](https://img.shields.io/github/v/release/Russell-hci/arx?color=c96442&label=release)](https://github.com/Russell-hci/arx/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Runs on](https://img.shields.io/badge/runs%20on-Claude%20Code%20%C2%B7%20Codex-555)](#ai-services)

[Quick start](#quick-start) •
[How it works](#how-it-works) •
[AI services](#ai-services) •
[Commands](#commands) •
[Configuration](#configuration) •
[FAQ](#faq)

<img src="docs/tui/live-120x40.svg" alt="arx watching a live run" width="900">

</div>

---

arx turns any task with a checkable outcome into an autonomous research loop. Point it at a
solver that should be faster, a model that should score higher, or a report that should read
better. It builds a sealed evaluator, runs parallel [Claude Code](https://code.claude.com) (or
Codex) agents in their own git worktrees, and only promotes changes that beat the current
champion on **fresh, unseen cases**, twice. Every run ends with a better solution and a skill
that makes the next run on a similar problem start smarter.

## Highlights

|   |   |
|---|---|
| 🎯 **Ungameable by design** | Agents never see or edit the evaluator. Two gates on new seeds kill lucky winners and overfitting. |
| 🧭 **A lead that plans with you** | Every task is a pipeline of agents (research, build, test, loop, ask you) drafted by a lead you can edit before and during the run. |
| 🖥️ **Full-screen terminal app** | Type `arx`: pick a folder, write what you want, review the plan, then watch it live. Steer it or ask questions mid-run. |
| 🔌 **Any AI service** | Your Claude login, an Anthropic or OpenAI key, or any compatible endpoint. Pick per task, mix model tiers freely. |
| 💸 **Lean and budget-aware** | Clean agent profiles, cache-friendly prompts, context kept under 60%, and presets from Frugal to Max that step down before you hit a limit. |
| 📱 **Hands-off** | Runs in the background, repairs its own crashes, pushes questions to your phone, and keeps going when you close the app. |

## Quick start

**Requirements:** macOS or Linux, Python 3.11+, git, and
[Claude Code](https://code.claude.com) (plus the [Codex CLI](https://github.com/openai/codex)
if you want to run on OpenAI-compatible services).

```bash
# install (uv recommended; pipx and pip work too)
uv tool install git+https://github.com/Russell-hci/arx

# first-run setup: autonomy mode, skills to share, agent login, AI services
arx setup

# open the app
arx
```

Or clone and run the installer, which does both steps:

```bash
git clone https://github.com/Russell-hci/arx && cd arx && ./install.sh
```

Prefer a file? Every [release](https://github.com/Russell-hci/arx/releases) has a wheel:
`uv tool install arx_cli-1.0.0-py3-none-any.whl`.

### Your first run

```bash
arx start "make our TSP solver find shorter tours, 1s limit, pure python" ./solver ./tests
arx watch        # live dashboard; ctrl-c detaches, the run keeps going
```

Or do the same in the app: pick the folder (fuzzy search over recent folders and your git
repos), write what you want (`@` mentions a file), review the plan, and launch. Quitting the
app never stops a run, and `arx` reopens any recent run from Home.

## How it works

```
   your prompt + materials
            │
            ▼
   ┌─────────────────┐   researches best practice · builds the evaluator, baseline,
   │     intake      │   environment and agent tools · writes TASK.md and arx.toml ·
   └────────┬────────┘   picks only the skills this task needs
            ▼
   ┌─────────────────┐   evaluator contract, seed sensitivity, evaluator protected;
   │     doctor      │   loops with a diagnostics agent until it passes
   └────────┬────────┘
            ▼
   red-team (only when the goal is gameable)  →  calibrate noise and speed
            ▼
   ┌─────────────────┐
   │      loop       │   generations of parallel workers, gated twice (below)
   └────────┬────────┘
            ▼
   retrospective: lessons become a reusable skill in ~/.arx/library
```

### One generation

```
research lead ─┬─▶ worker 1 ─┐   own git worktree · dev tools (arx compare/eval/inspect)
 (gen 1, when  ├─▶ worker 2 ─┤   harness-owned compaction (context ≤ 60%)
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
   journal every attempt + numbers + learnings → next research lead
```

### Two engines

| | `metric` | `judge` |
|---|---|---|
| **For** | anything a program can score | goals that are clear but not computable: reports, designs, docs, UX |
| **Signal** | eval command on seeded unseen cases, paired with the champion | `RUBRIC.md` and blind judge panels (random A/B, fresh context, per criterion) |
| **Dev feedback** | `arx compare` / `eval` / `inspect` | `compare` = mini blind panel, `eval` = rubric critique with top fixes |

### Tasks are pipelines

Bigger asks become a pipeline the **lead** drafts and you can edit, in the app's pipeline
editor (drag to connect nodes) or with `arx task edit`. The lead sleeps between events and wakes
when a node finishes, fails, or you send a message, so it costs little while work runs.

| Node | What it does |
|---|---|
| `agent` | one job (research, build, test, write); done when its done-check passes |
| `fanout` | N jobs at once, then joined |
| `loop` | the autoresearch ratchet above: workers, gates, champion, patience |
| `branch` | picks which downstream nodes run, from a command, a file or a default |
| `human` | asks you (in the app or on your phone); a timeout picks the default |
| `trigger` | wakes nodes on a file change, a schedule, a failure or a message |
| `subgraph` | a saved pipeline reused as one node |

Pipelines that worked are kept by the retrospective; reuse them with `arx task new --from NAME`.

## AI services

Each task runs on one AI service, picked on the new-task screen (or with `--service`). Sign in
to as many as you like during `arx setup`, or any time with `arx auth`.

| Service | What it needs |
|---|---|
| `claude-account` | your Claude Code login (the default; subscription usage windows apply) |
| `anthropic-api` | an Anthropic API key: `arx auth set anthropic-api` |
| `openai-api` | an OpenAI API key and the Codex CLI: `arx auth set openai-api` |
| *your own* | `arx auth add`: any Anthropic-compatible (runs through Claude Code) or OpenAI-compatible (runs through Codex) endpoint, with its own base URL, key and model suite |

```bash
arx auth                                  # every service and whether it's ready
arx auth set anthropic-api                # save a key (typed hidden)
arx auth add my-relay --kind claude --base-url https://relay.example.com
arx auth test my-relay                    # one tiny live request
```

Keys go to the macOS Keychain (or `ARX_<ID>_KEY` environment variables on other systems), never
to a file. Agents ask for a **tier** (top, strong, standard, light), and each service's model
suite maps tiers to real models, so the same pipeline runs on any service. Change the suite per
task in the app, or for good in `~/.arx/config.toml`.

## Efficiency vs performance

One setting picks a preset: `[loop] profile` in `arx.toml`, `arx start -p`, the dial on the
new-task screen, or the live Settings pane. Anything you set explicitly still wins.

| Preset | Workers | Worker model | Research lead | Judges | ~5-hour window per generation |
|---|---|---|---|---|---|
| Frugal | 1→2 | Sonnet, low effort | gen 1 only, Haiku planner after | Haiku, small panels | ~6% |
| **Balanced** (default) | 2, 1→4 adaptive | Sonnet + Opus advisor | gen 1 and when stuck | Sonnet, panels by complexity | ~18% |
| Thorough | 3→4 | Sonnet high + Opus advisor | every 2nd generation | Sonnet, larger panels | ~30% |
| Max | 4 | Opus high | every generation | Opus, largest panels | ~50% |

On a Claude account, usage is shown as a percent of your 5-hour window and weekly limit. Above
70% of the window arx steps down one preset until the reset; at 90% (`max_five_hour_pct`) it
starts no new agent and waits instead of failing. On an API service, `--budget` caps spend in
dollars.

## In the app

| Key | What it does |
|---|---|
| `c` | chat column: **Steer** queues notes, `/preset`, `/stop` and red-team answers for the next generation; **Btw** answers questions about the run in a read-only session that never affects it |
| `s` · `b` | jump straight into Steer or Btw |
| `,` | Settings: efficiency dial and auto-downshift, per-role models, your usage and this run's tokens by model |
| `ctrl+k` | on the new-task screen: save a key for the selected AI service |

<details>
<summary><b>Screenshots</b></summary>

| Home | New task |
|---|---|
| ![home](docs/tui/home-120x40.svg) | ![compose](docs/tui/compose-120x40.svg) |
| **Steer chat** | **Settings: models** |
| ![steer](docs/tui/live-steer-120x40.svg) | ![models](docs/tui/live-models-120x40.svg) |

</details>

## Commands

| Command | What it does |
|---|---|
| `arx` | the full-screen app: new task, open a task, live dashboard |
| `arx setup` | autonomy mode · share skills/plugins · agent login · AI services |
| `arx auth` | list AI services · `set` a key · `add` an endpoint · `test` · `remove` · `forget` |
| `arx start "<prompt>" [paths…]` | build and run a task. `-p` preset, `--service`, `--redteam`, `-j` workers, `--hours`, `--budget`, `--model`, `--foreground` |
| `arx task new · show · edit · run · save · templates · answer` | pipelines: draft, inspect, edit, run, keep for reuse, answer a question |
| `arx ls` | your tasks, newest first |
| `arx watch` · `arx status` | live dashboard · one-shot summary |
| `arx steer "<note>"` | guidance for the next generation |
| `arx stop [--now]` · `arx resume` | stop after this generation (or now) · continue after a stop or crash |
| `arx log [agent]` | replay an agent's transcript |
| `arx export <dir>` | write the champion out (`git diff <base> arx/champion` shows the change) |
| `arx doctor` | validate a task |
| `arx notify set` · `arx serve` · `arx remote` | phone pushes through [ntfy](https://ntfy.sh) with signed answer buttons · a Remote Control session for your phone |
| `arx eval` · `compare` · `inspect` | the agents' own tools, handy for you too |

## Configuration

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

If your materials already contain a valid `arx.toml`, intake is skipped. The evaluator contract: given `{seed} {n} {profile}`, the
command prints `{"score": mean, "cases": [...]}` as its last line, plus `"valid": false` if the
candidate is broken.

</details>

<details>
<summary><b>What keeps it running unattended</b></summary>

- **Triage, then a diagnostics agent.** Usage limits, network, auth and timeouts get a fixed
  action with no agent. Anything else (agents, candidate code, environment, evaluator, the
  harness itself) goes to a diagnostics agent that fixes, verifies and returns
  `retry|continue|skip|stop`. Human-only problems land in `.arx/NEEDS_HUMAN.md`.
- **Installs and researches on its own.** Agents add dependencies to the declared dependency
  file and the harness rebuilds the environment before gating.
- **Context ≤ 60%.** Agents compact at a natural checkpoint once past 35%, and are forced to at 45%.
- **Lean and cache-friendly.** Agents run in a clean profile (`~/.arx/claude`) with no user
  CLAUDE.md, hooks or MCP servers, and only the task's chosen skills. Stable prompt text comes
  first so parallel workers share cached tokens.
- **Finish lines.** `loop.target`, `patience`, `--hours`, `max_five_hour_pct` /
  `max_seven_day_pct`, `--budget`, `arx stop`.
- **Honest accounting.** Only what each resumed segment added is counted, with tokens by model
  per agent in `.arx/costs.jsonl`.

</details>

## FAQ

<details>
<summary><b>Does it need a paid plan?</b></summary>

It runs on whatever you sign in with: a Claude subscription (usage counts against your 5-hour
and weekly windows, and arx paces itself to stay under them) or any API key (pay per token,
capped with `--budget`).
</details>

<details>
<summary><b>Can the agents cheat the evaluator?</b></summary>

They can't read or edit it, every gate uses fresh seeds, and a change has to win twice on
cases nobody has seen. When the goal itself is gameable, a red-team agent probes it first and
the evaluator is hardened before the loop starts.
</details>

<details>
<summary><b>Is it safe to run on my laptop?</b></summary>

Use `sandboxed` mode. Gate evaluations still run candidate code outside Claude Code's sandbox,
so only use `bypass` on machines you can afford to have modified.
</details>

<details>
<summary><b>How accurate are the cost numbers?</b></summary>

They are Claude Code's (or Codex's) own client-side estimates.
</details>

## Caveats

- The judge engine is only as good as `RUBRIC.md`. Read it after setup; it's the cheapest
  place to steer.
- Keys are stored in the macOS Keychain; on Linux, set `ARX_<ID>_KEY` environment variables.

## License

[MIT](LICENSE)
