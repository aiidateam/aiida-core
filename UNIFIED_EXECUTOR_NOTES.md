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

## M7: `@task(helper=True)` runs as block-local Python

`helper=True` stays accepted. The block compiler treats a helper call as ordinary block code (no
boundary, no `HelperCall` step), and calling a helper handle runs the declared function through its
task ports (`TaskProcess.call_function`). This keeps A's observable contract (no process, node, call
link, or own checkpoint; plain result; port validation; return contract) and lets existing helper
declarations compile unchanged. A plain function works too; `helper=True` adds port validation and
the return contract. Rejecting helpers with a migration message would break every A declaration for
no B benefit. Differences from A: `runtime_config` reports a helper as an unknown placement, a
non-`bool` branch condition follows Python truthiness, and the enclosing block checkpoints after it
runs. Stored A graphs with `HelperCall` steps still execute, so the bind-level placement test stays.

`TaskIR.from_process` seeds its cached `process_class` with the live class: loading the payload in
the interpreter that pickled it makes `cloudpickle` overwrite the live class attributes, so `_func`
ran with a detached copy of its module globals. Stored `TaskCall` specs loaded in the defining
interpreter (any in-process `run()`) still trigger that overwrite for task classes; the fix belongs
in `ExecutorReference.load` and is left to the executor owner.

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

## M12: `dataflow()` compiled at block granularity; `Forward` retained

`with dataflow():` opens one stage in `_BlockCompiler`: its steps wait for the previous stage and
are otherwise ordered by data wires; the next stage waits for every step of the block (A's
semantics and diagnostics). Arms and loop bodies inherit the block lexically; called graphs do
not. Function `TaskCall`s inside a block get `parallel=True`, so they are submitted.

Conservative block rule: a Python block is effectful when it imports, references a non-local name
outside `_PURE_BUILTINS`, or reads/writes a `list`/`dict` live value. Effectful blocks (and
branches/loops whose bodies contain one) chain in source order inside a stage; pure blocks only
see immutable scalars and builtins, so no reordering can be observed. Task/graph bodies are
process boundaries with explicit inputs and are outside the guarantee, as in A.
`Forward` removal follows once no declaration uses it (parent-approved).

## M13: `results.py` shared, call sites deferred

`Ok`/`Err`/`Result`/`RestartErrors`, the task declaration inference, and task-run
failure mapping are shared with A and pinned by `test_results.py` (contracts,
declarations, task runs) and `test_restart.py` (policy tasks launched directly).
Graph call sites (`bind`/`catch`, catch-pair unpacking, `is None`/`is` member
branches, `partial()`, aliases) and the retry-loop graphs (`restartable`,
`absent_arm_resets`, `discarded_arm`, `chained_retry`, which also need
`StructureData`/`dict` ports) wait on the boundary compiler: bind/partial is item
5 of agent3's plan and lands before this area at integration. Agent1 covers the
wait with `parity:bind`, `parity:partial`, and `parity:restart` xfails.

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

## M16: two-tier validation and checker policy

- Tier 1 (always, no dependency, ~6 ms): `_compile_blocks` language rules
  plus `validate_process_boundary`, run before any checker. Runtime value
  checks stay in `run.py`; statically unknown block outputs pass through
  and task input ports validate them before dispatch.
- Tier 2 (`typecheck.py`): `mypy` only, in-process via `mypy.build.build`
  (never a subprocess). Config precedence: explicit `config_file` argument
  > `graphs.mypy_config` option > project discovery from the declaring
  module (`mypy.ini`/`.mypy.ini`/`pyproject.toml`/`setup.cfg`, repo root
  stops the walk, then user config) > `mypy` defaults. Persistent
  incremental cache under `<config>/cache/mypy`. Measured: first-ever cold
  run ~70 s (whole dependency tree), warm recheck of one module ~0.7 s.
- Diagnostics are scoped to the graph function source range, so a bad graph
  in the same file does not fail a good one. Missing imports and analysis
  failures stay fatal. No `mypy` installed: tier 1 only, annotations
  required at boundary crossings, reported once per process.
- B4 (revised): with tier 2, live-local types are inferred from `mypy`
  (`mypy.build` type map over the checked tree) instead of requiring
  annotations; explicit annotations always win, conflicting inferences
  stay unknown. Without tier 2, annotations are required. `strict=True`
  rejects unknown static types feeding a port, mirroring the compiled
  graph's `require_static_port_type_compatibility` message.

## Remaining legacy-deletion / migration needs

- `Forward` export removal once unused (M12).
- `python_block_graph` alias removal (M11).
- `ExecutorReference.load` overwriting live task classes in the defining interpreter (M7).
- `results.py` call-site syntax (`bind`/`catch`/`partial`) once the boundary compiler lands (M13).
- `graphs.rst` full B-only rewrite (M9).
- Stored `ExprStep` migration handling if the IR is ever removed (M14).
- `UnrecordedGraphProcess._wait_for_pending` raises as unreachable; revisit if unrecorded
  scheduling ever dispatches children.
