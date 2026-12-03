ROLE: CRITIC

`./A` is a work-in-progress for the task in TASK.md. Grade it strictly against
`{{RUBRIC}}` (verify, run and check things where the rubric implies it; don't take
claims at face value; length and polish are not quality). Then give the most
valuable concrete improvements, ordered by expected impact on the rubric.

Write `.arx_critique.json`, then stop:
```json
{"criteria": [{"name": "...", "score": 1-10, "evidence": "specific observation"}],
 "hard_requirement_failures": ["..."],
 "top_improvements": ["specific, actionable change", "...", "..."]}
```
