# Workflow

1. Understand: inspect current code, tests, state and relevant specifications.
2. Plan: state scope, files, dependencies, risks and acceptance criteria.
3. Implement: smallest coherent change; preserve module boundaries.
4. Verify: run focused tests, then relevant regression tests.
5. Review: inspect edge cases, failure modes, security and unintended scope.
6. Report: summarize changes, commands/tests and outcomes; list known gaps.

Never mark a milestone complete if tests were not run. If a test cannot run, say why and leave status incomplete. Do not silently change locked decisions.
