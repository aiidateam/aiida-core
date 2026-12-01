.. _reference:graph_python:

Python support in graph bodies
==============================

An AiiDA ``@graph`` body uses Python syntax to declare a workflow, but AiiDA compiles the body to a graph rather than running it as Python.
This reference describes that body only: module-level code and ``@task`` bodies still run as ordinary Python.
You can import tasks and subgraphs at module scope, but there is no import statement or general Python builtin namespace inside a graph body.
.. note::

   This design reference describes an experimental graph-authoring prototype, not the features shipped in this version of AiiDA.
   The prototype includes inline arithmetic, collection expressions, and other extensions not available on ``main``.
   For the current implementation, see :ref:`topics:workflows:graphs`.

This page distinguishes what the prototype supports from what could be added while keeping statically checkable ports and placements, restartable execution, and explicit provenance boundaries.

Types supported in the prototype
--------------------------------

The table lists the types usable in inline operations or on ports.
A port's **declared type** describes what can travel along a wire; it does not make every Python operation on that type available inline.
An inline operation may compute a plain Python value even when its static contract uses an AiiDA node type.
For example, a comparison has a ``Bool`` result contract but computes a Python ``bool``.

.. list-table:: Value and port types
   :header-rows: 1
   :widths: 36 64

   * - Type or annotation
     - Use in a graph
   * - ``int`` / ``orm.Int``, ``float`` / ``orm.Float``
     - Numeric scalar ports and inline operands; inline floating-point literals, operands, and results must be finite.
   * - ``bool`` / ``orm.Bool``
     - Scalar ports and boolean control values; not a general substitute for an integer.
   * - ``str`` / ``orm.Str``
     - Scalar ports and string keys; a string literal can be bound, but string operators and methods are not available inline.
   * - ``None`` and ``T | None``
     - ``None`` is a literal and can be tested explicitly; use a nullable contract when a value can be absent, and ``-> None`` for a graph with no outputs.
   * - ``T | U``
     - Alternative leaf types; the consuming port or operator still has to support the declared alternatives.
   * - ``list[T]``, ``dict[str, T]``
     - Collections with element contracts for inline indexing and comprehensions; ordinary JSON-compatible collections store as ``orm.List`` or ``orm.Dict``.
   * - ``list[orm.Int]``, ``dict[str, orm.Int]`` (or another single ``DataNode`` subtype)
     - Typed collections of node members store as owned ``orm.DataList`` or ``orm.DataDict`` containers.
   * - ``orm.List``, ``orm.Dict``, ``orm.DataList``, ``orm.DataDict``
     - Pass a collection node as a whole; for inline element access use a ``list[T]`` or ``dict[str, T]`` annotation to supply the element contract.
   * - Other AiiDA ``DataNode`` subtypes
     - Wire values such as structures, arrays, or files through compatible ports; the node type alone does not make its methods or operators available inline.
   * - Enum types
     - Enum values can be stored as ``EnumData``; declared error members support member tests and typed failure handling.
   * - ``Result[T, Errors]`` (return annotation)
     - Declares the success contract and allowed error members; it is not a value constructed or passed around inline.
   * - ``PortModel``, named tuple classes, supported Pydantic models (signature annotations)
     - Declare a fixed namespace with named, individually typed ports; this is not a dictionary-valued leaf or an inline model constructor.
       Use ``PortModel`` for new declarations; ``TypedDict`` does not declare named outputs.

Signature annotations and body syntax are separate.
Define a ``PortModel`` outside the graph body and use it in the signature; in the body, wire an existing namespace or return a mapping of its fields rather than calling the model constructor.
For a graph declared with ``-> Result[T, Errors]``, ``return Ok(value)`` and ``return Err(Errors.MEMBER)`` are special return forms recognized by the compiler, not general constructor calls.
Likewise, ``.catch()`` on a declared task or subgraph call is graph syntax for wiring its success and error outputs.
Inside a ``@task`` body, model and result constructors are ordinary Python calls.

The node type list is open to plugins, but the inline operator rules below are not inferred from plugin classes.
Constrained or bounded type variables are supported on whole task ports; see :ref:`topics:workflows:graphs` for task and port declarations.

Values confined to the AiiDA process boundary
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

An **inline-only** value cannot be passed to a task or another graph, or returned as a graph output.
The prototype does not define a separate inline-only type.

* ``frozenset[T]`` (candidate, not implemented): the graph could test membership and pass the resulting ``bool`` to a task without passing the set itself.
* Read-only ``memoryview`` over immutable bytes (candidate, not implemented): an inline expression could use the view and return an ordinary value, such as an integer byte.
  The view would have to be consumed within that expression, not kept live across a checkpoint: the current serializer restores a view as ``bytes``, not as a ``memoryview``.

Python syntax at a glance
-------------------------

Only the **Supported in the prototype** column describes the experimental implementation.
The **Could support** column lists extensions that reuse existing graph types, not planned features.
Direct calls to Python builtins such as ``len(...)``, ``sum(...)``, and ``range(...)`` are not supported in the prototype; ``partial(...)`` is a graph intrinsic.

.. list-table::
   :header-rows: 1
   :widths: 22 39 39

   * - Category
     - Supported in the prototype
     - Could support
   * - Bindings
     - Name assignment; output unpacking; carried-state updates, including supported augmented assignments
     - Walrus (``:=``); local type annotations; unpacking values with a known shape
   * - Arithmetic
     - Numeric ``+``, ``-``, ``*``, ``//``, ``%``; unary ``+`` and ``-``; mixed ``bool + int`` in either order
     - ``/``, ``**``, bitwise operators and shifts on known types; matrix multiplication with a defined operand contract
   * - Comparisons
     - Numeric ordering; numeric or boolean equality; ``is None``, ``is not None``, and declared error-member tests
     - Chained comparisons; membership in typed collections
   * - Boolean expressions
     - ``not``; short-circuit ``and`` and ``or`` on booleans
     - Truth tests on known types; operand-returning ``and`` and ``or`` with a checked result contract
   * - Text
     - String literals, wires, and mapping keys
     - Scalar f-strings; concatenation; selected formatting operations
   * - Literals and displays
     - Finite scalar literals; ``None``; dict displays in supported port and return positions; collection literals inside supported collection expressions
     - Standalone list and dict literals with known element types
   * - Access and updates
     - Declared fields; single-element list and dict indexing; supported property reads in collection expressions
     - Slices; updates that produce a new typed collection rather than mutating an aliased object
   * - Function signatures
     - Fixed, annotated parameters and return type
     - No extension proposed here; the interface must still be known at build time
   * - Calls
     - Declared tasks and subgraphs; explicit positional and keyword arguments; graph ``partial``
     - Selected typed builtins; nested calls to declared placements when ordering and dependencies are explicit
   * - Method calls
     - Special syntax: placement ``.alias()`` and ``.catch()``; ``mapping.items()`` in comprehensions
     - Selected methods on known types, such as ``str.startswith()`` and ``dict.get()``
   * - Call argument unpacking
     - ``step(**bundle)`` for a matching declared namespace (see :ref:`topics:workflows:graphs:spreading`)
     - Positional unpacking from a statically known shape, with one binding per target port
   * - Branches
     - ``if``/``elif``/``else``; conditional expressions
     - ``match``/``case`` over declared types with statically checkable captures
   * - Loop control flow
     - ``while``
     - ``for`` over a typed collection or integer range; loop ``else``
   * - Collection and sequence expressions
     - List and dict comprehensions, including filters and ``mapping.items()``
     - ``range(...)`` as a source of integers for typed iteration
   * - Parallel mapping
     - ``par_map`` over owned collections
     - Mapping over other typed sequences with a defined result contract
   * - Jump statements
     - ``return``, including early return from branches and loops
     - ``break`` and ``continue`` with known targets and checked state
   * - Failures and assertions
     - Declared failure results
     - Explicit checks and handlers for declared failures
   * - Context managers
     - Graph-specific ``with dataflow():``
     - Other engine-defined scopes with explicit lifecycle and restart semantics
   * - Declarations and other statements
     - Graph docstring; references to declarations defined or imported at module scope
     - ``pass`` as a no-op

For call interfaces, the prototype does not accept variadic ``*args`` or ``**kwargs`` parameters, positional unpacking at a call, or keyword unpacking from a general dictionary.
``step(**bundle)`` is supported when ``bundle`` is a declared namespace with matching fields.

What we could support with our type system
------------------------------------------

These extensions are not implemented in the prototype, but could reuse existing graph types and port contracts.
They would still need lowering, execution, and checkpoint rules; they would not require new port types or a graph-body import system.

.. list-table:: Candidate extensions
   :header-rows: 1
   :widths: 37 63

   * - Feature
     - What an implementation would need to define
   * - ``str + str -> str``, ``str.lower() -> str``, ``str.startswith(str) -> bool``
     - Use existing string and boolean contracts; recognize and implement only the specified operation or method signature.
   * - ``f'{count:04d}' -> str`` for an integer wire
     - Lower interpolation and define a supported set of input types, conversions, and format specifiers, without calling arbitrary ``__format__`` methods.
   * - ``len(list[T]) -> int``, ``len(str) -> int``, ``abs(int) -> int``
     - Specify the supported operand kinds; do not invoke arbitrary ``__len__`` or ``__abs__`` implementations.
   * - ``sum(list[int]) -> int``, ``sum(list[float]) -> float`` with optional ``start``
     - Aggregate typed scalars using the existing numeric contracts; define the empty-collection result, the allowed ``start`` type, and how non-finite intermediates are handled. Do not accept arbitrary iterables or user-defined ``__add__``/``__radd__`` implementations.
   * - ``float / float -> float``, ``int / int -> float``
     - Define numeric promotion, zero-division behavior, and how non-finite results are handled.
   * - ``list[T][i:j] -> list[T]``, ``str[i:j] -> str``
     - Preserve the element contract for lists and define slice bounds and the behavior of owned collections.
   * - Assignment expressions (``:=``)
     - Define when the binding takes effect and which paths can use it, including through short-circuit expressions.
   * - ``range(start, stop, step)``
     - Use integer bounds and a step as loop state; the bounds can be runtime values without changing the element type.
       This need not make a Python ``range`` object a graph port type.
   * - ``for item in values:``
     - Lower one statically known body with a typed iteration variable.
       The length can be known only at runtime, just as the iteration count of ``while`` can be; checkpoint the iterable or its bounds and the loop's position and state.
   * - ``break`` and ``continue``
     - Add known targets (loop exit or next iteration check), validate the state carried on each path, and preserve the jump across restarts.
       The execution trace is already runtime-dependent for ``while``; the possible paths and port contracts remain statically checkable.
   * - ``bytes(str, str) -> bytes``
     - Add an inline constructor for known encodings.
       Raw ``bytes`` already works on supported checkpoint-only ports, but durable binary data needs a node such as ``orm.SinglefileData``.

What does not fit the graph model
---------------------------------

A supported type is not enough: the compiler must be able to lower the syntax and check its contracts, and the engine must define how to execute it, checkpoint any live values, and represent values at provenance boundaries.
For example, ``str + str`` uses a supported type but still needs an operator rule; that is an implementation gap, not a design limit.

The following features conflict with the graph model **in their unrestricted Python form**:

* **Arbitrary execution in the graph body:** ``eval``, ``exec``, runtime imports, and unrestricted calls or dispatch can run code the graph compiler cannot describe in advance.
  For example, native scalar f-strings could fit; invoking arbitrary user-defined ``__format__`` hooks inline would cross this boundary.
* **Untracked effects and live resources:** arbitrary file I/O, open handles, and execution state that cannot be resumed are not inline graph state.
  Use ``@task`` for ordinary Python and its effects, or an explicit graph feature with defined lifecycle and restart semantics.

Use the prototype's ``build()`` to check a declaration against the prototype's rules.
