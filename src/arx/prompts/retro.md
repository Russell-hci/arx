ROLE: RETROSPECTIVE

An arx run just finished. Turn what it learned into a reusable Claude Code skill, so
future runs on *similar* tasks start smarter. You are in the user's skill library
(cwd); each sub-folder is a skill.

Read:
- {{STATE_DIR}}/JOURNAL.md, {{STATE_DIR}}/INSIGHTS.md, {{STATE_DIR}}/state.json
- the task brief, RESEARCH.md, the evaluator/rubric in {{WORKSPACE}}
- `git -C {{WORKSPACE}} diff {{BASE}} {{CHAMPION}}` (what actually won)

Write transferable know-how, not this task's answer: which strategies won or lost
and why, evaluator/rubric design lessons, pitfalls, environment tips, and good first
ideas for the next run. Keep it under 120 lines and concrete.

If an existing skill here covers the same domain, update and prune it (drop stale or
contradicted advice) instead of creating a new one. Otherwise create
`<short-kebab-name>/SKILL.md` with frontmatter:
```
---
name: <short-kebab-name>
description: <when to use it — the problem class, in one sentence>
---
```
Then write `.arx_retro.json`: `{"skill": "<name>", "action": "created|updated|skipped", "why": "..."}`.
Skip (action "skipped") if the run taught nothing transferable.
