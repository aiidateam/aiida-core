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
* **Inspectable before launch:** the graph structure is a plain object that can be checked, drawn, and processed by tools, see :ref:`topics:workflows:graphs:inspecting`.
* **Early errors:** AiiDA checks the whole graph before any task runs, and each error names its source line. A work chain only fails at runtime, when it reaches the faulty step.
* **Fast iteration:** edit the source and resubmit. Each submission carries its own copy of the graph structure and the task bodies, so the daemon needs no restart.
* **Recorded structure:** the graph structure is stored as an input of the graph process, so the provenance shows what was planned as well as what ran.

Graph language
--------------

AiiDA reads the source of a ``@graph`` function and builds an intermediate representation from it: a JSON-serializable graph of tasks, their typed ports, and the dependencies between them.
The engine executes this intermediate representation.

.. important::

   **A graph body is never executed as Python.**
   It uses a very small subset of Python syntax; arbitrary Python code belongs in a ``@task``.

The graph body supports:

* ``name = task(...)`` assignments, with keyword or positional arguments; positional arguments follow the declared input order. Calling another graph works the same way.
* Graph inputs and names bound on an earlier line, such as ``product`` in ``add(x=product, y=z)``, as arguments.
* Finite scalar literals and ``None`` as arguments, such as ``y=1``, or bound to a name, such as ``step = 1``; numbers must be finite.
* Inline arithmetic (``+``, ``-``, ``*``, ``//``, ``%``, ``/``, unary ``+``/``-``) over numbers, numeric ordering (``<``, ``<=``, ``>``, ``>=``) and equality (``==``, ``!=``) producing booleans, and ``[element for item in values]`` maps over lists, as arguments or assigned names.
* ``if``, with or without ``elif`` and ``else``, ``while``, and ``for ... in ...`` over a ``list`` wire or ``range(...)``, with ``break`` and ``continue`` targeting the nearest enclosing loop, see :ref:`topics:workflows:graphs:control_flow`.
* One final ``return`` of a name, a field, or a call, or of a ``dict`` of those, possibly nested, with literal string keys.
* ``.key`` or ``['key']`` to select an output of a multi-output call or a field of a namespace input; ``.result`` on a single-output call is optional.
* ``a, b = task(...)`` to bind every output of a multi-output call, in declaration order, outside branches; ``while`` and ``for`` bodies rebind unpacked names the same way.
* ``x += 1`` (and ``-=``, ``*=``, ``//=``, ``%=``, ``/=``) to rebind a name bound before an ``if`` arm or ``while`` body through the supported inline arithmetic; straight-line names still bind once, and collection members never mutate in place.
* ``(seen := task(...))`` to bind a wire with an assignment expression wherever the value runs unconditionally: on its own line, in a call argument, or in an ``if`` or ``while`` test; the name reads like any other wire afterwards, and a ``while`` test rebinds it every pass. Bindings on paths that may not run (skipped ``and``/``or`` sides, conditional arms, per-item comprehension code, branch arms) stay local to that path, so later lines cannot read a possibly unbound wire; ``:=`` always introduces a fresh name and never rebinds.
* Calls through an imported module, such as ``my_module.add(...)``.
* ``dict`` literals with string keys as arguments: for namespace ports, such as ``nodes={'text': text}``, and for ``dict`` ports when every value is a literal.
* ``**bundle`` to spread a namespace-typed name across the ports of a call, see :ref:`topics:workflows:graphs:spreading`.
* ``after=first`` or ``after=(first, second)`` to wait for earlier calls without passing their values.
* explicitly aliased placements (``add(...).alias('scf')``) to name a placement instead of numbering it, see :ref:`topics:workflows:graphs:placements`.
* ``value, error = step(...).catch()`` to capture both arms of a declared failure explicitly, see :ref:`topics:workflows:graphs:declared_failures`.
* ``with dataflow():`` to mark an explicit parallel region, see :ref:`topics:workflows:graphs:dataflow`.
* ``partial`` bindings to fix some inputs of a task or graph once and reuse them for ordinary calls, see :ref:`topics:workflows:graphs:partial`; ``partial`` needs no import and cannot name an input, wire, or binding.
* A docstring as the first statement.

Every call is assigned to a name, including calls to tasks without outputs; ``return`` and the tests of ``if`` and ``while`` also take inline arithmetic, ordering comparisons, and calls directly.
Each name is bound once; only ``if`` arms and ``while``/``for`` bodies rebind names bound before them, with plain or augmented (``+=`` and friends) assignment. An assignment expression (``:=``) instead always binds a fresh name where it runs: it places like an assignment on its own line just before the enclosing statement, so the rest of that scope reads it as a wire.
Any other construct raises a ``GraphLanguageError`` naming its source line when the intermediate representation is built.
For example, an inline ordering comparison in an ``if`` condition just runs:

.. code:: python

    @graph
    def choose_by_sign(x: int) -> int:
        if x > 0:
            chosen = add(x=x, y=1)
        else:
            chosen = add(x=x, y=2)
        return chosen

Small numeric calculations, ordering comparisons, and list maps run inline, without a separately recorded compute step: they evaluate to plain serialized values wired into an explicit task argument or branch test.
They cover:

* **Literals:** a bound name holding one finite scalar (``int``, ``float``, ``str``, ``bool``, signed numbers included) or ``None``, such as ``step = 1``; non-finite numbers fail when the graph is built.
* **Arithmetic:** unary ``+``/``-`` and binary ``+``, ``-``, ``*``, ``//``, ``%``, ``/`` over known ``int``/``float`` (or ``Int``/``Float``) operands with finite results. ``/`` always promotes to ``float``; division by zero and non-finite results fail at runtime. ``+`` alone also mixes ``bool`` with ``int`` in either order, counting ``True`` as ``1``, or concatenates ``str`` (or ``Str``) with ``str``.
* **Text:** ``str.lower()`` with no arguments over known ``str`` wires and literals; ``str.startswith(prefix)`` over known ``str`` operands producing a ``bool``; scalar f-strings over ``int``/``float``/``str``/``bool`` wires, literals, and ``lower()`` calls with an explicit spec allowlist (``int``: ````/``d``/width like ``04d``; ``float``: ````/``f``/``.2f``; ``str``/``bool``: ````/``s``; no conversions or nested specs).
* **Sizes and totals:** ``len()`` over known ``str``, ``list[T]``/``DataList[T]``, or ``dict[str, T]``/``DataDict[T]`` wires and ``str`` literals producing an ``int``; ``abs()`` over known ``int`` wires, literals, and nested ``int`` expressions producing an ``int``; ``sum()`` over a ``list[int]``/``list[float]``/``DataList`` graph input or an earlier map (unwrapping owned ``Int`` members) with an optional ``int``/``float`` start (empty ``float`` sums default to ``0.0``; non-finite intermediates fail) producing the element kind. ``len()`` and ``sum()`` read owned ``DataList``/``DataDict`` members through the same contracts.
* **Comparisons and logic:** ``<``, ``<=``, ``>``, ``>=`` over known numbers (excluding ``bool``); equality ``==``, ``!=`` over numbers with numbers or ``bool`` with ``bool``; unary ``not`` over ``bool``; presence ``is None``/``is not None`` over nullable wires; declared error-member ``is``/``is not`` tests; short-circuit ``and``/``or`` over booleans; and conditional ``x if condition else y`` selections. All produce a ``bool``, except arithmetic (numbers, with ``/`` always ``float``) and selections (the joined arm type). Each ``and``/``or`` pair selects one side at runtime with short-circuit semantics: the right side runs only when the left side selects it, so a task call or a guarded operation there never runs when skipped. Each conditional lowers to a branch holding both arms, so only the taken arm ever runs.
* **Positions, keys, and slices:** integer positions into ``list[T]`` wires and literals (including negatives and ``int`` wires) run inline with bounds checked at runtime; string keys into ``dict[str, T]`` wires and literals run inline with missing keys failing at runtime; ``lower:upper:step`` slices over ``list[T]`` (keeping ``T``) and ``str`` run inline with optional ``int`` bounds and step. ``.value`` unwraps scalar nodes in collections, indices, and wires.
* **Maps over typed collections:** ``[element for item in values]`` over a ``list[int]``/``list[float]`` graph input or an earlier map, and ``{key: value * factor for key, value in mapping.items()}`` rebuilding ``dict[str, T]`` mappings inline (``list[T]`` and ``dict[str, T]`` annotations carry their member contract for these checks). The loop variable may shadow an outer name, the input may be empty, and the element may read captured outer wires. Comprehension ``if`` guards compare the bound element inline for both list and dict maps, and the element uses the same literal, reference, and arithmetic syntax. Nonempty homogeneous scalar list/dict literals (one of ``int``, ``float``, ``str``, ``bool``; ``str`` keys for mappings) run as the collection operand inside these same expressions, so ``[3, 4, 5][1]``, ``{'a': 1}['a']``, ``len([1, 2])``, ``sum([1, 2])``, and ``[x * 2 for x in [1, 2]]`` lower into the consuming expression step; bare collections still enter as declared inputs.
* **Bytes:** ``bytes(text, encoding)`` over a known ``str`` with a literal allowlisted encoding (``utf-8``, ``utf8``, ``ascii``) producing checkpoint-only ``bytes`` for a ``bytes`` task input.

Inline values have a fixed scope:

* A graph cannot return a computed value directly or pass it as input to a subgraph, branch, or loop. Put the calculation in a task if provenance needs to record which inputs produced the value.
* Comprehensions are defined in straight-line code, not inside ``if``, ``while``, or ``for`` bodies. A fresh name bound to an inline value inside a ``while`` or ``for`` body evaluates inside that pass and checkpoints with the iteration state.
* ``bytes`` travels checkpointed between tasks only: wire it to a ``bytes`` task input, which keeps no provenance link, and never as a graph output or into a subgraph, branch, or loop. Durable binary data needs a node such as ``SinglefileData`` returned from a task instead.

Other checks still belong in tasks: only the supported literals, arithmetic, comparisons, booleans, predicates, selections, and maps run inline.

For the comparison above, a task returning the check creates the node, and the ``if`` branches on it:

.. code:: python

    @task
    def is_positive(x: int) -> bool:
        return x > 0

    @graph
    def choose_by_sign(x: int) -> int:
        positive = is_positive(x=x)
        if positive:
            chosen = add(x=x, y=1)
        else:
            chosen = add(x=x, y=2)
        return chosen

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

Tasks can be run independently: ``run_get_node(add, x=1, y=2)`` launches a single task.
Calling ``add(x=1, y=2)`` directly raises a :py:class:`~aiida.common.exceptions.GraphError`, as for graphs.

.. _topics:workflows:graphs:where_to_define:

Where to define graphs
^^^^^^^^^^^^^^^^^^^^^^

Graphs and tasks can be defined in a module, a script, or a notebook.
Each submission carries the graph structure and a pickled copy of every task, so the daemon needs no access to the files that define them.
These copies include helpers defined in the same file as the task.
Helpers imported from other files are referenced by name, so the daemon imports them; those files must be installed or on the daemon's ``PYTHONPATH``.

Task kinds
----------

The ``task`` decorator accepts three kinds of objects:

* **Function**, ``@task``: runs its Python body and records a ``TaskNode``.
* **CalcJob**, ``add_calc = task(MyCalcJob)``: places a ``CalcJob`` subclass in the graph.
* **WorkChain**, ``add_chain = task(MyWorkChain)``: places a ``WorkChain`` subclass in the graph.

Each call site uses a task in the graph, with its own input wiring and a fixed set of outputs.
When the call site executes, it runs the task as a child process of the graph.
A work chain keeps its own outline and child processes, so it appears in the provenance as a workflow nested under the graph.
Task and graph names become link labels in the provenance graph, so they must consist of alphanumerics and underscores and must not start or end with an underscore.

.. _topics:workflows:graphs:placements:

Explicit placement names
^^^^^^^^^^^^^^^^^^^^^^^

Calling one task twice numbers the placements (``add``, ``add_2``), each with its own input wiring.
``.alias('name')`` on the call names a placement explicitly instead, for tasks, ``CalcJob`` and ``WorkChain`` tasks, nested graphs, unpacked multi-output calls, and binding uses alike:

.. code:: python

    @graph
    def two_steps(x: int, y: int) -> int:
        first = add(x=x, y=y).alias('scf')
        return add(x=first, y=y).alias('nscf')

The alias names the compiled placement, the provenance call label, and the ``task_metadata`` entry, without changing the task itself.
It takes a non-empty string following the link-label contract, and each placement in one graph body needs its own name: repeating an alias, or mixing a bare call with an alias on the same name, fails when the graph is built.
Branch arms, loop bodies, and nested graphs scope names independently.
``.catch()`` also modifies the call (see :ref:`topics:workflows:graphs:declared_failures`); to name and capture the same placement, write ``value, error = step(...).alias('name').catch()``.

Calculation job options
^^^^^^^^^^^^^^^^^^^^^^^

Calls to a ``CalcJob`` task inside a graph pass all inputs except ``metadata``:

.. code:: python

    from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
    from aiida.orm import Code

    add_calc = task(ArithmeticAddCalculation)

    @graph
    def multiply_add_calc(x: int, y: int, z: int, code: Code) -> int | float:
        product = multiply(x=x, y=y)
        total = add_calc(x=product, y=z, code=code)
        return total.sum

Scheduler options are given at launch under ``task_metadata``, keyed by call site name:

.. code:: python

    run_get_node(multiply_add_calc, x=2, y=3, z=4, code=code, task_metadata={'add_calc': {'options': {...}}})

Every ``CalcJob`` call site needs an entry. A missing entry fails the launch with a ``GraphValidationError`` naming the call site.
Nested graphs receive the same ``task_metadata``, keyed by their inner call site names, so give call sites with different options distinct names.
Standard ``metadata`` such as ``label`` applies to the graph process itself.

Static optional inputs, such as a restart folder, need no declaration: wire `None`
and the input stays out of the launch; wire a node and it arrives. Unwired
optional inputs were already left out; `None` now means the same.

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
Default factories run once, when the intermediate representation is built, and must return JSON values; each launch receives its own copy.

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

To pass a subset of fields or replace one, wire the ports one by one, such as ``add(x=1, y=bundle.y)``.

``Forward`` declares a namespace input with the same inputs as a task or graph, so a graph passes a whole input contract on without restating its ports.
It is ``Annotated`` metadata, like ``PortField``; the marker declares the namespace, so the base type is ``Any``:

.. code:: python

    from typing import Annotated, Any

    from aiida.engine import Forward

    @graph
    def forwarded(bundle: Annotated[Any, Forward(multiply_add)]) -> int:
        result = multiply_add(**bundle)
        return add(x=result, y=1)

``exclude`` leaves out ports that the graph wires itself; it takes one port name or a tuple of them, with dots for nested ports, such as ``exclude=('structure', 'pw.parameters')``.
An alias reuses one declaration across graphs:

.. code:: python

    MultiplyAddInputs = Annotated[Any, Forward(multiply_add, exclude=('z',))]

    @graph
    def forwarded_z(bundle: MultiplyAddInputs) -> int:
        return multiply_add(**bundle, z=1)

.. _topics:workflows:graphs:partial:

Partial input bindings
^^^^^^^^^^^^^^^^^^^^^^

``partial`` binds some inputs of a task or graph without running anything, so one binding serves every use that shares those inputs.
It needs no import: the bare ``partial`` name is reserved in graph bodies and always binds.
Each use merges the fixed values with its own arguments into one ordinary placement:

.. code:: python

    @graph
    def calibrated(x: int, y: int, z: int) -> int:
        configured = partial(add, y=y)
        first = configured(x=x)
        second = configured(x=z)
        return add(x=first, y=second)

A use takes the remaining inputs by keyword or, positionally, in the declared order of the inputs the binding leaves open: ``configured(item)`` and ``configured(x=item)`` both wire ``x``.
Bindings compose (``partial(configured, more=wire)``), nest inline (``partial(add, y=y)(x=x)``), and work in branch arms and loop bodies.
Fixed values capture the declaration-time references, so a later rebinding of the same name cannot change them.
Fixed inputs bind by keyword only; a positional fixed input, a duplicate or unknown fixed input, a missing required input at the call, or an illegal target (anything that is not a task or graph) fails when the graph is built.
A namespaced input merges field by field: fixing ``config={'settings': a}`` and calling with ``config={'label': b}`` combines the disjoint leaves, while repeating a leaf still fails.
A ``partial`` over a nested graph inlines exactly like a direct call of that graph.

Writable task inputs
--------------------

Function tasks receive stored ORM inputs by default, so editing scientific data in place raises an error.
Use ``Annotated[NodeType, PortField(mutable=True)]`` on an input leaf to give a task an unstored copy while recording the original as its input.
Import ``PortField`` from ``aiida.engine`` and ``Annotated`` from ``typing``.
Each writable port receives its own copy, even if two ports share the same original.
A task can return the edited copy as a new output; otherwise the engine does not store it.
The annotation does not change how Python scalar arguments are passed.

Every declared graph input on the way to a writable task input must also opt in.
A graph does not copy data on entry, and forwarding a read-only binding through a graph or control-flow block does not make it writable.
A fresh calculation output can feed a writable input directly.

Outputs
-------

Task outputs are fixed by the return annotation:

* A single-value annotation, such as ``-> int`` or ``-> list[int]``, declares one output named ``result``.
* A ``TypedDict`` annotation with all keys required declares one output per key.
* A ``PortModel`` annotation declares a nested output namespace, stored field by field.
* ``-> None`` declares no outputs, for tasks run for their side effects.

.. code:: python

    from typing import TypedDict

    class Pair(TypedDict):
        sum: int
        product: int

    @task
    def arithmetic(x: int, y: int) -> Pair:
        return {'sum': x + y, 'product': x * y}

    @graph
    def statistics(x: int, y: int):
        pair = arithmetic(x=x, y=y)
        return {'total': pair.sum, 'product': pair.product}

A graph returning one value declares one output named ``result``, and a graph returning a ``dict`` declares one output per key.
A nested ``dict`` declares nested outputs, and returning a whole namespace regroups its existing leaves under one output without creating data.
A leaf without a node, such as a ``None`` value for a nullable field, stays out of the emitted outputs.

A ``TypeVar`` annotation, such as ``def scale(value: T, factor: T) -> T`` with ``T = TypeVar('T', int, float)``, accepts any of its constraints.
When all values wired to ``T`` share one type, the output takes that type at this call.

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
        value, error = divide_signed(numerator=numerator, denominator=denominator)
        if error is None:
            selected = value
        elif error is DivisionErrors.ZERO_DENOMINATOR:
            selected = recover_zero(error=error)
        else:
            selected = recover_negative(numerator=numerator, error=error)
        return selected

The call unpacks into ``(value, error)``; exactly one arm is present.
Appending ``.catch()`` to the call states this explicitly: ``value, error = divide_signed(...).catch()`` wires the same arms, but fails when the graph is built unless the target declares failures and the unpack names exactly two arms.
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

A declared failure sets the child's exit status but counts as completed, so dependents still run; its absent success arms read as ``None`` downstream.
Undeclared failures, exceptions, and outputs missing from a completed task keep the previous behavior: dependents never start and the graph exits with ``ERROR_TASK_FAILED``.
A task without ``Result`` keeps its behavior too: returning an ``ExitCode`` exits the child with that status.
``Err`` accepts a member or its ``ExitCode`` value, formatted to fill a message template; anything else fails the task itself, as do bare returns from a ``Result`` task.

A graph may declare failures the same way, with a ``Result`` return annotation.
The final ``return`` wraps the outputs in ``Ok``, and an early ``return Err(Member)`` guards the body:

.. code:: python

    @graph
    def guarded_divide(numerator: float, denominator: float) -> Result[float, DivisionErrors]:
        if denominator == 0:
            return Err(DivisionErrors.ZERO_DENOMINATOR)
        outcome = divide(numerator=numerator, denominator=denominator)
        return Ok(outcome.value)

A guard takes no ``else``: the taken guard fails the graph with the declared status before dispatching later placements, while a passed guard completes empty so ordered placements still run.
Guard failures checkpoint with the run state and validate against the graph error enums, and the final ``return`` must wrap its outputs in ``Ok``.
A calling graph captures the failure with ``.catch()``: ``value, error = guarded_divide(numerator=numerator, denominator=denominator).catch()`` replays the child outputs as the value and synthesizes the declared member as the error, so a failed child no longer fails the parent.
``.catch()`` on a graph without declared failures stays rejected.

Error enums need unique positive statuses with string messages; statuses must not clash with the engine exit codes.

Process classes cannot annotate their returns, so a ``CalcJob`` or ``WorkChain`` task declares its failures with ``errors``.
The enum maps the exit statuses the process may finish with onto declared members, and the call gains an ``error`` arm:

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
        ran = fail(code=code, arguments=arguments, nodes={'text': text})
        if ran.error is not None:
            selected = recover_shell(error=ran.error)
        else:
            selected = read_stdout(content=ran.stdout)
        return selected

A child finishing with a mapped status counts as completed, with its success outputs absent; other statuses fail the task as before.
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
        value, error = run_step(structure=structure, attempt=attempt)
        retry = should_restart(error=error, attempt=attempt, max_attempts=max_attempts)
        while retry:
            attempt = step(attempt=attempt)
            value, error = run_step(structure=structure, attempt=attempt)
            retry = should_restart(error=error, attempt=attempt, max_attempts=max_attempts)
        return ensure(value=value, error=error)

Here ``zero`` seeds the counter, ``step`` increments it, and ``ensure`` returns the value or fails when no attempt succeeded.
Each iteration rebinds every unpacked name, so an arm the latest attempt left absent reads as ``None``.
``_`` discards an arm without carrying it into the next iteration.
``RestartErrors`` names the failures of the restart machinery itself, with the statuses ``BaseRestartWorkChain`` uses (301, 302, 401, 402), so a task that gives up after the last attempt can return ``Err(RestartErrors.UNHANDLED_FAILURE)``.

.. _topics:workflows:graphs:control_flow:

Subgraphs, branches, and loops
------------------------------

Calling a graph inside another graph places it as a subgraph, which runs as a child graph process:

.. code:: python

    @graph
    def outer(x: int, y: int, z: int) -> int:
        inner = multiply_add(x=x, y=y, z=z)
        return add(x=inner, y=x)

An ``if`` tests a bound name, a field, or a task call.
The intermediate representation holds both arms; at runtime, only the selected arm runs, as a child graph process.
With an ``else``, both arms bind the same name to values of the same type:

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

Each arm holds one statement: an assignment of a call, an assignment of a name bound earlier, such as ``chosen = first``, which runs no task, an assignment of one field of those, such as ``chosen = pair.sum``, an assignment of a whole namespace, such as ``chosen = pair``, an assignment of a scalar literal (``int``, ``float``, ``str``, ``bool``, ``None``), such as ``chosen = 0``, which runs one inline literal step on the taken side, a ``while`` loop that rebinds one name bound before the ``if``, or another ``if``, such as an ``elif``, whose arms follow the same rules.
Whole-namespace arms on both sides must share the same fields.
The branch reserves the name ``condition`` for its test, so the arms cannot read a value of that name.

A ``while`` tests a bound name or a task call before every iteration.
The body rebinds names bound before the loop, with task calls, ``if`` branches, or nested ``while`` loops.
A body may also bind a fresh name to a value computed inline (arithmetic, comparisons, and the other inline forms above): the temporary evaluates inside the iteration's child process and checkpoints as a stored node on its nested outputs, so it never dangles as an orphan scalar. Fresh task calls and fresh aliases still need a binding before the loop.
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
Each iteration runs as a numbered child graph process.
A loop that never runs leaves its names at their values from before the loop, as in Python.
A name first bound inside the loop has no such value, so later code must not read it after a loop that may never run.
A loop still running after 1000 iterations fails the graph process.

A ``for`` iterates a ``list`` graph input or an earlier comprehension, one item per pass, with the same static-state rules as ``while``:

.. code:: python

    @graph
    def total(values: list[int]) -> int:
        total = add(x=0, y=0)
        for item in values:
            total = add(x=total, y=item)
        return total

The loop carries an integer position and re-tests it against the length every pass, so an empty collection simply never enters the body, and each pass still runs as a numbered child graph process that checkpoints the position with the carried state.
The item needs its own name, the iterated collection stays fixed while the loop runs, and a ``for`` takes no ``else``, like ``while``.

A ``for`` over ``range(...)`` counts integer positions with one to three bounds, like ``range(stop)``, ``range(start, stop)``, or ``range(start, stop, step)``:

.. code:: python

    @graph
    def total(n: int) -> int:
        total = add(x=0, y=0)
        for i in range(n):
            total = add(x=total, y=1)
        return total

Bounds are integer literals, ``int`` wires, or inline integer expressions evaluated once before the loop; a ``range`` object never becomes a graph port, and no eager list of positions ever materializes.
Negative bounds and steps follow Python semantics, an empty range never enters the body, and a zero step fails the graph like ``range()`` raising ``ValueError``.
The range position takes a fresh name in each loop and the body must not rebind it, and the bounds stay fixed while the loop runs.

A ``break`` exits the nearest enclosing ``while`` or ``for`` with the state bound so far, and a ``continue`` skips to the next pass; both checkpoint as ordinary boolean loop state, so a restart resumes behind them:

.. code:: python

    @graph
    def countdown(value: int, stop: bool) -> int:
        total = add(x=value, y=1)
        while is_positive(value=total):
            if stop:
                break
            total = decrement(value=total)
        return total

Code after a jump in the same block runs only when the jump was not taken, so fresh temporaries must be bound before the jump, and unpacked outputs must be bound before it too.
A lone ``break`` or ``continue`` in the taken arm may guard the work that follows it, but a lone jump in the ``else`` arm asks the author to test the exit first instead.
A jump with no enclosing ``while`` or ``for`` is a Python syntax error, and loops take no ``else``.

A branch arm may end with ``return`` to exit the graph early, instead of binding a name for a final ``return``:

.. code:: python

    @graph
    def choose(x: int, flag: bool) -> int:
        if flag:
            return add(x=x, y=1)
        return add(x=x, y=2)

.. code:: python

    @graph
    def find_positive(value: int, stop: bool) -> int:
        total = add(x=value, y=1)
        while is_positive(value=total):
            if stop:
                return total
            total = decrement(value=total)
        return total

The exiting ``return`` may sit directly in the loop body or in the taken arm of one body-level ``if`` (on both sides, or with ``else`` work kept on the non-return path); it binds the return wire, sets a flag, and breaks, and a branch after the loop selects the early value or the fallback. The fallback ``return`` must be a plain name, and nothing may sit between the loop and the final ``return``. The flag checkpoints as ordinary loop state, so a restart resumes behind the exit like behind a ``break``. Returns nested any deeper, in an ``else`` arm alone, or in a loop that is not top level keep their rejection.

The taken arm (or every arm, down an ``elif`` chain) binds one shared return wire behind the scenes, so the other side still returns once: test the exit in the taken arm, with a single ``return`` after the ``if`` for the other side, or return from every arm.
Anything else around a return — code after it, longer trails, mappings, or returns nested any deeper — keeps its rejection.

A loop body may also end in ``return`` when the loop leads directly to one final ``return`` of a name, exiting the whole graph early:

Explicit ordering
-----------------

The reserved ``after`` argument makes a task wait for another task without using its output:

.. code:: python

    @task
    def prepare(x: int) -> None:
        ...

    @graph
    def ordered(x: int) -> int:
        prepared = prepare(x=x)
        return add(x=x, y=1, after=prepared)

``after=(first, second)`` waits for both.
Task functions cannot have a parameter named ``after``.

.. _topics:workflows:graphs:dataflow:

Explicit parallel regions
^^^^^^^^^^^^^^^^^^^^^^^^^

A step runs as soon as the values it waits for are ready; independent steps never wait for each other.
``with dataflow():`` marks this out explicitly for one region of the graph body:

.. code:: python

    from aiida.engine import dataflow, graph

    @graph
    def analyze(nscf: int) -> int:
        with dataflow():
            left = add(x=nscf, y=1)
            right = add(x=nscf, y=2)
            total = add(x=left, y=right)
        return total

Here ``left`` and ``right`` may run together, and ``total`` waits for both because it wires their outputs, not because of its position.
The block changes nothing outside the region: it lowers its placements into the surrounding template in source order, so names bound before stay visible after, and steps outside still wait for the values they wire.
Regions nest, and loop bodies may open one per pass; branch arms may not, since an arm holds one statement.
A region declares steps, not results, so ``return`` stays outside it, and only the exact ``with dataflow():`` form lowers: no ``as`` target, no arguments, and no other context manager.
``dataflow`` is imported from ``aiida.engine`` and reserved like ``partial``: it cannot name a wire, input, or binding.

Parallel maps over containers
-----------------------------

``par_map`` dispatches a unary task or graph for every element of an ``orm.DataList`` or every value of an ``orm.DataDict``.
All items are dispatched before waiting for their results.
The result has the same container kind, preserving list order or dictionary keys and insertion order.

.. code:: python

    from aiida import orm
    from aiida.engine import graph, par_map, run, task

    @task
    def increment(value: int) -> int:
        return value + 1

    @graph
    def increment_all(values: orm.DataList) -> orm.DataList:
        mapped = par_map(increment, values)
        return mapped

    result = run(increment_all, values=orm.DataList([orm.Int(1), orm.Int(2)]))
    assert [item.value for item in result['result']] == [2, 3]

The mapped callable can also be a multi-step graph:

.. code:: python

    @graph
    def increment_twice(value: int) -> int:
        first = increment(value=value)
        return increment(value=first)

    @graph
    def apply_graph(values: orm.DataList) -> orm.DataList:
        return par_map(increment_twice, values)

Each list element then runs its own child graph, including all of that graph's tasks.

The callable must declare exactly one input and one leaf output.
The collection must be a wire annotated as ``DataList`` or ``DataDict``; plain Python lists and dictionaries are not owned containers.
A task can produce the collection before it is mapped, and downstream tasks can consume the mapped result.
Element types are checked when each child receives its input.
Mapped ``CalcJob`` tasks and per-item metadata are not supported yet.

Empty collections produce empty containers without dispatching any item tasks.
A collector calculation creates the result container from the child outputs (cloning stored item outputs so the collector owns the members); the graph only returns it, preserving calculation/workflow provenance rules.
If any item fails or omits its declared output, the graph fails with ``ERROR_TASK_FAILED`` and does not run the collector.
Map progress is checkpointed, so restarting does not resubmit completed items.
Like task calls, ``par_map`` accepts ``after=placement`` for explicit ordering.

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

Inspecting the intermediate representation
------------------------------------------

``multiply_add.build()`` returns the intermediate representation without running any task.
Errors in the graph source surface here, before launch.

``to_dict()`` returns it as a JSON-serializable ``dict``, and ``GraphIR.from_dict`` reads it back.
The ``payload`` of each task holds its pickled copy, see :ref:`topics:workflows:graphs:where_to_define`.

.. dropdown:: JSON for ``multiply_add``, abridged

    .. code:: json

        {
          "identifier": "my_module:multiply_add",
          "tasks": [
            {
              "name": "multiply",
              "kind": "process",
              "spec": {"identifier": "multiply", "executor": {"module": "my_module", "name": "multiply", "payload": "..."}}
            },
            {
              "name": "add",
              "kind": "process",
              "spec": {"identifier": "add", "executor": {"module": "my_module", "name": "add", "payload": "..."}}
            }
          ],
          "dependencies": [{"source": "multiply", "target": "add", "source_port": "result", "target_port": "x"}],
          "inputs": {"x": [["multiply", "x"]], "y": [["multiply", "y"]], "z": [["add", "y"]]},
          "outputs": {"result": {"task": "add", "port": "result"}}
        }

:py:func:`~aiida.engine.processes.graphs.viz.to_mermaid` returns Mermaid flowchart source, which any Mermaid renderer draws, such as `mermaid.live <https://mermaid.live>`_.

.. dropdown:: Mermaid source for ``multiply_add``

    .. code:: text

        flowchart TD
            in__x{{x}}
            in__x -->|x| multiply
            in__y{{y}}
            in__y -->|y| multiply
            in__z{{z}}
            in__z -->|y| add
            multiply["multiply"]
            add["add"]
            multiply -->|result -> x| add
            out__result[/result/]
            add -->|result| out__result

Failures and restarts
---------------------

Tasks that depend on a failed task never start; independent tasks still run, and the graph then exits with ``ERROR_TASK_FAILED``.
A declared ``Result`` failure is not a failure in this sense: the child exits with the declared status, the graph branches on it, and the graph itself can exit cleanly; see :ref:`topics:workflows:graphs:declared_failures`.
The graph checkpoint records dispatched and finished tasks and loop iterations, so a restarted graph does not run finished work again.
Caching applies to tasks as to any other process.

Known limitations
-----------------

Under development
^^^^^^^^^^^^^^^^^

These are gaps in the current implementation, expected to be closed with further development:

* **Coarse error handling:** an undeclared task failure fails the graph, see `Failures and restarts`_. Declared failures branch and retry in the graph, see :ref:`topics:workflows:graphs:retries`; reusable error handlers and partial reruns are not yet available.
* **Stored provenance only:** graphs and their tasks always store their nodes; unstored runs and unstored intermediate nodes are not supported.
* **No dry runs:** graph metadata rejects ``dry_run``.
* **No monitors yet:** ``CalcJob`` monitor mappings cannot be wired yet, since dictionary syntax only fills fixed namespaces.
* **Local function tasks:** a function task runs in the interpreter that runs the graph, on a daemon worker when submitted. Running it on a remote computer is not yet supported.
* **Serial loops:** a ``while`` runs one iteration at a time. Use ``par_map`` to run independent items of an owned container in parallel.
* **No per-iteration outputs:** a graph output holds one node, so a loop cannot return one result per iteration, such as the trajectory of each relaxation step. A task can copy the values into one list node, without links to the original nodes. Container data types, in development, will hold the original nodes in one output.
* **No value validators:** port types are checked, and ``PortModel`` fields reject pydantic validators; check values inside a task.
* **Source-only authoring:** graphs are written as Python source. A graphical editor is planned.

Design constraints
^^^^^^^^^^^^^^^^^^

These follow from how graphs work and are expected to stay:

* **Static ports:** every task and graph input and output is declared statically; a dynamic namespace is usable only after a task declares its contents, see :ref:`topics:workflows:graphs:dynamic_namespaces`. This static shape is what allows AiiDA to check the whole graph before launch.
* **Whole-port type variables:** ports hold node types, and a ``List`` or ``Dict`` node records no element types. A ``TypeVar`` therefore annotates a whole port, such as ``a: T``; one inside another annotation, such as ``list[T]``, is rejected.
* **Untyped adapted spreads:** a pydantic model or named tuple input is converted to a ``PortModel`` at declaration, but type checkers read the original class, so mypy reports ``Argument after ** must be a mapping`` for ``**bundle``. The graph runs regardless; declare a ``PortModel`` for a type-checked spread.
