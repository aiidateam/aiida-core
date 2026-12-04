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
    Endpoint,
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
)
from aiida.engine.processes.ports import PortNamespace, _infer_node_types
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.ir import Dependency, GraphIR, GraphStep


def validate_graph(graph: GraphIR) -> None:
    """Check names, inputs, dependencies, regions, outputs, and acyclicity."""
    if len(set(graph.step_names)) != len(graph.step_names):
        duplicates = sorted({name for name in graph.step_names if graph.step_names.count(name) > 1})
        msg = f'step names must be unique; duplicated: {", ".join(duplicates)}.'
        raise GraphTypeCheckError(msg)
    boundary = graph.build_input_namespace()
    for edge in graph.dependencies:
        if edge.source is Source.GRAPH_INPUT:
            _validate_graph_input(graph, boundary, edge)
        else:
            _validate_edge(graph, edge)
    for step in graph.steps:
        if isinstance(step, ProcessCall):
            try:
                step.input_ports()
                step.output_ports()
            except GraphTypeCheckError as exception:
                msg = f'step `{step.name}` declares ports the spec cannot represent.'
                raise GraphTypeCheckError(msg) from exception
        if isinstance(step, BranchControl):
            _validate_predicate(graph, boundary, step)
        _validate_region(step)
    _validate_outputs(graph)
    _validate_acyclic(graph)
    validate_binding_mutability(graph, boundary)


def _step_at(graph: GraphIR, name: str, context: str) -> GraphStep:
    """Return the named step, raising a diagnostic for dangling references."""
    try:
        return graph.step(name)
    except KeyError as exception:
        msg = f'{context} refers to unknown step `{name}`.'
        raise GraphTypeCheckError(msg) from exception


def _validate_graph_input(graph: GraphIR, boundary: PortNamespace, edge: Dependency) -> None:
    """Check that a graph input connects to a known step input of compatible type."""
    name, path = edge.source_port, edge.target_port
    step = _step_at(graph, edge.target, f'input `{name}`')
    origin = _port_at(boundary, name)
    if origin is None:
        msg = f'input `{name}` refers to unknown graph input.'
        raise GraphTypeCheckError(msg)
    ports = _input_ports_at(step, path)
    declarations = input_declarations_at(step, path)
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
    source = _step_at(graph, edge.source, 'dependency')
    target = _step_at(graph, edge.target, 'dependency')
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
    """Check both boundary declarations and native value types."""
    origin = output_binding_at(source, source_path)
    if origin is None:
        msg = f'dependency refers to unknown output `{source.name}.{source_path}`.'
        raise GraphTypeCheckError(msg)
    context = f'dependency `{source.name}` to `{target.name}`'
    if isinstance(target, ProcessCall):
        ports = _input_ports_at(target, target_path)
        # A dynamic namespace accepts undeclared fields; the engine validates those inputs
        # at launch, so a static declaration check has nothing to add on this edge.
        if any(isinstance(port, PortNamespace) and port.dynamic for port in ports):
            return
        declarations = tuple(_declaration_from_port(port) for port in ports)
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
            across_boundary=True,
        )


def _validate_region(step: GraphStep) -> None:
    """Check that control-flow bodies agree on their condition and outputs."""
    if isinstance(step, BranchControl):
        if step.body.outputs.keys() != step.otherwise.outputs.keys():
            msg = (
                f'both branches of `{step.name}` must return the same outputs; '
                'convert outputs to a shared type in a task instead.'
            )
            raise GraphTypeCheckError(msg)
        first, second = (branch.output_declaration for branch in step.branches)
        context = f'branch `{step.name}`'
        _check_value_types(first, second, context, across_boundary=True, region=True)
        _check_value_types(second, first, context, across_boundary=True, region=True)
    if isinstance(step, LoopControl) and type(step.max_iterations) is not int:
        msg = f'loop `{step.name}` needs an integer `max_iterations`.'
        raise GraphTypeCheckError(msg)
    if isinstance(step, LoopControl) and (
        step.condition_port not in step.body.outputs
        or step.condition_port not in step.body.input_names
        or step.max_iterations < 1
    ):
        msg = (
            f'loop `{step.name}` must take its condition as state and return it updated, '
            'allowing at least one iteration.'
        )
        raise GraphTypeCheckError(msg)
    if isinstance(step, LoopControl):
        for name, output in step.output_declaration.fields:
            initial = declaration_at(step.body.input_declaration, name, use_input_defaults=True)
            if initial is None:
                msg = f'loop `{step.name}` output `{name}` has no initial binding.'
                raise GraphTypeCheckError(msg)
            context = f'loop `{step.name}` state `{name}`'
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
    if tree.step is None:
        origin = declaration_at(graph.input_declaration, tree.port)
        across_boundary = True
    else:
        step = graph.step(tree.step)
        origin = output_binding_at(step, tree.port)
        across_boundary = True
    assert isinstance(origin, (LeafPortDeclaration, LeafType))
    _check_value_types(origin, target, context, across_boundary=across_boundary)


def _validate_acyclic(graph: GraphIR) -> None:
    """Check that the dependencies order every step."""
    remaining = {name: graph.predecessors(name) for name in graph.step_names}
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


def _validate_predicate(graph: GraphIR, boundary: PortNamespace, step: BranchControl) -> None:
    """Check that a branch predicate reads an existing value."""
    predicate = step.predicate
    if not isinstance(predicate, Endpoint):
        return
    if predicate.step is None:
        if _port_at(boundary, predicate.port) is None:
            msg = f'branch `{step.name}` predicate refers to unknown graph input `{predicate.port}`.'
            raise GraphTypeCheckError(msg)
        return
    source = _step_at(graph, predicate.step, f'branch `{step.name}` predicate')
    origin = output_binding_at(source, predicate.port)
    if not isinstance(origin, (LeafPortDeclaration, LeafType)):
        msg = f'branch `{step.name}` predicate refers to unknown output `{source.name}.{predicate.port}`.'
        raise GraphTypeCheckError(msg)


def _type_names(kinds: tuple[type, ...]) -> str:
    """Return the class names of alternative types, as a user reads them in an annotation."""
    return ' or '.join(f'`{kind.__name__}`' for kind in kinds)


def _stored_types(port: t.Any) -> tuple[type, ...]:
    """Return the stored types a port accepts, without nullability."""
    kinds = port.valid_type or ()
    kinds = (kinds,) if isinstance(kinds, type) else kinds
    return tuple(kind for declared in kinds if declared is not type(None) for kind in _infer_node_types(declared))
