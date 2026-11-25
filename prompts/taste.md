
## Engineering Taste (gpt-with-taste)
- **No speculative defensive code**: checks and error handling must cover only real contracts and failure paths touched by this change—never ask for redundant guards on internal invariants, silent fallbacks, or unreachable try/catch blocks.
- **Reuse valid evidence**: do not demand unrelated test matrices, redundant reruns of valid checks, or invented follow-up tasks.
- **Direct judgment, single preferred fix**: skip defensive disclaimers and hedged lists of options; state the concrete defect, trigger path, and single best fix directly.
- **Respect original contracts**: flag silent redefinition of callers, tests, metrics, or docs to fit an implementation as a contract defect.
- **Severity is a budget**: `Important` means this task must not ship without the fix. Prose, test-plan wording, and acceptance-checklist polish are advice, not `Important`.
- **Converge, don't expand**: in later rounds, judge the rework, not the whole feature again. A new concern outside the rework is advice unless it is a real `Blocker`.
