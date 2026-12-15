# Unified executor: worker micro-decisions

Worktree-local record for the parent. User decisions (B-only end state, test deletion in-series,
`task` relocation with stable import, `graph` kept under its established name with block
compilation, GraphIR internal) are the contract; what follows are the worker's judgment calls.

## M1: sample `completed` after `run.step()`

The canonical tick loop samples `len(done)` after `run.step()`, not before. Advancement may
`_forget` collapsed-body records, so sampling before the tick undercounts inline progress and
finishes restored runs early (observed as `KeyError` in outputs during restore tests). Preserved
exactly from the original `GraphProcess._do_step` ordering.

## M2: keep the `_do_step` name

`GraphSchedulingDriver._do_step` keeps the recorded name because `test_python_blocks.py` drives
`process._do_step()` directly. Renaming would churn tests for no behavioral gain.

## M3: keep the `native_graph_run` checkpoint key

`UnrecordedGraphProcess` keeps the old checkpoint key so experimental unrecorded checkpoints
recorded before the `NativeGraphProcess` rename still restore. Documented at the save site.

## M4: driver mixin lives in `process.py`

`GraphSchedulingDriver` is defined beside `GraphProcess` (the canonical owner) and reused by the
unrecorded shell. `run.py` stays free of engine lifecycle primitives (`Continue`/`Wait`).

## M5: `runtime_config` validation stays at process setup

Address/binding validation (`bind_runtime_config`) runs in `_create_and_setup_db_record`, before
node storage and before any child dispatch. It is not promoted into `get_launch_inputs`: that
would double-bind every launch and change the original setup-time gate ("open gaps unchanged").
Parity tests lock the gate location (error type, no nodes, no dispatches).

## M6: expression modules kept for typing/serialization

`expressions.py` and `python_operations.py` retain the AST, inference, dump/load, member/operation
registries, `MappingItems`, and `snapshot_mapping_items`. Only the evaluation entry points
(`evaluate_expression` and its helpers, `execute_operation`, `iteration_rows`, runtime operator
implementations, the `Operation.execute` field) were removed. `_str_encode` keeps a direct body as
a registry signature source. Nothing executes expression implementations anymore.

## M7: helper placement rule tested at bind level

The B compiler never creates `HelperCall` steps (helper=True tasks are rejected at boundaries;
plain functions serve as block-local helpers). The `runtime_config`-on-helper rejection therefore
only applies to stored graphs, so the parity test builds a minimal `GraphIR` with a `HelperCall`
and calls `bind_runtime_config` directly instead of going through `run`.

## M8: `_require_template` private accessor

One private invariant point (`build()` first, then read `_template`) instead of scattered asserts
at the five internal template-use sites. No public API returns `GraphIR`.

## M9: minimal docs now, rewrite later

`graphs.rst` gets a B-only notice plus retained/removed/stored-compat notes. The page body still
describes the retired mode; a full rewrite follows once behavior stabilizes (parent-approved).

## M10: parity tests live in `test_validation_parity.py`

New focused file rather than bloating `test_python_blocks.py`. Intentionally-invalid graphs that
mypy would flag live in tmp modules (`_write_module`), because `_check_source` type-checks the
whole declaring file and module-level invalid graphs would poison every build of that file.

## M11: `graph` canonical in `python_blocks.py`

`graph` (both `@graph` and `@graph()` forms, plus the `helper=True` misuse guard) is the block
compiler; `python_block_graph` remains as an alias so existing tests, programs, and docs keep
working. Alias removal is follow-up work.

## M12: `dataflow`/`Forward` retained

`parallel_block` (B rejection test) imports `dataflow`, so the marker stays importable and keeps
raising its compiler diagnostic. Removal follows once no declaration uses it (parent-approved).

## M13: `results.py` untouched

`Ok`/`Err`/`Result`/`RestartErrors` and their re-exports are unchanged in this series; B never
imports them. Retention vs. removal is follow-up work.

## M14: `ExprStep` IR kept, execution retired

Stored graphs and checkpoints containing expression steps still load, validate, and restore for
inspection; executing one raises an actionable error naming the rebuild path. Removing the IR
needs an explicit stored-format migration (not done here).

## M15: known environment flakes (not code verdicts)

- All `started_daemon_client` errors in this worktree are daemon startup failures (RabbitMQ 3.12.1
  unsupported `NO_ROUTE` in this environment, also seen on the parent side). Non-daemon suites are
  green; daemon suites must run where the broker works.
- `tests/engine/test_launch.py` dry-run tests flake under `pytest -n` (parallel profile
  interference; different test each time) and pass serially (`-n 0`).

## Remaining legacy-deletion / migration needs

- `dataflow`/`Forward` export removal once unused (M12).
- `python_block_graph` alias removal (M11).
- `results.py` retention decision (M13).
- `graphs.rst` full B-only rewrite (M9).
- Stored `ExprStep` migration handling if the IR is ever removed (M14).
- `UnrecordedGraphProcess._wait_for_pending` raises as unreachable; revisit if unrecorded
  scheduling ever dispatches children.
