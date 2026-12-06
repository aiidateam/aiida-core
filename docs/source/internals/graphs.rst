.. _internal_architecture:graphs:

Graph internals
===============

Ports and bindings
------------------

A **port** declares an input or output endpoint and its contract.
A **binding** records what supplies a value, such as a graph input or an earlier task output.

.. code-block:: python

    prepared = prepare(structure=original)
    return expand(structure=prepared)

``expand(structure=prepared)`` is a **call site**, meaning a particular call in the graph source.
The assignment to ``prepared`` binds a name to the result of a different call site.
The compiler lowers each call site to a graph step.
Branches and loops also become graph steps, but they are not call sites.

In the call to ``expand``, ``structure`` is the input port and ``prepared`` refers to the output of ``prepare``.
The compiler adds a **value dependency** to ``GraphIR`` from the output port of ``prepare`` to the input port of ``expand`` without running either task.
A value dependency can also come from a graph input, such as ``original`` supplying ``prepare``; in that case there is no producing step to wait for.
Literal inputs are stored directly on the step and do not need a dependency.
An **ordering dependency** has no ports: it requires one step to finish before another starts, without passing a value.

For writable inputs, the destination port declares ``PortField(mutable=True)``, but the graph checks permission on the binding that supplies it.
For example, a caller can pass the same node to two graph inputs even if only one is declared writable.
The two bindings still have different permissions even though they resolve to the same UUID.
If a branch selects between them, the scheduler checks the selected binding before dispatching the task.
The task receives an unstored copy, and its provenance input link still points to the original node.

Lowering graph source
---------------------

The compiler walks the Python abstract syntax tree (AST), resolving names, call targets, and types as it builds ``GraphIR``.
A task call becomes a process step; a computation such as ``prepare(x) + 1`` puts the addition in an expression step and adds a dependency on the output of ``prepare``.
The compiler splits an expression when a nested process call interrupts Python evaluation order and adds an ordering dependency if no value dependency already enforces that order.
An assignment records the resulting reference under the assigned name so later statements can use it.
Dependencies refer to persisted graph-local step IDs, not to the labels used for provenance call links.

The runner consumes only the finished ``GraphIR``, without needing the Python AST.
