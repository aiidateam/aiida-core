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

.. _internal_architecture:graphs:inspecting:

Inspecting the intermediate representation
------------------------------------------

For the ``multiply_add`` example in :ref:`topics:workflows:graphs`, ``multiply_add.build()`` returns a ``GraphIR`` without running any tasks.
Use ``GraphIR.to_dict()`` to get its JSON-serializable representation and ``GraphIR.from_dict()`` to reconstruct it from trusted data.
A function-backed task's executor can include a pickled payload; see :ref:`topics:workflows:graphs:where_to_define`.

.. dropdown:: JSON for ``multiply_add``, abridged

    .. code:: json

        {
          "tasks": [
            {"id": 0, "name": "multiply", "kind": "process"},
            {"id": 1, "name": "add", "kind": "process"}
          ],
          "dependencies": [{"source": 0, "target": 1, "source_port": "result", "target_port": "x"}],
          "inputs": {"x": [[0, "x"]], "y": [[0, "y"]], "z": [[1, "y"]]},
          "outputs": {"result": {"task": 1, "port": "result"}}
        }

The ``tasks`` array lists the graph steps, and the dependency from step ``0`` to step ``1`` supplies the ``x`` input of ``add`` with the ``result`` output of ``multiply``.
The ``inputs`` mapping wires graph inputs into steps, and ``outputs`` exposes step outputs as graph outputs.

:py:func:`~aiida.engine.processes.graphs.viz.to_mermaid` renders the same graph as Mermaid source.

.. dropdown:: Mermaid source for ``multiply_add``

    .. code:: text

        flowchart TD
            in__x{{x}}
            in__y{{y}}
            in__z{{z}}
            in__x -->|x| step_0
            in__y -->|y| step_0
            in__z -->|y| step_1
            step_0["multiply"]
            step_1["add"]
            step_0 -->|result -> x| step_1
            out__result[/result/]
            step_1 -->|result| out__result
