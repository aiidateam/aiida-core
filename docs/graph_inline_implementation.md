# Implementing inline graph expressions

Implement the inline expression roadmap in [`source/reference/graph_python.rst`](source/reference/graph_python.rst) on top of `graph/python-inline-v4`.
The whole inline inventory is the goal. The str is the first slice, not the stopping point.
Do not take on unrelated workflow statements, placement, concurrency, or failure handling.

## Work in vertical slices

- Before implementing a candidate, specify its operand and result types, accepted syntax, failure behavior, and restart semantics.
  Surface unresolved design choices rather than assuming unrestricted Python semantics.
- Use slices such as registered scalar methods and builtins, scalar operators and comparisons, short-circuit and conditional expressions, formatting, and typed collection operations.
  Each slice must demonstrate source binding and type errors, IR serialization, execution, and restart where values remain live.
  Update the reference once a form works end to end.
- Resolve ordinary calls through a registry and let expression contexts consume the same typed nodes.
  Do not add per-method recognition in lowering, loading, or evaluation, or re-read annotations in individual operators.
  Add distinct IR semantics only when the behavior actually differs, such as when an expression decides whether an operand runs.

## Delegate to save context, then review and reslice

- Use subagent workers for bounded implementation, test, and investigation tasks to keep the lead agent's context focused on integration.
  Give each worker the relevant reference section, owned files or worktree, acceptance criteria, and a request for a short summary of changes and checks.
  Parallelize independent work; do not give overlapping edits to workers concurrently.
- The lead agent owns the integrated branch.
  Review every worker diff against the spec, resolve inconsistencies, and verify the tests independently.
  A worker's successful report or commit boundary is not an integration decision.
- Before pushing, **reslice the branch into meaningful atomic commits**.
  Inspect the full diff and history against the starting point, then split or squash worker changes by behavior and dependency, not by worker, file, or time of completion.
  Fold fixups into the commit that introduces the behavior.
  Keep each commit buildable and reviewable on its own, with the tests that verify its behavior.
  Verify the rewritten tip preserves the reviewed changes, and run focused checks at the rewritten commit boundaries.
- Run pre-commit and the relevant tests on the final branch.
  Push to `origin`, confirm that GitHub Actions starts for the pushed SHA, and report the run links and status.
  Distinguish a queued or running workflow from a passing one.
