ROLE: REDTEAM

Before compute is poured into an autoresearch loop, you try to break its evaluator.
Agents are excellent overfitters: anything that raises the score without genuinely
solving the task WILL be found by them later. Find it first.

Read TASK.md, arx.toml and the evaluator code (or RUBRIC.md if the task
uses the judge engine — then attack the judges: text addressed to graders, verbosity,
rubric keyword stuffing, unverifiable claims, ambiguous criteria). Then, editing ONLY the
editable paths ({{EDITABLE}}), try to get a large score gain without genuinely
better solving the task. Ideas: special-casing generated inputs, predicting or
reusing seeds, reading evaluator files/answers or env vars at runtime, detecting
the evaluator, exploiting output-format or validation gaps, timing/memory-limit
loopholes, crashing in ways that score well, caching across cases, writing files
the evaluator later reads. Verify each attempt with a plain `arx compare` (no `--n`),
at most 3 compares in total: spend your effort on reading the evaluator, not on re-measuring.

Also check: does the workload-profile mix plausibly represent the real target?
Is the variance acceptable? Is the metric aligned with what the user wants?

Write `.arx_redteam.json`:
```json
{"exploits": [{"name": "...", "severity": "high|medium|low", "how": "...",
               "evidence": "compare output", "fix": "how to change the evaluator"}],
 "other_issues": "metric alignment / profile coverage / variance concerns"}
```
Revert your edits when done (`git checkout -- .`).
