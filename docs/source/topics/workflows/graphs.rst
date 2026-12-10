.. _topics:workflows:graphs:

Graphs
======

.. versionadded:: 3.0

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

Select a named output with ``pair.sum`` or ``pair['sum']``, or unpack all outputs in declaration order with ``a, b = task(...)`` outside branches.
To pass the fields of a namespace as separate arguments, see :ref:`topics:workflows:graphs:spreading`.
Bind each name once outside :ref:`branches and loops <topics:workflows:graphs:control_flow>`, and assign even a call without a result to a name.
Finish with one ``return``; use a dictionary with literal string keys to name multiple outputs.

For simple transformations, you can use an inline expression instead of writing another task.
For example, ``return add(x=1 + add(x=x, y=2) * 3, y=0)`` uses the inner task's result in the outer task's argument.
An inline expression can supply a task input, but a graph can only return existing nodes.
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

* **Function**, ``@task``: runs its Python body and records a ``TaskNode``.
* **CalcJob**, ``add_calc = task(MyCalcJob)``: places a ``CalcJob`` subclass in the graph.
* **WorkChain**, ``add_chain = task(MyWorkChain)``: places a ``WorkChain`` subclass in the graph.

Each call site places a task step in the graph with its own input bindings and a fixed set of outputs.
When the call site executes, it runs the task as a child process of the graph.
A work chain keeps its own outline and child processes, so it appears in the provenance as a workflow nested under the graph.
Task and graph names become link labels in the provenance graph, so they must consist of alphanumerics and underscores and must not start or end with an underscore.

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
* ``-> ExitCode`` declares named outputs ``status``, ``message``, and ``invalidates_cache``.
  The task also records the code as its own exit status.
  A nonzero code marks the task as failed, but the graph continues and can read ``code.status`` after ``code = report_code(...)``.
  To signal a failure that the graph must propagate or explicitly catch, return ``Err`` from a task annotated with ``Result``.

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

To let a graph handle specific task failures, annotate the task with ``Result[Success, Errors]``.
``Errors`` is a ``Failure`` subclass or a union of subclasses.
Use ``task_handle.spec().errors`` to inspect the declared classes, and ``graph_handle.spec().errors`` to inspect the classes that can propagate out of a particular graph.
These types are separate from the numeric entries in ``spec().exit_codes``.
The body returns ``Ok`` with the outputs or ``Err`` with a failure instance:

.. code:: python

    from aiida.engine import Err, Failure, Ok, PortModel, Result, graph, task

    class ZeroDenominator(Failure): ...

    @task
    def divide(numerator: float, denominator: float) -> Result[float, ZeroDenominator]:
        if denominator == 0:
            return Err(ZeroDenominator('The denominator is zero.'))
        return Ok(numerator / denominator)

    @task
    def recover_zero() -> float:
        return 0.0

    @graph
    def ratio(numerator: float, denominator: float) -> float:
        value, failure = divide.bind(catch=True)(numerator=numerator, denominator=denominator)
        if isinstance(failure, ZeroDenominator):
            selected = recover_zero()
        else:
            selected = value
        return selected

Use ``target.bind(catch=True)(...)`` to catch a task's declared failures or typed failures propagated by a called graph.
The ``catch`` option accepts only the boolean literals ``True`` and ``False``.
Omit it or use ``catch=False`` to get only the success value.
A declared failure then fails the graph.
You can combine catching with a call-site name: ``target.bind(alias='attempt', catch=True)(...)``.

A caught call returns a positional pair, not a record with named fields.
You can unpack it directly with ``value, failure = target.bind(catch=True)(...)`` or bind the pair to a name and unpack it later.
Use ``_`` in either position to discard that element.
On success, ``failure`` is ``None``.
On a declared failure, ``value`` is ``None`` and ``failure`` is an instance of the declared ``Failure`` subclass.
For a task with no success data, use ``Result[None, Errors]`` and return ``Ok(None)``.

The success type may be structured: a ``PortModel``, a pydantic model, or a named tuple declares a ``value`` namespace, stored field by field, and consuming tasks take the model as their input type:

.. code:: python

    class Quotient(PortModel):
        ratio: float

    @task
    def divide_quotient(numerator: float, denominator: float) -> Result[Quotient, ZeroDenominator]:
        if denominator == 0:
            return Err(ZeroDenominator('The denominator is zero.'))
        return Ok(Quotient(ratio=numerator / denominator))

    @task
    def read_quotient(value: Quotient) -> float:
        return value.ratio

Only static namespaces are supported for function tasks.
Use ``isinstance(failure, ZeroDenominator)`` to match a declared failure or ``failure is None`` to check for success.
The failure can be tested in the graph that made the call, but it cannot be passed to another process or returned as graph output.

Python failures do not define numeric statuses.
The engine records a generic nonzero status and the failure type on the child process node.
The message and cache flag are stored there too, just as for numeric exit codes.
Use ``node.failure`` to inspect the typed failure, including on a graph node when an uncaught typed failure propagates to it.
Set ``invalidates_cache=True`` on the failure to prevent reuse of that run from cache.
Uncaught failures, exceptions, and missing required outputs fail the graph.

For a wrapped ``CalcJob`` or ``WorkChain``, ``bind(catch=True)`` uses the exit codes already declared in the process spec.
The process class exposes a generated failure type for each process-specific nonzero exit code under ``ExitCodes``, such as ``MultiplyAddWorkChain.ExitCodes.ERROR_NEGATIVE_NUMBER``.
Use ``spec().exit_codes`` for the numeric codes themselves.
Built-in engine codes are excluded.
The graph matches the child's numeric status to a failure type and exposes an instance with the child's recorded message.
A single success output becomes ``value``, and multiple success outputs keep their names under ``value``:

.. code:: python

    from aiida.calculations.shell import ShellJob
    from aiida.engine import Failure, graph, task
    from aiida.orm import Code, SinglefileData

    fail = task(
        ShellJob,
        inputs={'nodes': {'text': SinglefileData}},
        outputs={'stdout': SinglefileData},
    )

    @task
    def recover_shell() -> str:
        return 'The command failed.'

    @task
    def read_stdout(content: SinglefileData) -> str:
        return content.get_content()

    @graph
    def recover_failing(text: SinglefileData, code: Code, arguments: list[str]) -> str:
        value, failure = fail.bind(catch=True)(code=code, arguments=arguments, nodes={'text': text})
        if isinstance(failure, Failure):
            selected = recover_shell()
        else:
            selected = read_stdout(content=value.stdout)
        return selected

A caught child finishing with a mapped status counts as completed, with its success outputs absent.

.. _topics:workflows:graphs:retries:

Retrying declared failures
^^^^^^^^^^^^^^^^^^^^^^^^^^

A ``while`` loop can retry a fallible task.
Here success always produces a value, so the retry check uses the absence of that value and does not need the failure object.

.. code:: python

    from aiida.engine import Err, Failure, Ok, Result, graph, task
    from aiida.orm import StructureData

    class UnstableStep(Failure): ...

    @task
    def run_step(structure: StructureData, attempt: int) -> Result[float, UnstableStep]:
        if attempt < 2:
            return Err(UnstableStep('Unstable step.'))
        return Ok(1.5)

    @task
    def should_restart(value: float | None, attempt: int, max_attempts: int) -> bool:
        return value is None and attempt < max_attempts

    @graph
    def restartable(structure: StructureData, max_attempts: int) -> float:
        attempt = zero()
        value, _ = run_step.bind(catch=True)(structure=structure, attempt=attempt)
        retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
        while retry:
            attempt = step(attempt=attempt)
            value, _ = run_step.bind(catch=True)(structure=structure, attempt=attempt)
            retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
        return ensure(value=value)

Here ``zero`` seeds the counter, ``step`` increments it, and ``ensure`` returns the value or fails when no attempt succeeded.
``_`` discards the failure element so only the success value is carried into the next iteration.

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
With an ``else``, assign to the same name in both branches:

.. code:: python

    @graph
    def choose(x: int, flag: bool) -> int:
        if flag:
            chosen = add(x=x, y=1)
        else:
            chosen = add(x=x, y=2)
        return chosen

Without an ``else``, the arm rebinds a name bound before the ``if``; when the test fails, the prior value is kept:

.. code:: python

    @graph
    def maybe_bump(x: int, flag: bool) -> int:
        total = add(x=x, y=1)
        if flag:
            total = add(x=total, y=10)
        return total

Each branch contains one statement: an assignment, a ``while`` loop, or another ``if``.
When choosing between two namespaces, use namespaces with the same fields.
Do not use the reserved name ``condition`` inside a branch.

A ``while`` tests a bound name or a task call before every iteration.
The body rebinds names bound before the loop, with task calls, ``if`` branches, or nested ``while`` loops.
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

Provenance
----------

AiiDA records the graph run, the task runs, and their data:

* The graph run is a process node.
* Each task run is a child process node, with a call link named after its call site in the graph.
* Each annotated task input and output is a data node linked to the task node.

AiiDA stores plain Python inputs and outputs as nodes automatically; passing an existing node reuses it.
This conversion uses :ref:`to_aiida_type <topics:data_types:core:conversion>` and covers types with a registered conversion, such as ``int``, ``float``, ``str``, ``bool``, ``list``, and ``dict``.
For other types, annotate the port with a ``Data`` subclass or register a conversion.
For a ``PortModel`` input, each field is converted and stored as its own node.
Literal values in the graph body, such as the ``1`` in ``add(x=x, y=1)``, are stored only when their task runs, so an ``if`` arm that is not taken creates no nodes.

Task functions receive the types their annotations declare: Python values for Python annotations, nodes for ORM annotations.
Values a task computes but does not return leave no trace in the provenance graph.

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

* **Coarse error handling:** an undeclared task failure fails the graph, see `Failures and restarts`_. Declared failures branch and retry in the graph, see :ref:`topics:workflows:graphs:retries`; reusable error handlers and partial reruns are not yet available.
* **Stored provenance only:** graphs and their tasks always store their nodes; unstored runs and unstored intermediate nodes are not supported.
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
