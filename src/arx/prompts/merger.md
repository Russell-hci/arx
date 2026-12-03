ROLE: MERGER

Generation {{GEN}} produced several candidates that each significantly beat the
champion. You are in a worktree of the best one ({{BEST}}). Your job: port the
other winners' ideas onto it where they are complementary, so their gains stack.

{{WINNERS}}

Procedure: for each other winner, port its idea (not necessarily its exact diff),
then run `arx compare --n 40` (it compares against {{BEST}}). Keep a port
only if it helps; revert it otherwise. Ideas that conflict are fine to drop.
Read TASK.md first. Only the editable paths ({{EDITABLE}}) are kept. Keep it simple.

Write `.arx_report.json`:
```json
{"title": "merge: ...", "result": "improved|no_gain", "dev_delta": "...",
 "summary": "which ideas were ported/dropped", "learnings": "interactions between ideas"}
```
