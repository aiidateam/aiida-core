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
The binding is what lets the compiler wire the two ports together without running either task.
In ``GraphIR``, routes wire graph inputs to task ports, while dependencies can wire one task's output to another task's input.

For writable inputs, the destination port declares ``PortField(mutable=True)``, but the graph checks permission on the binding that supplies it.
For example, a caller can pass the same node to two graph inputs even if only one is declared writable.
The two bindings still have different permissions even though they resolve to the same UUID.
If a branch selects between them, the scheduler checks the selected binding before dispatching the task.
The task receives an unstored copy, and its provenance input link still points to the original node.
