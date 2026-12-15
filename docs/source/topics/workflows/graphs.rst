.. _topics:workflows:graphs:

Graphs
======

.. versionadded:: 3.0

.. important::

   **Block-only graphs (experimental).**
   ``@graph`` now compiles ordinary Python blocks between explicit task boundaries; the
   restricted expression compiler is retired and will be rewritten out of this page next.
   Until then, most of this page still describes the retired expression mode: read the
   ``@task``/``@graph`` signatures and provenance/checkpoint notes as current, and the
   body-language rules as superseded. Stored graphs and checkpoints keep their format:
   expression steps restore for inspection and migration but raise an actionable error
   if executed. The retired expression tests and programs remain on the prior branch
   for comparison.

   Retained: ``@task`` (same import path), ``@graph`` (same import, now block compilation),
   ``GraphHandle`` (stored graphs), ``GraphProcess``/``GraphRun``/``GraphIR`` scheduling
   and checkpoints, ``dataflow`` blocks, the ``Forward`` marker (removal deferred), and expression
   types, inference, and dump/load for stored-format compatibility.

   Removed: expression-step lowering and execution, and the approach-A graph tests
   and programs (kept on the prior branch).

Besides work chains and work functions, workflows can also be written as graphs: plain Python functions that connect individual steps, called tasks.
Two decorators define them:

* ``@task`` marks a step, a function whose body is ordinary Python.
* ``@graph`` marks a workflow that connects tasks, written in a small subset of Python.

For example, to construct our favorite multiply-add workflow:

.. code:: python

    from aiida.engine import graph, task

    @task
    def multiply(x: int, y: int) -> int:
        return x * y

    @task
    def add(x: int, y: int) -> int:
        return x + y

    @graph
    def multiply_add(x: int, y: int, z: int) -> int:
        product = multiply(x=x, y=y)
        return add(x=product, y=z)

For workflows that pass data from step to step, graphs have these advantages over work chains:

* **Less boilerplate:** inputs and outputs come from function signatures, so no ``define`` method, ``spec`` or outline is needed.
* **No subclassing:** graphs are plain decorated functions; work chains require subclassing ``WorkChain``.
* **Inspectable before launch:** you can check and draw a graph before running it; see :ref:`topics:workflows:graphs:inspecting`.
* **Early errors:** AiiDA checks the graph before any task runs.
* **Fast iteration:** edit the source and resubmit without restarting the daemon.
* **Recorded structure:** the provenance shows what was planned as well as what ran.

Writing a graph body
--------------------

.. important::

   **A graph body is never executed as Python.**
   It uses a very small subset of Python syntax; arbitrary Python code belongs in a ``@task``.

Connect tasks by assigning their results to names and passing those names to later calls, as with ``product`` in the example above.
Use keyword arguments for clarity, especially when calling a task with several inputs of the same type.
Positional arguments follow the declared input order.
You can also call graphs and tasks imported from another module.

Select a named output with ``pair.sum`` or ``pair['sum']``, or unpack all outputs in declaration order with ``a, b = task(...)``.
To pass the fields of a namespace as separate arguments, see :ref:`topics:workflows:graphs:spreading`.
Bind each name once outside :ref:`branches and loops <topics:workflows:graphs:control_flow>`, and assign even a call without a result to a name.
Each assignment binds one name; to give a value a second name, write ``second = first`` on its own line.
Finish with one ``return``; use a dictionary with literal string keys to name multiple outputs.

For simple transformations, you can use an inline expression instead of writing another task.
For example, ``return add(x=1 + add(x=x, y=2) * 3, y=0)`` uses the inner task's result in the outer task's argument.
An inline expression can supply a task input or bind a name, including in branch arms and loop bodies, but a graph can only return existing nodes.
A name bound to an expression result holds a plain Python value; pass it to a task to return it.
See :ref:`reference:graph_python` for the supported operators, builtins, methods, and operand types.
If you need an unsupported operation, put it in a task.

A graph can also use a comparison directly as the condition of an ``if``:

.. code:: python

    @graph
    def choose_by_sign(x: int) -> int:
        if x > 0:
            chosen = add(x=x, y=1)
        else:
            chosen = add(x=x, y=2)
        return chosen

Only the selected branch calls ``add``.

Launching
---------

Graphs can be launched like any other process, with a loaded AiiDA profile:

.. code:: python

    from aiida.engine import run_get_node, submit
    from my_module import multiply_add

    outputs, node = run_get_node(multiply_add, x=2, y=3, z=4)
    assert outputs['result'].value == 10

    # or

    node = submit(multiply_add, x=2, y=3, z=4)

``run_get_node`` blocks until the graph finishes in the current interpreter.
``submit`` returns the process node immediately and the daemon runs the graph in the background.
Calling ``multiply_add(x=2, y=3, z=4)`` directly raises a :py:class:`~aiida.common.exceptions.GraphError`, because the graph body is never executed as Python.

Graph inputs are the function parameters; an input omitted at launch takes its literal default.
Graphs and tasks take no ``*args`` or ``**kwargs``, because every input needs its own declared port.
Graph outputs can be task outputs or graph inputs.
A graph is a workflow, so it returns existing data nodes; only tasks create new data (see :ref:`topics:provenance:concepts`).

To rerun a graph from its node, pass ``node.get_graph_handle()`` to ``run`` or ``submit``.
This starts a new run of the stored graph with the original inputs and settings, without rebuilding it from source.
Pass an input explicitly to replace its saved value, for example ``submit(node.get_graph_handle(), x=5)``.

Tasks can be run independently: ``run_get_node(add, x=1, y=2)`` launches a single task.
Calling ``add(x=1, y=2)`` directly raises a :py:class:`~aiida.common.exceptions.GraphError`, as for graphs.

.. _topics:workflows:graphs:where_to_define:

Where to define graphs
^^^^^^^^^^^^^^^^^^^^^^

Graphs and tasks can be defined in a module, a script, or a notebook.
The daemon can run tasks and helpers defined alongside the graph without access to its source file.
Dependencies imported from other files must be installed in the daemon environment or available on its ``PYTHONPATH``.

Task kinds
----------

The ``task`` decorator accepts three kinds of objects:

* **Function**, ``@task``: runs its Python body and records a ``TaskNode``. With ``@task(helper=True)``, the graph calls it without a process, see :ref:`topics:workflows:graphs:helpers`.
* **CalcJob**, ``add_calc = task(MyCalcJob)``: places a ``CalcJob`` subclass in the graph.
* **WorkChain**, ``add_chain = task(MyWorkChain)``: places a ``WorkChain`` subclass in the graph.

Each call site places a task step in the graph with its own input bindings and a fixed set of outputs.
When the call site executes, it runs the task as a child process of the graph.
A work chain keeps its own outline and child processes, so it appears in the provenance as a workflow nested under the graph.
Task and graph names become link labels in the provenance graph, so they must consist of alphanumerics and underscores and must not start or end with an underscore.

.. _topics:workflows:graphs:helpers:

Helper tasks
^^^^^^^^^^^^

Mark a task function with ``@task(helper=True)`` for a small computation the graph body cannot express, such as a conversion between two tasks:

.. code:: python

    @task(helper=True)
    def to_kelvin(celsius: float) -> float:
        return celsius + 273.15

    @graph
    def heat(celsius: float) -> float:
        return simulate(temperature=to_kelvin(celsius=celsius))

Calling a helper runs the function as plain Python, through its task ports, so the ports validate the inputs and fill defaults.
In a graph body, a helper call is ordinary block code: it runs inside the Python block holding it, also in a branch condition, a loop body, or a task argument.
A helper creates no process, no node, and no call link, and the graph writes no checkpoint of its own for it.
The provenance graph therefore holds no record of the helper's computation: a task that receives a helper result records it as an input node without a creator.
A helper result is a plain Python value.
The return annotation must declare one value without ``Data`` types, also inside collections; named outputs, a ``Result``, and ``None`` are rejected.
A parameter annotated with a ``TypeVar`` receives a plain Python value: a ``Bool``, ``Int``, ``Float``, ``Str``, ``List``, or ``Dict`` node converts to its value before the call.
A graph cannot return a helper result directly; pass it to a task to store it.
A graph that resumes from a checkpoint taken before the block holding a helper ran runs that block, and the helper, again.
Write helpers as pure, deterministic functions that return the same result for the same inputs and have no side effects.
An exception in a helper fails the graph.
A helper call is no call site, so ``runtime_config`` cannot address it.
Only task functions can be helpers; ``CalcJob``, ``WorkChain``, and ``@graph`` call sites always run as processes.
A plain undecorated function works as a helper too; ``helper=True`` adds the port validation and the return contract.

Naming call sites
^^^^^^^^^^^^^^^^^

Use ``target.bind(alias='name')(...)`` inside a graph body to name a task or subgraph call site.
The graph builder reads ``bind()`` from the source rather than calling a Python method.
Invoke the configured caller immediately or assign it to a name at the top level of the graph body and invoke it later:

.. code:: python

    @graph
    def named_add(x: int) -> int:
        prepare = add.bind('initial_sum')
        first = prepare(x=x, y=1)
        return prepare.bind('final_sum')(x=first, y=2)

The name must be a string literal and a valid link label.
You can pass the options by keyword or position (``alias`` first, ``catch`` second).
The options must be literal values: names, f-strings, and function calls are not evaluated.
You can chain modifiers, for example ``target.bind('attempt').bind(catch=True)(...)``.
Each modifier retains options it does not set and overrides options it does, without changing the original caller.
An explicit name cannot reuse a step name already claimed in the same graph body.
Generated names skip names that have already been claimed.
The alias appears in the provenance call label.
The modifier creates no step of its own and does not change the call's inputs or outputs.

Fixing inputs with partial
^^^^^^^^^^^^^^^^^^^^^^^^^^

Use ``partial(target, port=value)`` in a graph body to fix one or more inputs of a task or subgraph before calling it.
The graph builder recognizes ``partial`` with or without ``from functools import partial`` and does not execute the Python function.
Like ``bind()``, ``partial()`` configures a caller without invoking it.
Invoke it immediately, combine it with ``bind()``, nest it in another ``partial()``, or assign it at the top level and invoke it later:

.. code:: python

    @graph
    def calibrated(x: int, offset: int) -> int:
        configured = partial(add, y=offset + 1)
        first = configured(x)
        return configured.bind('second_add')(x=first)

Supply fixed inputs by explicit keyword, using the same expressions as for an ordinary call.
Any steps needed to compute them are placed where the partial is declared, and every invocation shares their results.
This also applies when the caller is invoked inside a branch or loop: it uses the captured wires, not any later bindings.
Each invocation supplies the remaining inputs; positional arguments fill open ports in declared order.
Fixed inputs cannot be supplied again, but dictionary displays for a namespace can fill disjoint fields across configuration and invocation.

Runtime configuration
^^^^^^^^^^^^^^^^^^^^^

Use ``runtime_config`` to pass execution settings, such as a code and scheduler options, when you launch a graph:

.. code:: python

    from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
    from aiida.engine import graph, run_get_node, task

    add_calc = task(ArithmeticAddCalculation)

    @graph
    def add_numbers(x: int, y: int) -> int | float:
        total = add_calc(x=x, y=y)
        return total.sum

    config = {
        'add_calc': {
            'code': code,  # An existing AiiDA code node.
            'metadata': {'options': {'resources': {'num_machines': 1}, 'withmpi': False}},
        },
    }
    outputs, node = run_get_node(add_numbers, x=2, y=3, runtime_config=config)

Key settings by the call's name or its ``bind()`` alias.
Subgraphs add a level, as in ``{'relax': {'add_calc': {'code': code}}}``, but branches and loops do not.

.. list-table:: Metadata fields by process type
   :header-rows: 1

   * - Process type
     - Fields under ``metadata``
   * - Plain ``@task``, ``@graph``, ``WorkChain``
     - ``label``, ``description``, ``disable_cache``, ``call_link_label``, ``store_provenance``.
   * - ``CalcJob``
     - The same fields, plus ``computer``, ``dry_run``, and these fields under ``options``:

       * **Scheduler:** ``resources``, ``max_wallclock_seconds``, ``max_memory_kb``, ``queue_name``, ``account``, ``qos``, ``priority``, ``rerunnable``, ``custom_scheduler_commands``.
       * **Execution:** ``withmpi``, ``mpirun_extra_params``, ``import_sys_environment``, ``environment_variables``, ``environment_variables_double_quotes``, ``prepend_text``, ``append_text``.
       * **Files and parsing:** ``input_filename``, ``output_filename``, ``submit_script_filename``, ``scheduler_stdout``, ``scheduler_stderr``, ``parser_name``, ``additional_retrieve_list``.
       * **Stash:** ``stash.target_base``, ``stash.source_list``, ``stash.stash_mode``, ``stash.dereference``, ``stash.fail_on_missing``, ``unstash.source_list``, ``unstash.unstash_target_mode``.

       Calculation plugins can add fields under ``options``.

Use ``runtime_config`` for ``CalcJob`` and ``WorkChain`` calls only; metadata on a directly launched graph or plain task goes in the launch's ``metadata`` argument.
In a graph, keep provenance enabled and leave ``call_link_label`` and ``dry_run`` unset.

Besides metadata, ``runtime_config`` accepts ``code``, ``monitors``, and ``remote_folder`` for ``CalcJob`` calls.
For both types of call, it also accepts ports that only take AiiDA codes (or ``None``) and execution inputs exposed with ``spec.expose_inputs(...)``.
It cannot replace inputs already supplied by the graph.

Static optional inputs, such as a restart folder, need no declaration.
Omit the argument or pass ``None`` to leave the input out of the launch, or pass a node to supply it.

.. _topics:workflows:graphs:dynamic_namespaces:

Dynamic namespaces
^^^^^^^^^^^^^^^^^^

Some process classes leave a namespace open: ``ShellJob`` accepts any files under ``nodes`` and names its outputs after the files it retrieves.
A task fixes the names and node types inside such namespaces with ``inputs`` and ``outputs``, so its ports stay static and AiiDA checks every connection before launch:

.. code:: python

    from aiida.calculations.shell import ShellJob
    from aiida.orm import SinglefileData

    cat = task(ShellJob, inputs={'nodes': {'text': SinglefileData}}, outputs={'stdout': SinglefileData})
    count_words = task(ShellJob, inputs={'nodes': {'text': SinglefileData}}, outputs={'stdout': SinglefileData})

    @graph
    def copy_and_count(
        text: SinglefileData, cat_code: Code, wc_code: Code, cat_arguments: list[str], wc_arguments: list[str]
    ) -> SinglefileData:
        copied = cat(code=cat_code, arguments=cat_arguments, nodes={'text': text})
        counted = count_words(code=wc_code, arguments=wc_arguments, nodes={'text': copied.stdout})
        return counted.stdout

Declarations only add names inside dynamic namespaces; names the class already declares are rejected.
A task that finishes without one of its declared outputs counts as failed.

To pass a ``CalcJob`` monitor from a graph, declare its name and type when wrapping the calculation, for example ``task(MyCalcJob, inputs={'monitors': {'stuck': orm.Dict}})``.
Then pass the monitor configuration node with ``monitors={'stuck': monitor_config}`` at the call site.
The monitor configuration can come from a graph input, but the monitor name must be declared in advance.

.. _topics:workflows:graphs:structured_inputs:

Structured inputs
-----------------

A :ref:`PortModel <topics:processes:usage:port_models>` annotation declares a nested input namespace with defaults and help text:

.. code:: python

    from aiida.engine import PortModel

    class Nested(PortModel):
        count: int = 2

    class Settings(PortModel):
        nested: Nested
        label: str = 'test'

    @task
    def read_count(settings: Settings) -> int:
        return settings.nested.count

    @graph
    def total(settings: Settings) -> int:
        first = read_count(settings=settings)
        return add(x=first, y=settings.nested.count)

    run_get_node(total, settings={'nested': {}})

Avoid the parameter name ``inputs``: ``run``, ``run_get_node``, and ``submit`` use that keyword for the complete input dictionary.

The launch value can be a mapping or a model instance.
Tasks receive the namespace as an attribute-accessible mapping, so methods defined on the model are unavailable inside the task.
Graphs pass whole namespaces or single fields on to tasks, either by naming the whole output or by spreading it with ``**``; the original input nodes are kept.
Missing required inputs are reported together in one ``MissingRequiredInputsError``.
Graph input default factories run once when the graph is built.
Function task input default factories run once when the task's process specification is built.
Both take no arguments and must return finite JSON-compatible values.
Each launch receives its own copy of the default.

.. _topics:workflows:graphs:spreading:

Spreading and forwarding
^^^^^^^^^^^^^^^^^^^^^^^^

``**`` spreads a namespace input or the result of a multi-output call across the ports of a call.
Each field must match an input of the called task or graph, and each port is given once:

.. code:: python

    class AddBundle(PortModel):
        x: int
        y: int

    @graph
    def spread(bundle: AddBundle) -> int:
        return add(**bundle)

To pass a subset of fields or replace one, pass the arguments individually, as in ``add(x=1, y=bundle.y)``.

``Forward`` declares a namespace input with the same inputs as a task or graph, so a graph passes a whole input contract on without restating its ports.
It is ``Annotated`` metadata, like ``PortField``; the marker declares the namespace, so the base type is ``Any``:

.. code:: python

    from typing import Annotated, Any

    from aiida.engine import Forward

    @graph
    def forwarded(bundle: Annotated[Any, Forward(multiply_add)]) -> int:
        result = multiply_add(**bundle)
        return add(x=result, y=1)

``exclude`` leaves out ports that the graph supplies itself; it takes one port name or a tuple of them, with dots for nested ports, such as ``exclude=('structure', 'pw.parameters')``.
An alias reuses one declaration across graphs:

.. code:: python

    MultiplyAddInputs = Annotated[Any, Forward(multiply_add, exclude=('z',))]

    @graph
    def forwarded_z(bundle: MultiplyAddInputs) -> int:
        return multiply_add(**bundle, z=1)

Outputs
-------

Task outputs are fixed by the return annotation:

* A single-value annotation, such as ``-> int`` or ``-> list[int]``, declares one output named ``result``.
* A ``PortModel`` annotation declares one named output per field, with namespaces for nested models.
* ``-> None`` declares no outputs, for tasks run for their side effects.

Returning a stored ORM node records a ``RETURN`` link without copying it or changing its creator or ownership.
The node does not have to be a declared input: a task can, for example, load it with ``orm.load_node()``.
A ``RETURN`` link records the output, not an input dependency; pass a node as a task input if it should be recorded as a dependency.
To record a ``CREATE`` link for a new node, return it without calling ``store()`` and let the engine store it.
If the task calls ``store()`` on a new node before returning it, the engine records only a ``RETURN`` link and does not record the task as its creator.
To edit a stored input and publish the result as a new node, call ``clone()`` before editing.
Task runs with ``RETURN`` outputs are not reused from the cache.

.. code:: python

    from aiida.engine import PortModel

    class Pair(PortModel):
        sum: int
        product: int

    @task
    def arithmetic(x: int, y: int) -> Pair:
        return Pair(sum=x + y, product=x * y)

    @graph
    def statistics(x: int, y: int):
        pair = arithmetic(x=x, y=y)
        return {'total': pair.sum, 'product': pair.product}

A graph returning one value declares one output named ``result``, and a graph returning a ``dict`` declares one output per key.
A nested ``dict`` declares nested outputs, and returning a whole namespace regroups its existing leaves under one output without creating data.
A leaf without a node, such as a ``None`` value for a nullable field, stays out of the emitted outputs.

A ``TypeVar`` annotation, such as ``def scale(value: T, factor: T) -> T`` with ``T = TypeVar('T', int, float)``, accepts any of its constraints.
When all arguments for ports annotated with ``T`` share one type, the output takes that type at this call.

.. _topics:workflows:graphs:declared_failures:

Declared task failures
----------------------

A task that can fail declares it with a ``Result[Success, Errors]`` return annotation.
``Errors`` is an ``ExitCodeEnum`` subclass holding the ``ExitCode`` values the task may return.
The body returns ``Ok`` with the outputs, or ``Err`` with the declared member:

.. code:: python

    from aiida.engine import Err, ExitCode, ExitCodeEnum, Ok, PortModel, Result, graph, task

    class DivisionErrors(ExitCodeEnum):
        ZERO_DENOMINATOR = ExitCode(410, 'The denominator is zero.')

    class InputErrors(ExitCodeEnum):
        NEGATIVE_NUMERATOR = ExitCode(411, 'Negative numerator: {value}')

    @task
    def divide_signed(numerator: float, denominator: float) -> Result[float, DivisionErrors | InputErrors]:
        if denominator == 0:
            return Err(DivisionErrors.ZERO_DENOMINATOR)
        if numerator < 0:
            return Err(InputErrors.NEGATIVE_NUMERATOR.exit_code.format(value=str(numerator)))
        return Ok(numerator / denominator)

    @task
    def recover_zero(error: DivisionErrors) -> float:
        return 0.0  # neutral fallback

    @task
    def recover_negative(numerator: float, error: InputErrors) -> float:
        return abs(numerator)  # fall back to the magnitude

    @graph
    def ratio_signed(numerator: float, denominator: float) -> float:
        value, error = divide_signed.bind(catch=True)(numerator=numerator, denominator=denominator)
        if error is None:
            selected = value
        elif error is DivisionErrors.ZERO_DENOMINATOR:
            selected = recover_zero(error=error)
        else:
            selected = recover_negative(numerator=numerator, error=error)
        return selected

Use ``target.bind(catch=True)(...)`` to explicitly capture a task's declared failures.
The ``catch`` option accepts only the boolean literals ``True`` and ``False``.
Omit it or use ``catch=False`` to get only the success value; a failed task then fails the graph instead of producing an error value.
You can combine it with a call-site name in the same modifier: ``target.bind(alias='attempt', catch=True)(...)`` or ``target.bind('attempt', True)(...)``.
Use ``catch=True`` as a keyword when you want to capture failures without naming the call site.
With ``catch=True``, a call exposes a ``(value, error)`` pair that you can unpack.
On success the error arm is absent; on a declared failure the value arm is absent.
The success arm passes the value through, and each declared member routes to its own handler task.
Only the present arm creates data nodes; the absent arm reaches downstream inputs as ``None``.
The success type may be structured: a ``PortModel``, a pydantic model, or a named tuple declares a ``value`` namespace, stored field by field, and consuming tasks take the model as their input type:

.. code:: python

    class Quotient(PortModel):
        ratio: float

    @task
    def divide_quotient(numerator: float, denominator: float) -> Result[Quotient, DivisionErrors]:
        if denominator == 0:
            return Err(DivisionErrors.ZERO_DENOMINATOR)
        return Ok(Quotient(ratio=numerator / denominator))

    @task
    def read_quotient(value: Quotient) -> float:
        return value.ratio

Only static namespaces are supported; dynamic outputs stay out of graph tasks.
Error inputs arrive as the enum member itself, typed by the annotation, so handlers match on members directly.
Branches test the arms with ``is None`` and ``is not None``, or match one declared member with ``is`` and ``is not``, such as ``if error is DivisionErrors.ZERO_DENOMINATOR``.
An unknown compared name fails when the graph is built.
A branch nests inside an error arm, so each declared member routes to its own handler task with the dispatch visible in the body.

A caught failure still sets the child's exit status, but dependent steps can run and read the error value.
Uncaught failures, undeclared failures, exceptions, and missing required outputs prevent dependent steps from starting and cause the graph to fail.
A task without ``Result`` keeps its behavior too: returning an ``ExitCode`` exits the child with that status.
``Err`` accepts a member or its ``ExitCode`` value, formatted to fill a message template; anything else fails the task itself, as do bare returns from a ``Result`` task.

Error enums need unique positive statuses with string messages; statuses must not clash with the engine exit codes.

Process classes cannot annotate their returns, so a ``CalcJob`` or ``WorkChain`` task declares its failures with ``errors``.
The enum maps exit statuses to declared members.
When you use ``bind(catch=True)`` on a mapped task, a single success output becomes ``value``; multiple outputs keep their names under ``value``.
The mapped failure is exposed as ``error``:

.. code:: python

    from aiida.calculations.shell import ShellJob
    from aiida.orm import Code, SinglefileData

    class ShellErrors(ExitCodeEnum):
        COMMAND_FAILED = ExitCode(400, 'The command failed.')

    fail = task(
        ShellJob,
        inputs={'nodes': {'text': SinglefileData}},
        outputs={'stdout': SinglefileData},
        errors=ShellErrors,
    )

    @task
    def recover_shell(error: ShellErrors) -> str:
        return f'recovered from {error.status}'

    @task
    def read_stdout(content: SinglefileData) -> str:
        return content.get_content()

    @graph
    def recover_failing(text: SinglefileData, code: Code, arguments: list[str]) -> str:
        ran = fail.bind(catch=True)(code=code, arguments=arguments, nodes={'text': text})
        if ran.error is not None:
            selected = recover_shell(error=ran.error)
        else:
            selected = read_stdout(content=ran.value.stdout)
        return selected

A caught child finishing with a mapped status counts as completed, with its success outputs absent.
``errors`` takes one enum or a union of them, and a process class that already declares an ``error`` output cannot take it.

.. _topics:workflows:graphs:retries:

Retrying declared failures
^^^^^^^^^^^^^^^^^^^^^^^^^^

A ``while`` loop retries a fallible task: its body unpacks the ``Result`` on every iteration, and the condition reads the latest error arm.

.. code:: python

    from aiida.engine import RestartErrors
    from aiida.orm import StructureData

    class StepErrors(ExitCodeEnum):
        UNSTABLE = ExitCode(410, 'Unstable step.')

    @task
    def run_step(structure: StructureData, attempt: int) -> Result[float, StepErrors]:
        if attempt < 2:
            return Err(StepErrors.UNSTABLE)
        return Ok(1.5)

    @task
    def should_restart(error: StepErrors | None, attempt: int, max_attempts: int) -> bool:
        return error is not None and attempt < max_attempts

    @graph
    def restartable(structure: StructureData, max_attempts: int) -> float:
        attempt = zero()
        value, error = run_step.bind(catch=True)(structure=structure, attempt=attempt)
        retry = should_restart(error=error, attempt=attempt, max_attempts=max_attempts)
        while retry:
            attempt = step(attempt=attempt)
            value, error = run_step.bind(catch=True)(structure=structure, attempt=attempt)
            retry = should_restart(error=error, attempt=attempt, max_attempts=max_attempts)
        return ensure(value=value, error=error)

Here ``zero`` seeds the counter, ``step`` increments it, and ``ensure`` returns the value or fails when no attempt succeeded.
Each iteration rebinds every unpacked name, so an arm the latest attempt left absent reads as ``None``.
``_`` discards an arm without carrying it into the next iteration.
``RestartErrors`` names the failures of the restart machinery itself, with the statuses ``BaseRestartWorkChain`` uses (301, 302, 401, 402), so a task that gives up after the last attempt can return ``Err(RestartErrors.UNHANDLED_FAILURE)``.

.. _topics:workflows:graphs:control_flow:

Subgraphs, branches, and loops
------------------------------

Call one graph from another to reuse a workflow:

.. code:: python

    @graph
    def outer(x: int, y: int, z: int) -> int:
        inner = multiply_add(x=x, y=y, z=z)
        return add(x=inner, y=x)

Use ``if`` to choose which tasks run.
Each arm holds a sequence of assignments, ``if`` branches, ``while`` loops, and ``dataflow()`` blocks.
A name assigned in every arm is available after the branch, with the value of the arm that ran:

.. code:: python

    @graph
    def choose(x: int, refine: bool) -> int:
        if refine:
            coarse = add(x=x, y=1)
            chosen = add(x=coarse, y=10)
        else:
            chosen = add(x=x, y=2)
        return chosen

Only one arm assigns ``coarse``, so ``coarse`` stays inside that arm.
A name that only some arms assign must be bound before the ``if``; an arm that does not assign it keeps the prior value.
Without an ``else``, the test failing keeps the prior value:

.. code:: python

    @graph
    def maybe_bump(x: int, flag: bool) -> int:
        total = add(x=x, y=1)
        if flag:
            total = add(x=total, y=10)
        return total

The same rule applies across all arms of an ``elif`` chain.
Building the graph fails if code after the branch reads a name that some arm leaves unassigned without a prior binding; the error names that arm.
If the arms assign values of different types to a name, the name accepts either type after the branch.
When choosing between two namespaces, use namespaces with the same fields.
Do not use the reserved name ``condition`` inside a branch.

A ``while`` tests a bound name or a task call before every iteration.
The body rebinds names bound before the loop, with task calls, inline expressions, ``if`` branches, or nested ``while`` loops.
A tested name must be rebound in the body; a tested call runs again after every iteration:

.. code:: python

    @task
    def subtract(x: int) -> int:
        return x - 1

    @task
    def positive(x: int) -> bool:
        return x > 0

    @graph
    def count(x: int, keep_going: bool) -> int:
        while keep_going:
            x = subtract(x=x)
            keep_going = positive(x=x)
        return x

``while`` takes no ``else``.
If the loop never runs, its variables keep their initial values.
A loop still running after 1000 iterations fails the graph process.

A loop can carry a plain Python value, such as a counter that an inline expression updates:

.. code:: python

    @graph
    def count_down(x: int, steps: int) -> int:
        keep_going = steps > 0
        while keep_going:
            x = subtract(x=x)
            steps = steps - 1
            keep_going = steps > 0
        return x

Provenance
----------

AiiDA records the graph run, the task runs, and their data:

* The graph run is a process node.
* Each task run is a child process node, with a call link named after its call site in the graph.
* A task in a branch arm or loop iteration is called by the graph run itself. Its call-link label identifies the selected arm (``branch_1__if__add`` or ``branch_1__else__add``) or iteration (``loop_2_iteration_1__add``). Branches number independently of other call sites. An ``elif`` is a nested ``if`` in the ``else`` arm, so its call-link label follows both arms, as in ``branch_1__else__branch_1__if__add``.
* A nested graph call is a child graph process node with its own task runs.
* Each annotated task input and output is a data node linked to the task node.

AiiDA stores plain Python inputs and outputs as nodes automatically; passing an existing node reuses it.
This conversion uses :ref:`to_aiida_type <topics:data_types:core:conversion>` and covers types with a registered conversion, such as ``int``, ``float``, ``str``, ``bool``, ``list``, and ``dict``.
For other types, annotate the port with a ``Data`` subclass or register a conversion.
For a ``PortModel`` input, each field is converted and stored as its own node.
Literal values in the graph body, such as the ``1`` in ``add(x=x, y=1)``, are stored only when their task runs, so an ``if`` arm that is not taken creates no nodes.

Task functions receive the types their annotations declare: Python values for Python annotations, nodes for ORM annotations.
Values a task computes but does not return leave no trace in the provenance graph, and neither does the computation of a helper task.

.. _topics:workflows:graphs:inspecting:

Checking a graph before launch
------------------------------

Call ``multiply_add.build()`` to check the graph without running any tasks.
Pass the result to :py:func:`~aiida.engine.processes.graphs.viz.to_mermaid` to draw it with a `Mermaid renderer <https://mermaid.live>`_.
See :ref:`internal_architecture:graphs:inspecting` for examples of the serialized graph and the Mermaid source.

Failures and restarts
---------------------

Tasks that depend on a failed task never start; independent tasks still run, and the graph then exits with ``ERROR_TASK_FAILED``.
A caught ``Result`` failure is not a failure in this sense: the child exits with the declared status, the graph can branch on it, and the graph itself can exit cleanly; see :ref:`topics:workflows:graphs:declared_failures`.
A graph that resumes after an interruption does not rerun finished work.
Caching applies to tasks as to any other process.

Known limitations
-----------------

Under development
^^^^^^^^^^^^^^^^^

These are gaps in the current implementation, expected to be closed with further development:

* **Coarse error handling:** an undeclared task failure fails the graph, see `Failures and restarts`_. Graphs can branch and retry on declared failures; see :ref:`topics:workflows:graphs:retries`. Reusable error handlers and partial reruns are not yet available.
* **No mixed provenance:** graphs with tracked tasks record their provenance. Pure graphs can run without provenance, but a recorded graph cannot selectively omit provenance for individual tasks.
* **No dry runs:** graph metadata rejects ``dry_run``.
* **Local function tasks:** a function task runs in the interpreter that runs the graph, on a daemon worker when submitted. Running it on a remote computer is not yet supported.
* **Serial loops:** a ``while`` runs one iteration at a time. Running a task over each item of a collection in parallel requires container data types, which are in development.
* **No per-iteration outputs:** a graph output holds one node, so a loop cannot return one result per iteration, such as the trajectory of each relaxation step. A task can copy the values into one list node, without links to the original nodes. Container data types, in development, will hold the original nodes in one output.
* **No value validators:** port types are checked, and ``PortModel`` fields reject pydantic validators; check values inside a task.
* **Source-only authoring:** graphs are written as Python source. A graphical editor is planned.

Design constraints
^^^^^^^^^^^^^^^^^^

These follow from how graphs work and are expected to stay:

* **Static ports:** every task and graph input and output is declared statically; a dynamic namespace is usable only after a task declares its contents, see :ref:`topics:workflows:graphs:dynamic_namespaces`.
  These declarations allow AiiDA to check the whole graph before launch.
* **Whole-port type variables:** ports hold node types, and a ``List`` or ``Dict`` node records no element types. A ``TypeVar`` therefore annotates a whole port, such as ``a: T``; one inside another annotation, such as ``list[T]``, is rejected.
* **Untyped adapted spreads:** a pydantic model or named tuple input is converted to a ``PortModel`` at declaration, but type checkers read the original class, so mypy reports ``Argument after ** must be a mapping`` for ``**bundle``. The graph runs regardless; declare a ``PortModel`` for a type-checked spread.

.. _topics:workflows:graphs:python_blocks:

Experimental Python blocks
--------------------------

.. warning::

   This opt-in experiment is not the default ``@graph`` compiler or a stable API.
   It proves checkpointable orchestration **between** atomic Python blocks, not
   resumable arbitrary Python frames. There is no public pause-at-block API yet.

The broader objective is ordinary Python as the baseline, with provenance,
durable checkpointing, and worker execution as independent opt-in capabilities
and strict contracts at AiiDA boundaries. This PoC evaluates one **durable
orchestration mechanism**, not that complete capability model. Preserving the
existing defaults for this experiment does not establish target defaults or
final public syntax.

``aiida.engine.processes.graphs.python_blocks.python_block_graph`` reads source
without running the graph body. It groups plain statements into compiled Python
blocks, separated by explicit function-task calls. Blocks can call arbitrary
plain helpers and use normal Python computations, comprehensions, and local
``if``/``while``/``for`` control flow. There is no expression DSL or builtin
signature registry in this mode. The scheduler sees blocks and tasks, not
individual operations inside a block. Importing its defining module still runs
module-level code and decorators. Generated block functions preserve local
scoping and closures without retaining Python frames; a local read before
assignment cannot fall back to a module global. The guarantee is no graph-body execution
during building or validation, not that no Python code ever executes.

The experiment deliberately supports only:

* Importable, module-level synchronous graph functions without closures.
  Source and module references reconstruct blocks; blocks do not serialize raw
  code objects or Python frames. Keep referenced modules/helpers available and
  unchanged between saving and restoring.
* Annotated graph and task boundaries, including native scalars, collections,
  ``Data`` types, and port namespaces. Graph parameters may have finite JSON
  defaults. Variadic boundaries are not supported.
* Explicit calls assigned to a name or unpacked into names, using a module-level
  task or graph handle. Omitted arguments keep the callee's defaults. Computed
  arguments run in a preceding Python block in Python evaluation order.
  Starred arguments and assignment expressions in arguments reject at build
  time. Outside ``dataflow()``, calls run in source order even without value
  dependencies.
* ``with dataflow():`` blocks, at the top of a graph body, branch arm, or loop
  body. Steps inside the block are ordered by their wired values; steps before
  and after it wait for the whole block, and function tasks inside it are
  submitted so that independent calls overlap. Python blocks that import,
  reference module-level names other than side-effect-free builtins, or touch
  ``list``/``dict`` live values keep source order among themselves (together
  with branches and loops containing such blocks); task and graph bodies are
  outside this guarantee. Nested blocks, blocks with arguments or ``as``
  targets, and ``return`` inside a block reject at build time.
* Live locals with explicit builtin annotations: ``bool``, ``int``, ``float``,
  ``str``, and recursively nested ``list[T]`` or ``dict[str, T]`` over those
  types. Empty containers and shared references are supported. Exact builtin
  runtime types are required: subclasses, cyclic containers, wrong member/key
  types, unparameterized collections, arbitrary classes, and ``Any`` are not
  supported as explicitly annotated local state. The parser does not evaluate
  local annotation code. Values from graph inputs and task outputs use their
  boundary declarations instead: Python sees native counterparts of convertible
  nodes, other nodes unchanged, and selected fields of port namespaces.
  A conservative name-use analysis determines live state; it can request
  annotations for values later overwritten. Block temporaries need not serialize.
  Runtime checks validate outputs and captured inputs after a block, including
  mutation without rebinding. Helpers must not retain live-state references in
  module globals or mutate them after the block completes.

  The enclosing graph checkpoint serializes its complete state in one pass:
  aliases between its local lists/dicts survive tasks, nested control regions,
  and checkpoint restoration. Mutation is visible through those aliases, just
  as in ordinary Python; historical passed-step values are not immutable
  snapshots. No alias identity is promised **through** process argument/output
  adapters: a child task/subgraph is a separate process boundary.
  Module-global aliases and mutations are outside the checkpoint
  contract. Failed blocks can mutate in-memory state before raising; restoration
  uses the last committed checkpoint, not a rollback of arbitrary Python effects.
* A final return, which may name an output, select a declared output field,
  return a call directly, or regroup existing output leaves into named outputs.
  A recorded graph cannot return a freshly computed plain value. A pure graph
  explicitly launched with ``metadata={'store_provenance': False}`` may return
  a native value instead; see the native launch example below.

Tracked calls nested in other expressions, ``for`` or exception handling, nested definitions, unsupported ``with`` forms, suspension,
``global``/``nonlocal``, deletion, and dynamic scope inspection/evaluation are
unsupported. Local bindings cannot shadow module-level task/graph handles.
Plain helpers can have their own internal implementation, but must not hide
tracked calls. Direct hidden task/graph calls reject; an execution-scoped guard
rejects hidden synchronous process creation (including ``task.run()``,
``run()`` and ``submit()``) before creating a process node, instructing callers
to move the call to an explicit boundary. The guard resets on exceptions.
This is cooperative policy enforcement, **not a sandbox**: threads, subprocesses,
external services, module-global mutations, and helper side effects are not
captured or made durable.

``workflow.build()``, ``workflow.validate()``, and launch through ``run`` or
``submit`` share one canonical validated-build path with two tiers of checks,
both run before any graph body or worker dispatch:

* **Boundary checks** always run, need no extra dependency, and take
  milliseconds. They cover the supported language subset, task/graph
  signatures, live locals against the ports they feed, and the
  structural validation of the compiled graph (for example a graph return
  annotation that the returned task output cannot satisfy).
* **Static type checking** runs ``mypy`` in-process on the declaring module
  when it is installed (``aiida-core[typecheck]``); without ``mypy`` only
  boundary checks run and live locals crossing a boundary need explicit
  annotations. ``mypy`` diagnostics show the original source line and underline
  the reported range when available. Diagnostics are scoped to the graph function, so a
  bad graph in the same file does not fail a good one, while missing
  imports and analysis failures stay fatal. ``validate(*, strict=True)``
  additionally rejects unknown static types feeding a port as a build error.

.. code-block:: console

   $ verdi config set graphs.mypy_config /path/to/mypy.ini

The checker uses the project's own configuration, resolved by explicit
``config_file`` argument, then the ``graphs.mypy_config`` option, then
``mypy`` project discovery from the declaring module (``pyproject.toml``,
``mypy.ini``), then ``mypy`` defaults, exactly as a command-line run from
that directory would. ``mypy`` keeps a persistent incremental cache in
``<AiiDA config folder>/cache/mypy``: a cold check takes seconds, a warm one
well under a second. Live-local types are inferred from ``mypy`` where
possible, so ordinary helpers and internal temporaries need not be
annotated: untyped calls and internal ``Any`` are allowed, and the
``var-annotated`` diagnostic for otherwise unknown internal variables is
disabled. Unknown types are not proof
that an AiiDA boundary is safe: actual boundary values are still validated at
runtime before task dispatch. Imported modules are followed
silently: their declared signatures inform checking, but this does
not audit all imported helper bodies or prove their purity. Only complete
checker/build success is cached, so a checker failure can be retried. Each
declaration handle owns its cache; nested graph handles reuse their own
successful result. Launch inputs are still validated on every invocation and
values/results are never cached. Stored IR restoration validates its
structural/version contract without running the checker at every worker tick.

The bounded cache assumes the declaration, annotations, referenced source and
dependencies, and the fixed checker configuration remain unchanged during the
handle's lifetime. Construct a new handle after editing that environment. This
is not a comprehensive dependency fingerprint.
Automatic source checking is scoped to the experimental graph entry point;
existing compiled graphs and standalone task launch APIs are not globally
retrofitted. Task/subgraph calls inside the checked source retain their annotated
callable signatures. Python condition truthiness is preserved, including
non-boolean scalar conditions; static type checking does not require every
``if``/``while`` test to have type ``bool``.

Explicit type contracts remain required at task/graph boundaries. More
annotations in ordinary Python make ``validate()`` more useful, but absent
helper annotations do not themselves reject a graph. Tests accept an untyped
helper passed directly to a typed task, retain static rejection of a known wrong
call, and reject a wrong actual untyped result before creating the task node.
No helper needs an AiiDA decorator merely because a block calls it. Live locals
that cross a boundary keep their explicit annotations wherever ``mypy`` cannot
infer a supported type; the compiled graph records them as port declarations
and checks them against actual values at runtime. ``validate(*, strict=True)``
rejects locals whose static type stays unknown.

Recovery and execution limits
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Each completed block exposes an engine ``Continue`` boundary, as do inline
tasks. These new block boundaries are not claimed to match the default
compiler's expression-chain checkpoints or rerun cost. The checkpoint stores
finished-step positions and declared live scalar values. Restoring a **completed save** after a block or task does not repeat it.
A crash before that checkpoint is saved can repeat a block's side effects or a
completed task. This is not exactly-once execution, a transaction with external
systems, or resumability inside a block; use deterministic/idempotent helpers.

The following save/restore example uses the existing **recorded**
process/checkpoint path. It returns the task's existing created node, preserving
workflow ``RETURN`` link rules. The separate pure-native launch path below
creates no scientific nodes. Plain blocks create no separate provenance nodes.
Blocks run synchronously on the graph runner: blocking helpers can stall its
event loop. There is no worker isolation or daemon-safety claim, and the example
below does not start a daemon.

Runnable save/restore example
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Save the following as ``/tmp/python_block_example.py`` (it must be importable,
not defined in ``__main__``):

.. code-block:: python

    from pathlib import Path
    import typing as t
    from aiida.engine import task
    from aiida.engine.processes.graphs.python_blocks import python_block_graph

    LOG = Path('/tmp/python-block-mwe-events.txt')

    def note(message: str) -> None:
        with LOG.open('a') as handle:
            handle.write(f'{message}\n')

    def prepare(value: int) -> int:
        note('prepare')
        return sum(number * number for number in range(value))

    @task
    def increment(value: int) -> int:
        return value + 1

    @python_block_graph
    def workflow(value: int) -> int:
        temporary: t.Callable[[int], int] = lambda number: number * 2
        prepared: int = prepare(value)
        for index in range(2):
            prepared += temporary(index)
        result = increment(value=prepared)
        note(f'final:{result}:{prepared}')
        return result

Save this instrumentation harness as ``/tmp/python_block_mwe.py``. The private
``_do_step`` calls deliberately stop at the two known scheduler boundaries for
this experiment; production code normally launches the handle with ``run``.

.. code-block:: python

    import json
    import sys
    from pathlib import Path
    from aiida import load_profile
    from aiida.common.links import LinkType
    from aiida.engine.persistence import AiidaCheckpointPersister
    from aiida.engine.processes.graphs.process import GraphProcess
    from aiida.engine.processes.states import Continue
    from python_block_example import LOG, workflow

    load_profile('block-poc')
    persister = AiidaCheckpointPersister()
    checkpoint = Path('/tmp/python-block-mwe-checkpoint.json')
    if sys.argv[1] == 'save':
        LOG.unlink(missing_ok=True)
        workflow.validate()
        print('build events:', LOG.read_text().splitlines() if LOG.exists() else [])
        print('steps:', [step.kind for step in workflow.build().steps])
        process = GraphProcess(inputs=workflow.get_launch_inputs(value=4))
        try:
            assert isinstance(process._do_step(), Continue)
            assert isinstance(process._do_step(), Continue)
            calls = process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
            assert len(calls) == 1
            persister.save_checkpoint(process)
            checkpoint.write_text(json.dumps({'pid': process.pid, 'task_pk': calls[0].node.pk}))
            print('saved live state:', process._run_state.to_dict()['passed'])
            print('saved task count:', len(calls))
            print('events at save:', LOG.read_text().splitlines())
        finally:
            process.close()
    else:
        saved = json.loads(checkpoint.read_text())
        process = persister.load_checkpoint(saved['pid']).decode()
        try:
            process.execute()
            assert process.node.is_finished_ok
            calls = process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
            print('restored output:', process.outputs['result'].value)
            print('task count:', len(calls))
            print('original task reused:', len(calls) == 1 and calls[0].node.pk == saved['task_pk'])
            print('events after restore:', LOG.read_text().splitlines())
        finally:
            process.close()

From this worktree, use an isolated SQLite/no-broker configuration. The ``y``
acknowledges the development-version warning for this temporary configuration:

.. code-block:: console

    $ export AIIDA_PATH=$(mktemp -d /tmp/python-block-aiida-XXXXXX)
    $ printf 'y\n' | uv run verdi presto --no-broker -n --profile-name block-poc
    $ uv run python /tmp/python_block_mwe.py save
    $ uv run python /tmp/python_block_mwe.py restore

Observed output, excluding logger/environment warnings, with the two phases
running in separate Python interpreters:

.. code-block:: text

    build events: []
    steps: ['python_block', 'process', 'python_block']
    saved live state: {'0': {'prepared': 16}}
    saved task count: 1
    events at save: ['prepare']
    restored output: 17
    task count: 1
    original task reused: True
    events after restore: ['prepare', 'final:17:16']

The lambda stays inside the first block; only ``prepared`` crosses its boundary.
The focused tests additionally save/restore after the first block and after the
final block, check runtime types, reject hidden launches without creating child
nodes, and exercise normal block-local ``if``/``while``/``for`` execution:

.. code-block:: console

    $ uv run pytest -n "$(( $(nproc) / 2 ))" tests/engine/processes/graphs/test_python_blocks.py

Next bounded gates (not implemented)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The continuation model stays with the existing ``GraphIR`` control nodes and
``GraphRun`` state, not a parallel Python-stack or replay representation. A
``PythonBlock`` has explicit input/output declarations usable by existing
regions. Its successful completion requests a yield on the current scheduler
tick; the request propagates through region advancement before settlement, and
``GraphProcess`` returns ``Continue``. That request does not mean a durable
checkpoint has already been committed. A low-level, hand-composed branch IR
regression checks that propagation and restoration without enabling branch
source compilation.

Task-containing ``if``/``else`` and ``while`` statements now lower to the existing
``BranchControl`` and ``LoopControl`` regions, recursively. Each condition is
an ordinary Python block: evaluated once on branch entry, and once before the
first loop iteration and after each completed iteration. Both-arm and one-arm
task branches, nested branches in loops, loops in branches, and nested loops
use the same scheduler and checkpoint propagation. Branch outputs must be bound
on both paths or before entry. Loop-carried outputs need initial bindings for
the zero-iteration path. Scalar task outputs and native block results can feed
the next block/task; a final tracked task is required when the selected value
could be native. Loops retain the scheduler's 1000-iteration limit.

For example (with the ``increment`` task above)::

    @python_block_graph
    def nested(value: int, limit: int) -> int:
        while value < limit:
            if value % 2:
                value = increment(value=value)
            else:
                inner: int = 0
                while inner < 2:
                    value = increment(value=value)
                    inner += 1
        result = increment(value=value)
        return result

The regression suite saves/loads through ``AiidaCheckpointPersister`` at every
one of 13 successive scheduling transitions in a mixed example, including inner
loop state and completed tasks. Saved helper events are not replayed and saved
task identities are retained. This is recovery from committed checkpoints,
not exactly-once effects in crash-before-save windows or daemon restart proof.

Cross-boundary ``break``/``continue``/early ``return``, ``while/else``, and
exception handling fail at build time. Ordinary block-local loop control remains
Python. Nested ``python_block_graph`` calls now compile as ``GraphCall`` boundaries.
Each child remains an independently recorded graph process, with its own
checkpoint. Recursive calls reject at build time. The fresh-interpreter MWE
``tests.engine.processes.graphs.programs.python_block_restore`` saves a real
graph tree during a child block, after its task, after child completion, and
after an iteration. A separate interpreter reloads unfinished processes through
``AiidaCheckpointPersister`` and runs them to the same output (7), retaining
completed task/child identities and exactly six saved/remaining file events.
This is actual local checkpoint restoration, not mocked dispatch or daemon
execution. Run the MWE only with a disposable, explicitly selected profile;
the save phase deliberately exits immediately after a committed checkpoint. Mutable live state and
aliasing remain excluded, and declaration-time annotation requirements on the
existing ``@task`` decorator are unchanged.


Real worker evidence and remaining limits
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``test_python_block_daemon.py`` starts only fixture-owned, isolated SQLite /
ZeroMQ test profiles. Actual daemon workers execute nested recorded Python-block
graphs and return 5 (or 16 with aliased mutable local state). PID-tagged file
effects distinguish worker execution from in-process launcher tests. Restart
cases pause a running loop, wait for its child calls to terminate and its
checkpoint to exist, then either gracefully restart workers or send ``SIGKILL``
to the fixture-owned worker. Existing ZeroMQ redelivery reconstructs the saved
paused graph without ``revive_processes``. After its RPC recipient becomes
reachable, an explicit play completes the scalar graph with 21 or the mutable
variant with 232. Previously saved child/task identities remain present, and
all 30 expected helper effects occur in order without duplicates. Different
before/after worker PIDs prove reconstruction on replacement workers.

This evidence is limited to a **committed paused checkpoint with no pending
children** and a live broker/circus supervisor. It does not cover arbitrary
crashes inside blocks or child dispatch, full broker restart, split-brain
workers, or exactly-once effects across an uncommitted checkpoint window.
RPC requests can time out or report ``Recipient not found`` while dead-peer
detection/redelivery is in progress; tests poll for eventual readiness before
playing the process. A request made immediately after restart is not proof of
permanent recipient loss. Do not blindly revive a process during that window:
manual recreation can duplicate execution.

**Inline ordinary Python is the accepted execution contract.** A synchronous
block runs on its AiiDA runner without preemption. Blocking helpers occupy that
runner/event loop and can delay heartbeat, cancellation, shutdown, and other
co-located work. Cancellation and shutdown are observed when the block returns
control to the engine. Actual worker submission and parallel task boundaries
remain explicit AiiDA execution mechanisms; scheduling alone does not make
arbitrary synchronous Python preemptible. No thread or per-block subprocess
runtime is selected or required.

A historical test-only subprocess alternative remains in
``block_isolation_probe.py``. It measured a responsive heartbeat during a
0.3-second helper, but about 2.2 seconds end to end, fresh globals/ContextVars,
and copied input state. Its cancellation/ORM-transport evidence does not make
it the graph runtime or preserve parent aliases. It is not a user-facing
execution option or security sandbox.

An earlier baseline ``WaitProcess`` diagnostic reported ``Recipient not found``
after restart, but subsequent repeated isolated runs recover automatically.
``tests/engine/test_daemon_recovery.py`` now asserts eventual recovery and kill
of that baseline independently of the compiler. No broker lifecycle fix was
made: permanent loss was not reproduced in these reruns, and the earlier
single failed status request does not establish its cause. A general automatic
recovery claim still requires evidence outside the paused checkpoint window.

Pure native graph launches
^^^^^^^^^^^^^^^^^^^^^^^^^^

A pure experimental graph with **no explicit task or subgraph placements** can
select provenance-independent execution using ordinary outer launch metadata.
Save this declaration in an importable ``native_example.py`` on ``PYTHONPATH``
(not in ``__main__``):

.. code-block:: python

    from aiida.engine.processes.graphs.python_blocks import python_block_graph

    @python_block_graph
    def native_sum(value: int) -> int:
        result: int = value
        for index in range(3):
            if index:
                result += index
        return result

From a separate client with its AiiDA profile loaded:

.. code-block:: python

    from aiida.engine import run, submit
    from aiida.manage import get_manager
    from native_example import native_sum

    outputs = run(native_sum, value=2, metadata={'store_provenance': False})
    assert outputs == {'result': 5}  # Native int, not an Int node.

    # Requires a running configured daemon with the same importable module.
    handle = submit(native_sum, value=2, metadata={'store_provenance': False}, wait=True)
    persister = get_manager().get_runner().execution_persister
    assert handle.result(persister=persister) == {'result': 5}
    handle.delete(persister=persister)

This same capability selection and declaration/input validation runs through
``Runner.run`` and ``Runner.submit``. No scientific process, data, or link rows
are created. The native result uses exact ``bool``, ``int``, ``float``, or ``str``
types. A blocking ``run`` retrieves and discards its successful completion
checkpoint; failed checkpoints remain available for explicit cleanup. A local
non-broker ``Runner.submit`` schedules on that runner's own loop, which the
caller must drive. Broker submissions return immediately unless ``wait=True``.
``run_get_node`` and ``run_get_pk`` reject before executing, because this run has
no scientific node or PK. Recorded defaults and ordinary compiled graphs are
unchanged; a recorded graph still cannot return freshly computed data.

The provisional ``aiida.engine.ExecutionHandle`` contains only execution UUID
and profile UUID and survives serialization. Its ``status``, ``result``, and
``delete`` methods require an explicitly supplied execution persister and reject
profile-identity mismatches. Result retrieval retains the checkpoint for repeated
reads, raises ``InvalidOperation`` while pending, and re-raises recorded failure
or kill exceptions after termination. Missing/deleted checkpoints raise
``PersistenceError``; no scientific tombstone distinguishes an unknown UUID from
an explicitly cleaned result. Deletion rejects active executions, respects
backup retention, and is retryable after successful deletion. It is not a kill
or cancellation API. The persister's lower-level deletion API assumes the caller
has already established that execution has stopped.

This bounded adapter currently accepts only outer metadata
``{'store_provenance': False}`` and an empty ``runtime_config``. Mixed unrecorded
graphs with explicit tasks/subgraphs reject **before creating checkpoints or
nodes**, with an actionable placement-policy error. This is a temporary
capability limit, not a decision to reject such graphs permanently. In
particular, outer recording disablement does not silently disable every child's
provenance. Per-placement inheritance/overrides, unrecorded producers feeding
recorded consumers, and fresh recorded graph outputs require separate policy
agreements. No workflow ``CREATE`` links, hidden creators, or covert records
implement native results.

The pure body is one atomic Python block, including its ordinary nested loops
and branches. It intentionally blocks its runner until it returns. Checkpoints
are reconstructable only at actual engine boundaries, not in the middle of
that block; cancellation/shutdown becomes observable when control returns.
Worker tests recover a committed paused pre-body checkpoint automatically after
worker replacement, then play the same UUID to completion, with one helper effect
and zero Node rows. This is not proof of arbitrary crash recovery or exactly-once
side effects inside the body.

UUID-addressed execution checkpoint foundation
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``aiida.engine.persistence.ExecutionCheckpointPersister`` persists the existing
generic process state machine without a scientific process/data node. A generic
process already owns a UUID and typed native ports; it does not need a second
execution-record lifecycle. Its payload includes inputs, continuation, status,
and native results. The stable UUID resolves the **latest committed** payload,
not an immutable digest from an earlier dispatch envelope.

The profile-owned namespace is ``checkpoints/executions-v1/<UUID>.pkl``. Each
single file has an explicit version header and SHA-256 checksum over the existing
checkpoint-pickle payload. Publication stages a complete file, fsyncs it,
atomically replaces the UUID address, and fsyncs the containing directory.
An update interrupted before replacement leaves the previous committed state;
a failure after replacement can leave the new complete state committed. No
exactly-once effects, concurrent-writer exclusion, or distributed lease is added.
Only trusted profiles may be deserialized; the defining process module and its
dependencies must remain available.

This is an additive, versioned on-disk namespace: no database schema changes,
backfill, or reinterpretation of existing node checkpoint files is required.
Existing profile backups recursively include it (unfinished dotfiles excluded),
and node-based checkpoint GC ignores it even during full maintenance. Older
code cannot execute these new checkpoints, but must not reinterpret them as
node-owned files. Scientific archive export is not execution-state backup.

Completed native results are retained at their execution address until explicitly
loaded and discarded by the caller. ``delete_checkpoint`` is idempotent and
raises an actionable retention error if a reader/backup or unavailable locking
defers deletion, so callers can retry instead of silently losing the result. Callers must stop
execution before deleting its checkpoint; deleting an active execution is not
a cancellation protocol. No automatic expiry or covert provenance recording is
introduced. Missing, unsupported-version, and corrupt checkpoints have distinct
errors. Fresh-interpreter tests reconstruct the same UUID, complete with a native
result, save completion back to the same address, and verify **zero Node rows**.

Pure experimental graphs now use this foundation through ``run``, ``submit``,
and the canonical Runner adapter described above. Ordinary recorded submissions
retain their existing provenance guards. Per-placement inheritance and
unrecorded-producer to recorded-consumer policy remain separate integration
contracts; outer ``metadata.store_provenance=False`` is not a transitive
instruction to change every child's placement configuration.

The internal continuation route ``execution:<canonical-UUID>`` now delegates to
AiiDA's existing generic process launcher, configured with the UUID persister
and the worker's loop communicator. It never falls back to ORM node lookup;
ordinary numeric process IDs and node UUID strings keep their existing route.
Malformed references or missing checkpoints are errors, not a request to create
replacement scientific nodes. The worker's loaded profile selects the storage
namespace; a message cannot select an arbitrary path/profile.

``aiida.engine.processes.execution.ExecutionProcess`` adds checkpoint commits to
the existing generic state-entry and pause/play hooks, not a parallel state
machine. Its RPC address is the execution UUID, distinct from the prefixed
continuation reference. Native outputs and terminal states remain checkpointed
for explicit result retrieval/deletion. Existing broker task ownership and
same-worker duplicate-subscriber handling apply. No new cross-worker lease or
split-brain guarantee is introduced.

``tests/engine/processes/test_execution.py`` exercises this route on isolated
real AiiDA daemon workers: a pure-Python sequence without children completes
with native ``[1, ..., 20]`` and **zero Node rows**. It pauses after a committed
counter, gracefully restarts or SIGKILLs its fixture-owned worker, waits for
automatic redelivery, and explicitly plays the saved execution. The original
UUID resolves advancing and completed state; committed effects remain present
without duplication in this tested paused window. A completed redelivery does
not rerun the body. This is not yet the user-facing graph/task launch metadata
adapter, per-placement policy, or a general arbitrary-crash exactly-once claim.
