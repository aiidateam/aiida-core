###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################

"""Track write permission on graph bindings independently of node identity.

A port declares an endpoint. A binding identifies the source that supplies its value.
"""

from __future__ import annotations

import typing as t
from collections.abc import Callable, Mapping

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.engine.processes.graphs.expressions import PythonExpression
from aiida.engine.processes.graphs.inline_operations import operation_spec
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    GraphCall,
    GraphIR,
    GraphStep,
    InlineExpression,
    LoopControl,
    OutputTree,
    TaskCall,
)
from aiida.engine.processes.ports import InputPort, PortNamespace
from aiida.orm import CalculationNode

# A boolean applies to every leaf below it. None means the path is unknown at build time.
BindingMutability: t.TypeAlias = 'bool | dict[str, BindingMutability] | None'


def select_mutability(mutability: BindingMutability, path: str) -> BindingMutability:
    """Select a binding, inheriting a whole-tree permission when applicable."""
    for part in path.split('.') if path else ():
        if not isinstance(mutability, dict):
            break
        mutability = mutability.get(part, mutability.get('', True))
    return mutability


def declared_input_mutability(ports: PortNamespace) -> dict[str, BindingMutability]:
    """Start a named graph at its declared input permissions."""
    return {
        name: declared_input_mutability(port) if isinstance(port, PortNamespace) else port.mutable
        for name, port in ports.items()
        if isinstance(port, (InputPort, PortNamespace))
    }


def set_binding_mutability(inputs: dict[str, BindingMutability], path: str, mutability: BindingMutability) -> None:
    """Wire one descendant without changing permissions for its siblings."""
    *parents, leaf = path.split('.')
    for name in parents:
        child = select_mutability(inputs, name)
        nested: dict[str, BindingMutability] = dict(child) if isinstance(child, dict) else {'': child}
        inputs[name] = nested
        inputs = nested
    inputs[leaf] = mutability


def wired_input_mutability(
    graph: GraphIR, task: GraphStep, given: BindingMutability, output: Callable[[str], BindingMutability]
) -> dict[str, BindingMutability]:
    """Follow graph routes and dependencies alongside the corresponding values."""
    inputs: dict[str, BindingMutability] = {}
    for name, routes in graph.inputs.items():
        for route in routes:
            if route.task == task.name:
                set_binding_mutability(inputs, route.port, select_mutability(given, name))
    for edge in graph.dependencies:
        if edge.target == task.name and edge.carried_between is not None:
            source, target = edge.carried_between
            set_binding_mutability(inputs, target, select_mutability(output(edge.source), source))
    return inputs


def output_mutability(tree: OutputTree, resolve: Callable[[Endpoint], BindingMutability]) -> BindingMutability:
    """Regroup bindings without granting permission as they leave a scope."""
    if isinstance(tree, Endpoint):
        return resolve(tree)
    return {name: output_mutability(child, resolve) for name, child in tree.items()}


def expression_mutability(expression: PythonExpression, inputs: BindingMutability) -> BindingMutability:
    """Return the write permission of an evaluated expression leaf."""
    from typing_extensions import assert_never

    from aiida.engine.processes.graphs.expressions import (
        Application,
        BinaryOperation,
        BooleanOperation,
        Comparison,
        ComparisonChain,
        Comprehension,
        Conditional,
        FormatValue,
        Literal,
        MemberAccess,
        MemberCall,
        NotOperation,
        Reference,
        UnaryOperation,
    )

    if isinstance(expression, Reference):
        return select_mutability(inputs, expression.path)
    if isinstance(expression, Comprehension):
        # A result can contain aliases to members or captured nodes.
        return False
    if isinstance(expression, Application):
        aliases = operation_spec(expression.name).aliases
        if aliases == 'receiver':
            return expression_mutability(expression.operands[0], inputs)
        if aliases == 'all':
            return all(expression_mutability(item, inputs) is True for item in expression.operands)
        return True
    if isinstance(
        expression,
        (
            BinaryOperation,
            BooleanOperation,
            Comparison,
            ComparisonChain,
            Conditional,
            FormatValue,
            Literal,
            MemberAccess,
            MemberCall,
            NotOperation,
            UnaryOperation,
        ),
    ):
        return True
    assert_never(expression)


def check_write_permissions(
    ports: PortNamespace,
    given: BindingMutability,
    path: str,
    *,
    values: Mapping[str, object] | None = None,
) -> None:
    """Reject a read-only binding at a writable input."""
    for name, port in ports.items():
        mutability = select_mutability(given, name)
        label = f'{path}.{name}'
        if isinstance(port, PortNamespace):
            if values is None:
                check_write_permissions(port, mutability, label)
            elif isinstance(value := values.get(name), Mapping):
                check_write_permissions(port, mutability, label, values=value)
        elif isinstance(port, InputPort) and port.mutable and mutability is False:
            if values is not None and values.get(name) is None:
                continue
            msg = f'cannot wire a read-only binding to mutable input `{label}`; opt in with PortField(mutable=True).'
            if values is not None:
                raise GraphRuntimeError(msg)
            raise GraphTypeCheckError(msg)


def process_output_mutability(task: TaskCall) -> bool:
    """Calculation outputs are fresh sources; workflow outputs are references."""
    return issubclass(task.spec.process_class._node_class, CalculationNode)


def _merge(left: BindingMutability, right: BindingMutability) -> BindingMutability:
    """Keep only permissions shared by both paths; defer disagreements to dispatch."""
    if isinstance(left, dict) or isinstance(right, dict):
        keys = (left.keys() if isinstance(left, dict) else set()) | (right.keys() if isinstance(right, dict) else set())
        left_default = left.get('', True) if isinstance(left, dict) else left
        right_default = right.get('', True) if isinstance(right, dict) else right
        return {
            '': _merge(left_default, right_default),
            **{key: _merge(select_mutability(left, key), select_mutability(right, key)) for key in keys - {''}},
        }
    return left if left == right else None


class _StaticBindings:
    """Validate known permissions and predict what a graph returns."""

    def __init__(self, graph: GraphIR, given: BindingMutability) -> None:
        self.graph = graph
        self.given = given
        self.results: dict[str, BindingMutability] = {}

    def outputs(self) -> BindingMutability:
        """Check all graph steps, even those not used in the return."""
        for task in self.graph.tasks:
            self.step_output_mutability(task.name)
        return output_mutability(
            self.graph.outputs,
            lambda end: select_mutability(
                self.given if end.task is None else self.step_output_mutability(end.task), end.port
            ),
        )

    def step_output_mutability(self, name: str) -> BindingMutability:
        """Return the write permissions for a step's outputs."""
        if name not in self.results:
            task = self.graph.task(name)
            self.results[name] = self._step_outputs(
                task, wired_input_mutability(self.graph, task, self.given, self.step_output_mutability)
            )
        return self.results[name]

    def _step_outputs(self, task: GraphStep, inputs: dict[str, BindingMutability]) -> BindingMutability:
        if isinstance(task, (TaskCall, GraphCall)):
            for ports in task.input_ports():
                check_write_permissions(ports, inputs, task.name)
        if isinstance(task, TaskCall):
            return process_output_mutability(task)
        if isinstance(task, InlineExpression):
            return {'result': expression_mutability(task.expression, inputs)}
        if isinstance(task, GraphCall):
            return _StaticBindings(task.body, declared_input_mutability(task.body.build_input_namespace())).outputs()
        if isinstance(task, BranchControl):
            return _merge(*(_StaticBindings(arm, inputs).outputs() for arm in task.branches))
        if isinstance(task, LoopControl):
            # Future iterations may carry different bindings. Check the first
            # iteration now and let the scheduler check subsequent ones.
            _StaticBindings(task.body, inputs).outputs()
            return None
        msg = f'unhandled graph step: {task!r}'
        raise AssertionError(msg)


def validate_binding_mutability(graph: GraphIR, boundary: PortNamespace) -> None:
    """Validate known permissions after graph structure and cycles have been checked."""
    given = declared_input_mutability(boundary) if graph.identifier is not None else None
    _StaticBindings(graph, given).outputs()
