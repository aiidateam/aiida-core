.. _reference:graph_python:

Python expressions in graphs
============================

A ``@graph`` body uses a subset of Python syntax to declare a workflow; it does not run as ordinary Python.
The graph runner evaluates the expressions listed here without launching a child process for the expression itself.
Module-level code and ``@task`` bodies still run as ordinary Python.
For task declarations, port bindings, and workflow control flow, see :ref:`topics:workflows:graphs`.

Supported syntax
----------------

.. list-table::
   :header-rows: 1
   :widths: 24 76

   * - Category
     - Supported syntax and operand types
   * - Arithmetic
     - Binary ``+``, ``-``, ``*``, ``/``, ``//``, and ``%``, and unary ``+`` and ``-``, on integers and finite floats.
       Division with ``/`` always returns a float; the other arithmetic operators return a float if either operand is a float.
       ``+`` also concatenates two strings or adds an integer and a boolean in either order.
   * - Integer operators
     - ``&``, ``|``, ``^``, ``**``, ``<<``, and ``>>`` on integers.
       Exponents and shift amounts must be between 0 and 1024, inclusive.
   * - Comparisons
     - ``<``, ``<=``, ``>``, and ``>=`` on numbers; ``==`` and ``!=`` on two numbers, two booleans, or two strings.
       Comparisons return a Python ``bool`` and can be used directly in a graph condition.
       Ordering and equality can be chained, as in ``0 < value <= limit``; each operand is evaluated at most once.
   * - Identity tests
     - ``is`` and ``is not`` as boolean expressions, comparing with ``None`` or testing a present enum value against a declared member.
       An ``EnumData`` node is compared by its enum and member, not by node identity.
   * - Failure type tests
     - ``isinstance(result.failure, ZeroDenominator)`` and its negation in a graph condition.
       The second argument names a ``Failure`` subclass such as ``ZeroDenominator`` in :ref:`topics:workflows:graphs:declared_failures`.
   * - Membership
     - ``in`` and ``not in`` for compatible scalar values in typed lists, string keys in typed mappings, substrings in strings, and integers in ranges.
       A boolean does not compare equal to an integer in a membership test.
   * - Boolean expressions
     - ``not``, ``and``, and ``or`` on non-nullable booleans.
       ``and`` and ``or`` short-circuit and return a Python ``bool``, not one of the original operands.
   * - Conditional expressions
     - ``a if condition else b`` with a boolean condition and two branches of the same non-nullable scalar type (``int``, ``float``, ``bool``, ``str``, or ``bytes``).
       Only the selected branch is evaluated, and any scalar node result is unwrapped to its Python value.
   * - Indexing and slicing
     - Integer indices for typed lists and string keys for typed mappings.
       Typed lists and strings support slices whose bounds and step are integers or ``None``.
   * - Collection displays
     - Non-empty list and string-keyed dict displays, such as ``[x, x + 1]`` and ``{'count': x + 1}``.
       The element type is inferred from the values; nested collections must have matching element contracts.
       Tuple displays such as ``(x, 'label')`` keep the type of each position.
   * - Tuple unpacking
     - Assign a fixed-length tuple to plain names, such as ``value, label = pair``.
       The number of names must match the tuple length.
       Use ``_`` to discard a position.
       Nested unpacking and starred targets are not supported.
   * - Comprehensions
     - List and dict comprehensions with one synchronous iteration clause and optional boolean filters.
       Iterate over a typed list, the keys or ``items()`` of a typed mapping, or a ``range()``.
       Bind each list item, mapping key, or range value to a single local name.
       Unpack each ``items()`` pair into two distinct local names using ``key, value`` or ``[key, value]``.
       Nested unpacking, starred targets, and assignments to attributes or subscripts are not supported.
       Filters and result expressions can read graph inputs and previously bound names but cannot call tasks or subgraphs.
   * - F-strings
     - Interpolation of non-nullable integers, finite floats, booleans, and strings.
       The literal format specifier may be empty, ``s`` for strings, ``d`` for integers, or ``.0f`` through ``.12f`` for numbers.
       Conversion flags and nested replacements in format specifiers are not supported.
   * - Nested process calls
     - Calls with a result can supply an operand or feed another call, as in ``consume(value=produce() + 1)``.
       An earlier eager expression in the same statement must succeed before a later nested call can start, even if the call does not use its result.
       Independent calls can still run concurrently.
       A task or subgraph call cannot appear in an operand that short-circuiting may skip; use an already bound value or an explicit workflow branch instead.

Where a scalar operation accepts ``int``, ``float``, ``bool``, or ``str``, it also accepts the corresponding AiiDA scalar node.
Typed collection operations require a declared element type, such as ``list[int]`` or ``dict[str, int]``.
Division by zero, non-finite numeric values or results, out-of-range indices, missing keys, and zero slice steps are reported at runtime.

Supported builtins, methods, and properties
-------------------------------------------

Builtin calls are resolved by identity: a user-defined function named ``len`` is not treated as the builtin.

.. list-table::
   :header-rows: 1
   :widths: 24 76

   * - Operation
     - Supported interface
   * - ``len(value)``
     - One positional argument: a string, typed list, or typed mapping.
   * - ``abs(value)``
     - One positional integer argument.
   * - ``sum(values)``
     - One positional typed list of finite numbers.
       The accumulator starts at integer zero, so even an empty float list returns an integer.
   * - ``bytes(text, encoding)``
     - Two positional string arguments.
       Supported encodings are ``ascii``, ``utf-8``, and ``latin-1``, with strict error handling.
   * - ``range(...)``
     - One to three positional integer arguments.
       The result can be used as a comprehension source or in a membership test.
   * - String case and character tests
     - ``capitalize()``, ``casefold()``, ``lower()``, ``swapcase()``, ``title()``, and ``upper()``.
       ``isalnum()``, ``isalpha()``, ``isascii()``, ``isdecimal()``, ``isdigit()``, ``isidentifier()``, ``islower()``, ``isnumeric()``, ``isprintable()``, ``isspace()``, ``istitle()``, and ``isupper()``.
   * - String search and matching
     - ``count()``, ``find()``, ``index()``, ``rfind()``, and ``rindex()`` take a substring and optional positional ``start`` and ``end`` bounds (integers or ``None``).
       ``startswith()`` and ``endswith()`` take the same bounds and accept a string or a typed string tuple, such as the result of ``partition()``.
   * - String splitting and joining
     - ``split()``, ``rsplit()``, and ``splitlines()`` produce a typed ``list[str]``.
       ``partition()`` and ``rpartition()`` produce three-element string tuples that can be unpacked or passed to another supported member.
       ``join()`` accepts a string, typed list or tuple of strings, or mapping with string keys.
   * - Other string methods
     - ``center()``, ``expandtabs()``, ``ljust()``, ``lstrip()``, ``removeprefix()``, ``removesuffix()``, ``replace()``, ``rjust()``, ``rstrip()``, ``strip()``, and ``zfill()``.
       ``encode()`` supports the same encodings and strict error handling as ``bytes(text, encoding)``.
       ``format()``, ``format_map()``, ``maketrans()``, and ``translate()`` are not supported; use a restricted f-string or compute the result in a task.
   * - Integer methods
     - ``as_integer_ratio()``, ``bit_count()``, ``bit_length()``, ``conjugate()``, and ``is_integer()`` (Python 3.12 or later).
       ``as_integer_ratio()`` produces a two-element integer tuple that can be unpacked.
   * - Integer byte conversions
     - ``value.to_bytes(length=1, byteorder='big', signed=False)`` and ``int.from_bytes(data, byteorder='big', signed=False)``.
       The input to ``int.from_bytes()`` must be ``bytes``, a typed ``list[int]``, or a ``range()`` result.
   * - Integer properties
     - ``real``, ``imag``, ``numerator``, and ``denominator``.
   * - ``mapping.items()``
     - Takes no arguments on a typed mapping and produces a snapshot of key-value pairs rather than a live view.
   * - Scalar node ``.value``
     - Reads the Python value of an ``orm.Int``, ``orm.Float``, ``orm.Bool``, or ``orm.Str`` without enabling access to arbitrary node attributes.

Expression results that are still needed after a checkpoint are saved and restored without reevaluating the expression.
A plain Python result can feed a compatible task input, but a graph output must be an existing AiiDA node.
