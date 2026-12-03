.. _reference:graph_python:

Inline Python expressions in graphs
===================================

A ``@graph`` body uses Python syntax, but AiiDA compiles it to a graph instead of executing it as Python.
Inline expressions compute native values inside the graph runner without launching child processes.
Module-level code and ``@task`` bodies still run as ordinary Python.

This reference covers inline expressions only, including forms explored on ``origin/graph/python-inline`` and possible extensions beyond it.
Prototype features are not available in the current implementation unless also listed as supported.
Candidates are not implementation commitments or part of the next slice.
For process calls, port declarations, and workflow control flow, see :ref:`topics:workflows:graphs`.

Value types and boundaries
--------------------------

A port's declared type describes what can travel along a wire; it does not make every Python operation on that type available inline.
A supported inline operation may compute a native value even when its input contract also admits an AiiDA node.
For example, ``int.to_bytes()`` can read an integer operand and produce native ``bytes`` without creating a data node.

.. list-table:: Value and port types
   :header-rows: 1
   :widths: 36 64

   * - Type or annotation
     - Role in a graph
   * - ``int``, ``float``
     - Numeric scalar ports and inline operands; inline floating-point literals, operands, and results must be finite.
   * - ``bool``, ``str``
     - Scalar ports and control values or text; a port contract alone does not enable inline boolean or string operations.
   * - ``None``, ``T | None``, ``T | U``
     - A present null and absence are separate concerns; an operator must accept all the declared operand alternatives.
       A ``-> None`` return annotation declares no outputs.
   * - ``bytes`` and native tuples
     - ``to_bytes()`` and ``as_integer_ratio()`` can produce native values without storing a data node.
       Durable binary data needs a node such as ``orm.SinglefileData``, and the tuple has no inline indexing or unpacking yet.
   * - ``list[T]``, ``dict[str, T]``
     - Collection-valued ports; the prototype carries the element type for inline indexing, comprehensions, and iteration where supported.
       JSON-compatible collections store as ``orm.List`` or ``orm.Dict``.
   * - Collections of data nodes
     - Typed collections of nodes use owned ``orm.DataList`` or ``orm.DataDict`` containers.
       Inline member access to those containers was explored in the prototype.
   * - ``orm.List``, ``orm.Dict``, ``orm.DataList``, ``orm.DataDict``, and other ``DataNode`` subtypes
     - Wire nodes through compatible ports; an unparameterized collection node does not declare a member contract, and plugin classes do not automatically enable their methods inline.
   * - Enum members
     - Can be represented by ``EnumData``; the prototype supports inline tests against declared error members.

A declared port namespace is not a dictionary-valued leaf or an inline model constructor.
A native inline result can feed a compatible task input, but returning it directly cannot turn it into a new graph output node.

Before adding support for an operation, answer three questions separately:

* **Source and types:** Can we recognize the syntax, resolve the operation, and check operand and result types before a task runs?
* **Execution and restart:** Can we execute the operation without arbitrary dispatch and restore live values without changing their meaning?
* **Provenance:** Does the result stay inside the runner, or can it cross a task or graph boundary using an existing port contract?

Inline-only values need not have a port representation.
For example, a ``frozenset[T]`` could support membership without crossing a process boundary, and a read-only ``memoryview`` over immutable bytes could be consumed within an expression.
Neither is supported; keeping a view live across a checkpoint would also require a representation that restores a view rather than plain ``bytes``.

Syntax inventory
----------------

The prototype column records forms explored, not the full Python semantics of each form.
The candidates column lists compatible directions that still need typing, evaluation, and checkpoint rules.

.. list-table:: Inline expression syntax
   :header-rows: 1
   :widths: 17 26 34 23

   * - Area
     - Supported
     - Also explored in the prototype
     - Further candidates
   * - Bindings
     - Use inline results as task arguments or bind them to a name, including standalone finite scalars.
     - ``:=`` with path-sensitive scope.
     - Unpacking native values of known shape, such as fixed tuples.
   * - Arithmetic
     - Numeric ``+``, ``-``, ``*``, ``//``, ``%``, ``/``, unary signs, and mixed ``bool + int`` in either order.
       Integer powers, shifts and binary bitwise operators.
     -
     - Matrix multiplication with explicit operand and result rules.
   * - Comparisons and logic
     - Numeric ordering comparisons, numeric/boolean/string equality, and ``is None`` tests.
       Ordering and equality chains, strict boolean ``not``, ``and`` and ``or``, and conditional expressions.
       Declared enum-member identity tests and typed membership.
     -
     - Truth tests and operand-returning boolean expressions with a checked result contract.
   * - Text
     - String literals, wires, mapping keys, concatenation, ``str.lower()``, ``str.startswith(prefix)``, and scalar f-strings.
     -
     - More formatting specs or conversions with defined native semantics.
   * - Literals and displays
     - Finite scalar and ``None`` literals, byte literals in inline expressions, and supported dict displays for port namespaces or literal mappings.
       Non-empty list and string-keyed dict displays with inferred element contracts.
     -
     - Empty displays with contextually inferred element types.
   * - Access and updates
     - Declared field selection and integer properties ``real``, ``imag``, ``numerator``, and ``denominator``.
       Typed list indexing and dict lookup (including owned collections), list and string slices, and scalar node ``.value``.
     -
     - Updates that produce new typed collections instead of mutating an aliased object.
   * - Collections
     - List and dict comprehensions with typed captures and boolean filters.
       Iteration over typed lists, mapping keys, registered ``mapping.items()``, and ``range(...)``.
     -
     - Additional typed iteration sources.
   * - Free functions
     - Selected typed builtins: ``len`` on strings and typed collections, ``abs`` on integers, ``sum`` on numeric lists, and ``bytes`` with allowlisted encodings.
     -
     - Additional registered builtins with explicit signatures and result types.
   * - Methods
     - Integer ``as_integer_ratio()``, ``bit_count()``, ``bit_length()``, ``conjugate()``, ``to_bytes()``, and ``int.from_bytes()``.
       ``is_integer()`` requires Python 3.12 or later.
       String ``lower()`` and ``startswith(prefix)``.
       Typed mapping ``items()``.
     -
     - Other methods with explicit contracts, such as ``dict.get()``.

Assignment expressions (``:=``) are not supported: a name defined in a skipped operand might not exist later.
Bind a value on its own line when it must be present for subsequent expressions.
Unrestricted ``eval``, ``exec``, runtime imports, and user-defined dispatch cannot be lowered to a known graph.
File I/O, open handles, and other live resources belong in a task or an explicit engine feature with a lifecycle and restart contract.

Lessons from the prototype
--------------------------

The problem was not the number of features in the inventory.
It was implementing some features as exceptions in several compiler paths rather than extending the contract those paths share.
The prototype surfaced several examples:

* **Methods and builtins were recognized by name in too many places.** ``lower`` and ``startswith`` have separate AST recognizers and lowering functions, and their names also appear in the expression loader and evaluator.
  ``len``, ``abs``, ``sum``, and ``bytes`` similarly share a call node but still use a fixed name list and scattered signature checks.
  For ordinary calls, put the name, signature, result type, and implementation in one registry keyed by the resolved receiver type and member name, or by the resolved builtin for free functions.
  Each context should consume the resulting typed expression, not recognize the method again.
* **Expression typing depended on the surrounding syntax.** F-string interpolation explicitly recognized ``str.lower()``, and adding arithmetic to comprehensions required a separate fix to recognize the local loop variable in an operand path.
  Formatting, arithmetic, conditions, and call arguments should consume a typed operand from the same expression binder with the appropriate lexical scope.
  An f-string still needs its own format rules, but it should not need a list of methods that can produce the formatted value.
* **Collection typing had more than one source of truth.** The prototype added an element contract to ``LeafShape`` after collection consumers had begun re-reading annotations, and kept fallbacks in some paths.
  Carry the element type once from the declared or inferred collection type so indexing, aggregation, and iteration can reuse it.
  ``mapping.items()`` restricted to a dict comprehension is a useful experiment, but it is not support for a general registered method returning items.

Do not force every inline form into a call registry: ``and``, ``or``, and conditional expressions decide which operands run at all.
They need explicit evaluation rules, unlike an ordinary scalar member call.

Scalar operators
----------------

Arithmetic accepts plain integers and finite floats (or their corresponding AiiDA scalar nodes).
True division returns a float; other numeric operators return an integer for two integers and a float if either operand is a float.
``+`` also accepts two strings, or one integer and one boolean (producing an integer).
``**``, ``<<`` and ``>>`` require integer operands and an exponent or shift amount between 0 and 1024, inclusive.
Division by zero, non-finite numeric inputs or results, and out-of-range exponents or shift amounts fail at runtime.
Ordering compares only numbers; equality accepts two numbers, two booleans, or two strings.
Comparison results are native booleans, and arithmetic and comparison results can be restored from checkpoints without reevaluating their operands.
``is`` and ``is not`` also compare a present enum wire with a declared enum member; a stored ``EnumData`` is compared by enum identity and member name rather than node identity.
The registered ``.value`` projection exposes the native value of a declared ``orm.Int``, ``orm.Float``, ``orm.Bool`` or ``orm.Str`` without enabling arbitrary node attributes.

Short-circuit expressions
-------------------------

``not``, ``and`` and ``or`` accept non-nullable boolean operands and produce native booleans, not the original operands.
The condition of a ternary must be boolean, and both arms must have the same non-nullable scalar type (integer, float, boolean, string or bytes).
A ternary unwraps scalar nodes and produces a native value of that type.
A comparison chain evaluates each operand at most once and stops at the first false comparison.
Expressions that may be skipped cannot contain process calls; use a previously bound wire or a workflow branch instead.
Skipped inline operations cannot fail because they are not evaluated, and live computed results are saved normally at checkpoints.

Typed collections and builtins
------------------------------

Lists require integer indices and string-keyed mappings require string keys.
Neither untyped collections nor nullable collection unions declare enough information to index their elements.
List and string slices accept integer bounds and steps or ``None``; a list slice produces a new native list without changing the original.
Missing keys, out-of-range indices and a zero slice step fail at execution.
``in`` and ``not in`` support compatible scalar membership in typed lists, key membership in typed mappings, substring tests, and integer membership in ranges.
Booleans do not compare equal to integers in membership tests.
An inline display infers its member contract from its values.
When passing a dict display directly to a fixed port namespace, the namespace syntax still applies.

Builtins bind against the resolved Python builtin; merely naming a user function ``len``, for example, does not register it.
``len``, ``abs`` and ``sum`` each take one positional operand, and ``bytes(text, encoding)`` takes two.
``sum`` starts with integer zero and requires finite numbers; the result can be an integer even for a float list if it is empty.
``bytes`` permits only ``ascii``, ``utf-8`` and ``latin-1``, with strict encoding errors.
Live native lists, dicts, and bytes use the same checkpoints as other inline results.

Comprehensions
--------------

List and dict comprehensions support one synchronous iteration clause and any number of boolean filters.
The target is a local name; a typed mapping's registered ``items()`` supplies two local names in a pair.
Typed mappings iterate over their string keys by default, and ``range`` takes one to three integer arguments.
Sources are limited to 100,000 entries per comprehension.
Bodies and filters can use previously computed wires but cannot contain process calls.
The runner evaluates only entries passing the filters, producing a new native list or dict.
An items snapshot can be bound to a name and restored from a checkpoint; it is not a live view or a port type.

Formatting
----------

F-strings interpolate non-nullable integers, finite floats, booleans and strings, including their AiiDA node equivalents.
The format spec must be literal: an empty spec uses the native default, ``s`` accepts strings, ``d`` accepts integers, and ``.0f`` through ``.12f`` accept numbers.
Conversion flags and nested replacements in format specs are not supported.
Formatting produces native text that can feed a task input and survive a checkpoint.

Registered string methods
-------------------------

A registered string operation can consume the output of a task and supply an input to another task:

.. code-block:: python

   from aiida.engine import graph, task


   @task
   def read_label() -> str:
       return 'Ready'


   @task
   def is_ready(label: str) -> bool:
       return label == 'ready'


   @graph
   def check_label() -> bool:
       return is_ready(label=read_label().lower())

``lower()`` takes no arguments and returns a native ``str``.
``startswith(prefix)`` takes exactly one positional string and returns a native ``bool``; tuple prefixes, offsets and keyword arguments are not supported.
The receiver and prefix must be declared non-nullable strings (native ``str`` or ``orm.Str``).
Unsupported methods, argument syntax and declared types are rejected at build time.
Only the declared tasks run as child processes, and the graph returns the output node from ``is_ready``.
If an inline result is live at a checkpoint, resuming uses its saved native value without rerunning the producer.
