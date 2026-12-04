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
    ExprStep,
    LoopControl,
    OutputTree,
    ProcessCall,
    Source,
    _input_ports_at,
    _port_at,
    input_declarations_at,
    output_binding_at,
)
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    ValueType,
    declaration_at,
    input_guarantees_value,
    value_type_at,
)
from aiida.engine.processes.ports import PortNamespace, _infer_node_types
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.ir import Dependency, GraphIR, GraphStep


def validate_graph(graph: GraphIR) -> None:
    """Check names, inputs, dependencies, regions, outputs, and acyclicity."""
    if len(set(graph.task_names)) != len(graph.task_names):
        duplicates = sorted({name for name in graph.task_names if graph.task_names.count(name) > 1})
        msg = f'task names must be unique; duplicated: {", ".join(duplicates)}.'
        raise GraphTypeCheckError(msg)
    boundary = graph.build_input_namespace()
    for edge in graph.dependencies:
        if edge.source is Source.GRAPH_INPUT:
            _validate_graph_input(graph, boundary, edge)
        else:
            _validate_edge(graph, edge)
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


def _task_at(graph: GraphIR, name: str, context: str) -> GraphStep:
    """Return the named task, raising a diagnostic for dangling references."""
    try:
        return graph.task(name)
    except KeyError as exception:
        msg = f'{context} refers to unknown task `{name}`.'
        raise GraphTypeCheckError(msg) from exception


def _validate_graph_input(graph: GraphIR, boundary: PortNamespace, edge: Dependency) -> None:
    """Check that a graph input connects to a known step input of compatible type."""
    name, path = edge.source_port, edge.target_port
    task = _task_at(graph, edge.target, f'input `{name}`')
    origin = _port_at(boundary, name)
    if origin is None:
        msg = f'input `{name}` refers to unknown graph input.'
        raise GraphTypeCheckError(msg)
    if _accepts_condition(task, path):
        return
    if isinstance(task, ExprStep):
        source = declaration_at(graph.input_declaration, name, use_input_defaults=True)
        assert source is not None
        _check_value_types(source, _expression_input(task, path), f'graph input `{name}`', across_boundary=True)
        return
    ports = _input_ports_at(task, path)
    declarations = input_declarations_at(task, path)
    if not ports and not declarations:
        msg = f'input `{name}` refers to unknown input `{edge.target}.{path}`.'
        raise GraphTypeCheckError(msg)
    for target in ports:
        _check_types(origin, target, f'graph input `{name}`')
    for declaration in declarations:
        _check_value_types(_declaration_from_port(origin), declaration, f'graph input `{name}`', across_boundary=True)


def _validate_edge(graph: GraphIR, edge: Dependency) -> None:
    """Check that one dependency connects a known output to compatible inputs."""
    assert isinstance(edge.source, str)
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


def _expression_input(step: ExprStep, path: str) -> ValueType:
    if not path or (value_type := value_type_at(step.input_type, path)) is None:
        msg = f'dependency refers to unknown input `{step.name}.{path}`.'
        raise GraphTypeCheckError(msg)
    return value_type


def _validate_binding_edge(source: GraphStep, target: GraphStep, source_path: str, target_path: str) -> None:
    """Check both boundary declarations and native value types."""
    origin = output_binding_at(source, source_path)
    if origin is None or (
        isinstance(origin, (PortNamespaceDeclaration, NamespaceType)) and _accepts_condition(target, target_path)
    ):
        msg = f'dependency refers to unknown output `{source.name}.{source_path}`.'
        raise GraphTypeCheckError(msg)
    context = f'dependency `{source.name}` to `{target.name}`'
    if isinstance(source, ExprStep) or isinstance(target, ExprStep):
        context = f'dependency `{source.name}.{source_path}` to `{target.name}.{target_path}`'
    if _accepts_condition(target, target_path):
        assert isinstance(target, BranchControl)
        if target.condition_test == 'truthy' and isinstance(source, ExprStep):
            _check_value_types(origin, LeafType(types=(bool,)), context, across_boundary=False)
        return
    declarations: tuple[PortDeclaration | ValueType, ...]
    if isinstance(target, ExprStep):
        declarations = (_expression_input(target, target_path),)
    elif isinstance(target, ProcessCall):
        declarations = tuple(_declaration_from_port(port) for port in _input_ports_at(target, target_path))
    else:
        declarations = input_declarations_at(target, target_path)
    if not declarations:
        msg = f'dependency refers to unknown input `{target.name}.{target_path}`.'
        raise GraphTypeCheckError(msg)
    for declaration in declarations:
        _check_value_types(
            origin,
            declaration,
            context,
            across_boundary=not isinstance(source, ExprStep) or not isinstance(target, ExprStep),
        )


def _validate_region(task: GraphStep) -> None:
    """Check that control-flow bodies agree on their condition and outputs."""
    if isinstance(task, BranchControl):
        if task.condition_port in task.body.input_names or task.condition_port in task.otherwise.input_names:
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
        _check_value_types(first, second, context, across_boundary=True, region=True)
        _check_value_types(second, first, context, across_boundary=True, region=True)
    if isinstance(task, LoopControl) and type(task.max_iterations) is not int:
        msg = f'loop `{task.name}` needs an integer `max_iterations`.'
        raise GraphTypeCheckError(msg)
    if isinstance(task, LoopControl) and (
        task.condition_port not in task.body.outputs
        or task.condition_port not in task.body.input_names
        or task.max_iterations < 1
    ):
        msg = (
            f'loop `{task.name}` must take its condition as state and return it updated, '
            'allowing at least one iteration.'
        )
        raise GraphTypeCheckError(msg)
    if isinstance(task, LoopControl):
        for name, output in task.output_declaration.fields:
            initial = declaration_at(task.body.input_declaration, name, use_input_defaults=True)
            if initial is None:
                msg = f'loop `{task.name}` output `{name}` has no initial binding.'
                raise GraphTypeCheckError(msg)
            context = f'loop `{task.name}` state `{name}`'
            _check_value_types(initial, output, context, across_boundary=True, region=True)
            _check_value_types(output, initial, context, across_boundary=True, region=True)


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
    origin: PortDeclaration | ValueType | None
    if tree.task is None:
        origin = declaration_at(graph.input_declaration, tree.port)
        across_boundary = True
    else:
        step = graph.task(tree.task)
        origin = output_binding_at(step, tree.port)
        across_boundary = not isinstance(step, ExprStep)
    assert isinstance(origin, (LeafPortDeclaration, LeafType))
    _check_value_types(origin, target, context, across_boundary=across_boundary)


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
    source: PortDeclaration | ValueType,
    target: PortDeclaration | ValueType,
    context: str,
    *,
    across_boundary: bool,
    region: bool = False,
) -> None:
    """Compare wire types; a region must preserve the same contract on every path."""
    if (
        isinstance(target, (LeafType, NamespaceType))
        and isinstance(source, (LeafPortDeclaration, PortNamespaceDeclaration))
        and not input_guarantees_value(source)
    ):
        msg = f'{context} may supply no value to an expression input.'
        raise GraphTypeCheckError(msg)
    if isinstance(source, (PortNamespaceDeclaration, NamespaceType)) or isinstance(
        target, (PortNamespaceDeclaration, NamespaceType)
    ):
        if not isinstance(source, (PortNamespaceDeclaration, NamespaceType)) or not isinstance(
            target, (PortNamespaceDeclaration, NamespaceType)
        ):
            msg = f'{context} has incompatible value and namespace declarations.'
            raise GraphTypeCheckError(msg)
        children = dict(source.fields)
        for name, child in target.fields:
            if name in children:
                _check_value_types(children.pop(name), child, context, across_boundary=across_boundary, region=region)
            elif isinstance(child, (LeafType, NamespaceType)) or child.required:
                msg = f'{context} is missing required field `{name}`.'
                raise GraphTypeCheckError(msg)
        if children:
            msg = f'{context} has unexpected fields {sorted(children)}.'
            raise GraphTypeCheckError(msg)
        return
    if region and target.element is not None:
        if source.element is None:
            msg = f'{context} has incompatible collection member contracts.'
            raise GraphTypeCheckError(msg)
        _check_value_types(source.element, target.element, f'{context} members', across_boundary=False, region=True)
    if target.types is None:
        return
    if source.types is None:
        if not region:
            return
        msg = f'{context} has incompatible types: an undeclared type cannot feed {_type_names(target.types)}.'
        raise GraphTypeCheckError(msg)
    if across_boundary and Data in source.types and not region:
        return
    for kind in source.types:
        if (
            kind is type(None)
            and isinstance(target, LeafPortDeclaration)
            and (not target.required or (across_boundary and isinstance(source, LeafPortDeclaration)))
        ):
            continue
        if region and not across_boundary and not issubclass(kind, Data):
            # Collection members are not converted; in particular bool is not int here.
            if kind in target.types:
                continue
        elif any(issubclass(kind, accepted) for accepted in target.types):
            continue
        if across_boundary and any(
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
            msg = f'{context} has incompatible value and namespace declarations.'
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
    """Return whether the port is the branch's synthetic condition input.

    Conditions supplied by graph inputs bypass lowering-time type checks because the input's
    declared type is trusted. The runtime `_holds` check still rejects non-`bool`/`Bool` values.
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
