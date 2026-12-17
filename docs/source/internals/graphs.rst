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

Lowering graph source
---------------------

The compiler walks the Python abstract syntax tree (AST), resolving names, call targets, and types as it builds ``GraphIR``.
A task call becomes a process step; a computation such as ``prepare(x) + 1`` puts the addition in an expression step and adds a dependency on the output of ``prepare``.
The compiler splits an expression when a nested process call interrupts Python evaluation order and adds an ordering dependency if no value dependency already enforces that order.
An assignment records the resulting reference under the assigned name so later statements can use it.
Dependencies refer to persisted graph-local step IDs, not to the labels used for provenance call links.

The runner consumes only the finished ``GraphIR``, without needing the Python AST.

From source to GraphIR
----------------------

This example uses all five step kinds: a task call, a subgraph call, an expression step, a branch, and a loop.
Save the supporting declarations and the graph in the same Python module.

.. dropdown:: Supporting task and subgraph declarations

    .. code:: python

        from aiida.engine import graph, task


        @task
        def add(x: int, y: int) -> int:
            return x + y


        @task
        def above_zero(value: int) -> bool:
            return value > 0


        @graph
        def decrement(value: int) -> int:
            return add(x=value, y=-1)

**Python source**

.. code:: python

    @graph
    def example(value: int, fallback: int, running: bool):
        initial = add(x=value * 2, y=1)
        if initial > 2:
            current = decrement(value=initial)
        else:
            current = fallback
        while running:
            current = decrement(value=current)
            running = above_zero(value=current)
        return {
            'summary': {'initial': initial, 'final': current},
            'fallback': fallback,
        }


    template = example.build()

**GraphIR with nested templates**

.. The diagram source comes from to_mermaid(example.build()).

.. mermaid:: includes/graph-lowering.mmd
   :alt: Graph inputs feed expression, task, branch, and loop steps, including the nested decrement calls and the loop body.

Step labels join the enclosing names with slashes, so ``branch_3/decrement/add`` is the ``add`` call inside the ``decrement`` subgraph in the branch's true arm.
Unlabeled edges enter region inputs; labeled edges pass a value between steps.

``build()`` declares the three required graph inputs and lowers the body without running any tasks or subgraphs.
The top-level ``steps`` tuple contains these steps in lowering order; the IDs identify steps but do not indicate execution order.

.. list-table::
   :header-rows: 1
   :widths: 8 21 20 51

   * - ID
     - Label
     - IR type
     - Contents
   * - ``1``
     - ``expression``
     - ``ExprStep``
     - Computes ``value * 2`` and supplies its ``result`` to ``add.x``.
   * - ``0``
     - ``add``
     - ``TaskCall``
     - Holds the task spec for ``add`` and stores the literal ``y=1`` directly in its inputs.
       The name ``initial`` refers to this call's ``result``; the assignment does not create a step.
   * - ``3``
     - ``expression_2``
     - ``ExprStep``
     - Compares ``initial`` with ``2``.
   * - ``2``
     - ``branch_3``
     - ``BranchControl``
     - Holds both arm templates and a ``predicate`` that points to step ``3``.
       The predicate is not a value dependency into either arm.
   * - ``4``
     - ``loop_5``
     - ``LoopControl``
     - Holds a body template and uses ``running`` as its ``condition_port``.

The graph input ``value`` feeds ``expression.operand_0`` through a dependency with ``source=Source.GRAPH_INPUT``.
The literal ``2`` in ``value * 2`` is part of the expression tree and needs neither an input dependency nor its own step.

The branch arms are separate ``GraphIR`` templates with their own scopes and step IDs.
The true arm captures ``initial`` and contains a ``GraphCall`` whose nested ``decrement`` template calls ``add``.
The false arm captures ``fallback`` and exposes it directly without a step.
Only the selected arm runs; either way, the outer scope binds ``current`` to the branch's output.

The loop starts with ``current`` from the branch and ``running`` from the graph input.
Its body calls ``decrement`` and feeds the updated ``current`` to ``above_zero`` to produce the next ``running`` value.
The loop passes through its initial values if it never runs; otherwise it exposes the values from its last iteration.

The return statement creates a tree of output endpoints, not another step.
``summary.initial`` refers to step ``0``'s ``result``, ``summary.final`` to step ``4``'s ``current``, and ``fallback`` directly to the graph input, represented by an endpoint with no step ID.
The ``summary`` dictionary groups existing nodes; it does not create a data node.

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
