###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file      #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Check static graph declarations before scheduling."""

from __future__ import annotations

import typing as t

from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.processes.graphs.bindings import validate_binding_mutability
from aiida.engine.processes.graphs.inputs import _declaration_from_port
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    LoopControl,
    OutputTree,
    ProcessCall,
    _input_ports_at,
    _port_at,
    input_declarations_at,
)
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    PortDeclaration,
    PortNamespaceDeclaration,
    declaration_at,
)
from aiida.engine.processes.ports import PortNamespace, _infer_node_types
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.ir import Dependency, GraphIR, GraphStep, Route


def validate_graph(graph: GraphIR) -> None:
    """Check names, inputs, dependencies, regions, outputs, and acyclicity."""
    if len(set(graph.task_names)) != len(graph.task_names):
        duplicates = sorted({name for name in graph.task_names if graph.task_names.count(name) > 1})
        msg = f'task names must be unique; duplicated: {", ".join(duplicates)}.'
        raise GraphTypeCheckError(msg)
    boundary = graph.build_input_namespace()
    _validate_inputs(graph, boundary)
    _validate_dependencies(graph)
    for task in graph.steps:
        if isinstance(task, ProcessCall):
            try:
                task.input_ports()
                task.output_ports()
            except GraphTypeCheckError as exception:
                msg = f'task `{task.name}` declares ports the spec cannot represent.'
                raise GraphTypeCheckError(msg) from exception
        _validate_region(task)
    _validate_outputs(graph)
    _validate_acyclic(graph)
    validate_binding_mutability(graph, boundary)


def _validate_inputs(graph: GraphIR, boundary: PortNamespace) -> None:
    """Check that routed graph inputs name known task inputs of compatible types."""
    for name, targets in graph.inputs.items():
        for route in targets:
            _validate_routed_input(graph, boundary, name, route)


def _task_at(graph: GraphIR, name: str, context: str) -> GraphStep:
    """Return the named task, raising a diagnostic for dangling references."""
    try:
        return graph.task(name)
    except KeyError as exception:
        msg = f'{context} refers to unknown task `{name}`.'
        raise GraphTypeCheckError(msg) from exception


def _validate_routed_input(graph: GraphIR, boundary: PortNamespace, name: str, route: Route) -> None:
    """Check that one routed graph input names a known task input of compatible type."""
    task = _task_at(graph, route.task, f'input `{name}`')
    origin = _port_at(boundary, name)
    if origin is None:
        msg = f'input `{name}` refers to unknown graph input.'
        raise GraphTypeCheckError(msg)
    if _accepts_condition(task, route.port):
        return
    ports = _input_ports_at(task, route.port)
    shapes = input_declarations_at(task, route.port)
    if not ports and not shapes:
        msg = f'input `{name}` refers to unknown input `{route.task}.{route.port}`.'
        raise GraphTypeCheckError(msg)
    for target in ports:
        _check_types(origin, target, f'graph input `{name}`')
    for shape in shapes:
        _check_value_types(_declaration_from_port(origin), shape, f'graph input `{name}`')


def _validate_dependencies(graph: GraphIR) -> None:
    """Check that dependencies connect known outputs to compatible inputs."""
    for edge in graph.dependencies:
        _validate_edge(graph, edge)


def _validate_edge(graph: GraphIR, edge: Dependency) -> None:
    """Check that one dependency connects a known output to compatible inputs."""
    source = _task_at(graph, edge.source, 'dependency')
    target = _task_at(graph, edge.target, 'dependency')
    if isinstance(source, ProcessCall) and isinstance(target, ProcessCall):
        origin = _port_at(source.output_ports(), edge.source_port)
        if origin is None:
            msg = f'dependency refers to unknown output `{edge.source}.{edge.source_port}`.'
            raise GraphTypeCheckError(msg)
        ports = _input_ports_at(target, edge.target_port)
        if not ports:
            msg = f'dependency refers to unknown input `{edge.target}.{edge.target_port}`.'
            raise GraphTypeCheckError(msg)
        for port in ports:
            _check_types(origin, port, f'dependency `{source.name}` to `{target.name}`')
        return
    _validate_binding_edge(source, target, edge.source_port, edge.target_port)


def _validate_binding_edge(source: GraphStep, target: GraphStep, source_path: str, target_path: str) -> None:
    """Check region and evaluation wiring against shapes, not process port objects."""
    origin = declaration_at(source.output_declaration, source_path)
    if origin is None or (isinstance(origin, PortNamespaceDeclaration) and _accepts_condition(target, target_path)):
        msg = f'dependency refers to unknown output `{source.name}.{source_path}`.'
        raise GraphTypeCheckError(msg)
    context = f'dependency `{source.name}` to `{target.name}`'
    if _accepts_condition(target, target_path):
        return
    shapes = input_declarations_at(target, target_path)
    if isinstance(target, ProcessCall):
        ports = _input_ports_at(target, target_path)
        # A dynamic namespace accepts undeclared fields; the engine validates those inputs
        # at launch, so a static declaration check has nothing to add on this edge.
        if any(isinstance(port, PortNamespace) and port.dynamic for port in ports):
            return
        shapes = tuple(_declaration_from_port(port) for port in ports)
    if not shapes:
        msg = f'dependency refers to unknown input `{target.name}.{target_path}`.'
        raise GraphTypeCheckError(msg)
    for shape in shapes:
        _check_value_types(origin, shape, context)


def _validate_region(task: GraphStep) -> None:
    """Check that control-flow bodies agree on their condition and outputs."""
    if isinstance(task, BranchControl):
        if task.condition_port in task.body.inputs or task.condition_port in task.otherwise.inputs:
            msg = f'branch `{task.name}` condition conflicts with a body input.'
            raise GraphTypeCheckError(msg)
        if task.body.outputs.keys() != task.otherwise.outputs.keys():
            msg = (
                f'both branches of `{task.name}` must return the same outputs; '
                'convert outputs to a shared type in a task instead.'
            )
            raise GraphTypeCheckError(msg)
        first, second = (branch.output_declaration for branch in task.branches)
        context = f'branch `{task.name}`'
        _check_value_types(first, second, context)
        _check_value_types(second, first, context)
    if isinstance(task, LoopControl) and type(task.max_iterations) is not int:
        msg = f'loop `{task.name}` needs an integer `max_iterations`.'
        raise GraphTypeCheckError(msg)
    if isinstance(task, LoopControl) and (
        task.condition_port not in task.body.outputs
        or task.condition_port not in task.body.inputs
        or task.max_iterations < 1
    ):
        msg = (
            f'loop `{task.name}` must take its condition as state and return it updated, '
            'allowing at least one iteration.'
        )
        raise GraphTypeCheckError(msg)


def _validate_outputs(graph: GraphIR) -> None:
    """Check that each graph output matches its source binding."""
    for name, target in graph.output_declaration.fields:
        _validate_output_tree(graph, graph.outputs[name], target, f'graph output `{name}`')


def _validate_output_tree(graph: GraphIR, tree: OutputTree, target: PortDeclaration, context: str) -> None:
    if isinstance(tree, dict):
        assert isinstance(target, PortNamespaceDeclaration)
        for name, child in target.fields:
            _validate_output_tree(graph, tree[name], child, f'{context}.{name}')
        return
    if tree.task is None:
        scope = graph.input_declaration
    else:
        step = graph.task(tree.task)
        scope = step.output_declaration
    origin = declaration_at(scope, tree.port)
    assert isinstance(origin, LeafPortDeclaration)
    _check_value_types(origin, target, context)


def _validate_acyclic(graph: GraphIR) -> None:
    """Check that the dependencies order every task."""
    remaining = {name: graph.predecessors(name) for name in graph.task_names}
    while remaining:
        free = [name for name, waiting in remaining.items() if not waiting & remaining.keys()]
        if not free:
            msg = f'the dependencies contain a cycle between {sorted(remaining)}.'
            raise GraphTypeCheckError(msg)
        for name in free:
            del remaining[name]


def _check_value_types(
    source: PortDeclaration,
    target: PortDeclaration,
    context: str,
) -> None:
    """Compare native alternatives before considering a port's node conversion."""
    if isinstance(source, PortNamespaceDeclaration) or isinstance(target, PortNamespaceDeclaration):
        if not isinstance(source, PortNamespaceDeclaration) or not isinstance(target, PortNamespaceDeclaration):
            msg = f'{context} has incompatible value and namespace shapes.'
            raise GraphTypeCheckError(msg)
        children = dict(source.fields)
        for name, child in target.fields:
            if name in children:
                _check_value_types(children.pop(name), child, context)
            elif child.required:
                msg = f'{context} is missing required field `{name}`.'
                raise GraphTypeCheckError(msg)
        if children:
            msg = f'{context} has unexpected fields {sorted(children)}.'
            raise GraphTypeCheckError(msg)
        return
    if source.types is None or target.types is None or Data in source.types:
        return
    for kind in source.types:
        if kind is type(None):
            continue
        if any(issubclass(kind, accepted) for accepted in target.types):
            continue
        if any(
            issubclass(produced, accepted)
            for produced in _infer_node_types(kind)
            for declared in target.types
            for accepted in _infer_node_types(declared)
        ):
            continue
        msg = f'{context} has incompatible types: {_type_names(source.types)} cannot feed {_type_names(target.types)}.'
        raise GraphTypeCheckError(msg)


def _check_types(source: t.Any, target: t.Any, context: str) -> None:
    """Check that a produced value fits the accepting port, descending into namespaces."""
    if isinstance(source, PortNamespace) or isinstance(target, PortNamespace):
        if not isinstance(source, PortNamespace) or not isinstance(target, PortNamespace):
            msg = f'{context} has incompatible value and namespace shapes.'
            raise GraphTypeCheckError(msg)
        _check_namespaces(source, target, context)
        return

    produced, accepted = _stored_types(source), _stored_types(target)
    if (
        produced
        and accepted
        and Data not in produced
        and not all(any(issubclass(kind, expected) for expected in accepted) for kind in produced)
    ):
        msg = f'{context} has incompatible types: {_type_names(produced)} cannot feed {_type_names(accepted)}.'
        raise GraphTypeCheckError(msg)


def _check_namespaces(source: PortNamespace, target: PortNamespace, context: str) -> None:
    """Check that shared fields agree, required fields exist, and a static target declares every field."""
    for name, child in target.items():
        if name in source:
            _check_types(source[name], child, context)
        elif child.required:
            msg = f'{context} is missing required field `{name}`.'
            raise GraphTypeCheckError(msg)
    if target.dynamic:
        return
    for name in source:
        if name not in target:
            msg = f'{context} has unexpected field `{name}`.'
            raise GraphTypeCheckError(msg)


def _accepts_condition(task: GraphStep, port: str) -> bool:
    """Return whether a branch wires its synthetic condition outside declared inputs.

    Graph-input-wired conditions bypass lowering-time type checks (the input's declared
    type is trusted); the runtime `_holds` check still rejects non-`bool`/`Bool` values loudly.
    """
    return isinstance(task, BranchControl) and port == task.condition_port


def _type_names(kinds: tuple[type, ...]) -> str:
    """Return the class names of alternative types, as a user reads them in an annotation."""
    return ' or '.join(f'`{kind.__name__}`' for kind in kinds)


def _stored_types(port: t.Any) -> tuple[type, ...]:
    """Return the stored types a port accepts, without nullability."""
    kinds = port.valid_type or ()
    kinds = (kinds,) if isinstance(kinds, type) else kinds
    return tuple(kind for declared in kinds if declared is not type(None) for kind in _infer_node_types(declared))
