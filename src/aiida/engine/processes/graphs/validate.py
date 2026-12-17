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
from collections import Counter

from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.processes.graphs.inputs import _drops_none_value
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    ExprStep,
    HelperCall,
    LoopControl,
    MapCall,
    OrderDependency,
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
    required_declaration,
    stored_declaration,
    value_type_at,
)
from aiida.engine.processes.ports import PortNamespace, _infer_node_types
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.ir import Dependency, GraphIR, GraphStep, StepId


def validate_graph(graph: GraphIR) -> None:
    """Check names, inputs, dependencies, regions, outputs, and acyclicity."""
    if len({step.id for step in graph.steps}) != len(graph.steps):
        msg = 'graph step IDs must be unique within a graph body.'
        raise GraphTypeCheckError(msg)
    call_labels = Counter(step.name for step in graph.steps if not isinstance(step, ExprStep))
    if duplicates := sorted(name for name, count in call_labels.items() if count > 1):
        msg = f'provenance call-link labels must be unique; duplicated: {", ".join(duplicates)}.'
        raise GraphTypeCheckError(msg)
    boundary = graph.build_input_namespace()
    for edge in graph.dependencies:
        if isinstance(edge, OrderDependency):
            _step_at(graph, edge.source, 'ordering dependency')
            _step_at(graph, edge.target, 'ordering dependency')
        elif edge.source is Source.GRAPH_INPUT:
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
        if isinstance(step, LoopControl):
            _validate_loop(graph, step)
    _validate_outputs(graph, graph.region_output_declaration)
    _validate_acyclic(graph)


def _step_at(graph: GraphIR, name: StepId, context: str) -> GraphStep:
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
    if isinstance(step, ExprStep):
        source = declaration_at(graph.input_declaration, name, use_input_defaults=True)
        assert source is not None
        _check_value_types(source, _expression_input(step, path), f'graph input `{name}`', allow_orm_conversion=True)
        return
    ports = _input_ports_at(step, path)
    declarations = input_declarations_at(step, path)
    if not ports and not declarations:
        msg = f'input `{name}` refers to unknown input `{step.name}.{path}`.'
        raise GraphTypeCheckError(msg)
    context = f'graph input `{name}`'
    if isinstance(step, MapCall):
        context = f'{context} to {_map_input(step)}'
    for target in ports:
        _check_types(origin, target, context)
    for declaration in declarations:
        source = declaration_at(graph.input_declaration, name, use_input_defaults=True)
        assert source is not None
        _check_value_types(source, declaration, context, allow_orm_conversion=True)


def _validate_edge(graph: GraphIR, edge: Dependency) -> None:
    """Check that one dependency connects a known output to compatible inputs."""
    assert edge.source is not Source.GRAPH_INPUT
    source = _step_at(graph, edge.source, 'dependency')
    target = _step_at(graph, edge.target, 'dependency')
    if isinstance(source, ProcessCall) and isinstance(target, ProcessCall):
        origin = _port_at(source.output_ports(), edge.source_port)
        if origin is None:
            msg = f'dependency refers to unknown output `{source.name}.{edge.source_port}`.'
            raise GraphTypeCheckError(msg)
        ports = _input_ports_at(target, edge.target_port)
        if not ports:
            msg = f'dependency refers to unknown input `{target.name}.{edge.target_port}`.'
            raise GraphTypeCheckError(msg)
        for port in ports:
            _check_types(origin, port, f'dependency `{source.name}` to `{target.name}`')
    _validate_binding_edge(source, target, edge.source_port, edge.target_port)


def _expression_input(step: ExprStep, path: str) -> ValueType:
    if not path or (value_type := value_type_at(step.input_type, path)) is None:
        msg = f'dependency refers to unknown input `{step.name}.{path}`.'
        raise GraphTypeCheckError(msg)
    return value_type


def _validate_binding_edge(source: GraphStep, target: GraphStep, source_path: str, target_path: str) -> None:
    """Check both boundary declarations and native value types."""
    origin = output_binding_at(source, source_path)
    if origin is None:
        msg = f'dependency refers to unknown output `{source.name}.{source_path}`.'
        raise GraphTypeCheckError(msg)
    context = f'dependency `{source.name}` to `{target.name}`'
    if isinstance(source, ExprStep) or isinstance(target, ExprStep):
        context = f'dependency `{source.name}.{source_path}` to `{target.name}.{target_path}`'
    elif isinstance(target, MapCall):
        context = f'dependency `{source.name}` to {_map_input(target)}'
    if isinstance(target, ProcessCall) and any(
        isinstance(port, PortNamespace) and port.dynamic for port in _input_ports_at(target, target_path)
    ):
        # A dynamic namespace accepts undeclared fields; the engine validates those inputs at launch.
        return
    declarations: tuple[PortDeclaration | ValueType, ...]
    if isinstance(target, ExprStep):
        declarations = (_expression_input(target, target_path),)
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
            allow_orm_conversion=not isinstance(source, ExprStep) or not isinstance(target, ExprStep),
        )


def _map_input(step: MapCall) -> str:
    """Return how errors name the mapped callable input that receives each member of a map collection."""
    return f'map `{step.name}` input `{step.item_input_name}`'


def _validate_loop(graph: GraphIR, step: LoopControl) -> None:
    """Check the types on entry, feedback, and exit without treating them as equal."""
    if type(step.max_iterations) is not int:
        msg = f'loop `{step.name}` needs an integer `max_iterations`.'
        raise GraphTypeCheckError(msg)
    if (
        step.condition_port not in step.body.outputs
        or step.condition_port not in step.body.input_names
        or step.max_iterations < 1
    ):
        msg = (
            f'loop `{step.name}` must take its condition as state and return it updated, '
            'allowing at least one iteration.'
        )
        raise GraphTypeCheckError(msg)
    _check_value_types(
        step.output_declaration.select(step.condition_port),
        LeafType(types=(bool, Bool)),
        f'loop `{step.name}` condition',
        allow_orm_conversion=False,
    )
    incoming = {edge.target_port: edge for edge in graph.incoming(step.id)}
    feedback = step.body.region_output_declaration
    for name, _ in step.output_declaration.fields:
        edge = incoming.get(name)
        header = declaration_at(step.body.input_declaration, name, use_input_defaults=True)
        if edge is None or header is None:
            msg = f'loop `{step.name}` output `{name}` has no initial binding.'
            raise GraphTypeCheckError(msg)
        context: str = f'loop `{step.name}` state `{name}`'
        _validate_loop_entry(graph, edge, step.initial_state.select(name), context)
        _check_value_types(
            feedback.select(name),
            header,
            context,
            allow_orm_conversion=True,
            require_static_port_type_compatibility=True,
        )


def _validate_loop_entry(graph: GraphIR, edge: Dependency, initial: PortDeclaration, context: str) -> None:
    """Check that the binding entering a loop feeds its declared initial state.

    A root graph declares its inputs as native values while its loops carry the stored input nodes; a region declares
    the contract it captured. A graph input may therefore also enter as its stored projection, but a stored capture
    never enters as a native value.
    """
    origin: PortDeclaration
    if edge.source is Source.GRAPH_INPUT:
        declaration = declaration_at(graph.input_declaration, edge.source_port)
        assert declaration is not None
        origin = declaration
    else:
        binding = output_binding_at(graph.step(edge.source), edge.source_port)
        assert binding is not None
        origin = required_declaration(binding) if isinstance(binding, (LeafType, NamespaceType)) else binding
    try:
        _check_value_types(
            origin, initial, context, allow_orm_conversion=False, require_static_port_type_compatibility=True
        )
    except GraphTypeCheckError:
        stored: PortDeclaration = stored_declaration(origin)
        if edge.source is not Source.GRAPH_INPUT or stored == origin:
            raise
        _check_value_types(
            stored, initial, context, allow_orm_conversion=False, require_static_port_type_compatibility=True
        )


def validate_process_boundary(graph: GraphIR) -> None:
    """Check serialized root inputs and node-backed outputs at a process boundary."""
    _validate_outputs(graph, graph.output_declaration)
    for step in graph.steps:
        if not isinstance(step, LoopControl):
            continue
        incoming = {edge.target_port: edge for edge in graph.incoming(step.id)}
        for name, initial in step.initial_state.fields:
            edge = incoming[name]
            if edge.source is not Source.GRAPH_INPUT:
                continue
            declaration = declaration_at(graph.input_declaration, edge.source_port)
            assert declaration is not None
            _check_value_types(
                stored_declaration(declaration),
                initial,
                f'loop `{step.name}` state `{name}`',
                allow_orm_conversion=False,
                require_static_port_type_compatibility=True,
            )


def _validate_outputs(graph: GraphIR, declaration: PortNamespaceDeclaration) -> None:
    """Check that each output matches its source binding."""
    for name, target in declaration.fields:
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
        allow_orm_conversion = True
    else:
        step = graph.step(tree.step)
        origin = output_binding_at(step, tree.port)
        allow_orm_conversion = not isinstance(step, ExprStep)
    assert isinstance(origin, (LeafPortDeclaration, LeafType))
    _check_value_types(origin, target, context, allow_orm_conversion=allow_orm_conversion)


def _validate_acyclic(graph: GraphIR) -> None:
    """Check that the dependencies order every step."""
    remaining = {step.id: graph.predecessors(step.id) for step in graph.steps}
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
    allow_orm_conversion: bool,
    require_static_port_type_compatibility: bool = False,
) -> None:
    """Check port types, optionally allowing ORM conversion or requiring static compatibility."""
    if (
        isinstance(target, (LeafType, NamespaceType))
        and isinstance(source, (LeafPortDeclaration, PortNamespaceDeclaration))
        and not input_guarantees_value(source)
    ):
        msg = f'{context} may supply no value to an expression input.'
        raise GraphTypeCheckError(msg)
    if (
        require_static_port_type_compatibility
        and allow_orm_conversion
        and isinstance(source, (LeafPortDeclaration, PortNamespaceDeclaration))
        and isinstance(target, (LeafPortDeclaration, PortNamespaceDeclaration))
        and target.required
        and not source.required
        and _drops_none_value(target)
    ):
        # The scheduler feeds an omitted output back as None.
        msg = f'{context} may omit a required value on feedback.'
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
                _check_value_types(
                    children.pop(name),
                    child,
                    context,
                    allow_orm_conversion=allow_orm_conversion,
                    require_static_port_type_compatibility=require_static_port_type_compatibility,
                )
            elif isinstance(child, (LeafType, NamespaceType)) or child.required:
                msg = f'{context} is missing required field `{name}`.'
                raise GraphTypeCheckError(msg)
        if children:
            msg = f'{context} has unexpected fields {sorted(children)}.'
            raise GraphTypeCheckError(msg)
        return
    if target.element is not None:
        if source.element is not None:
            _check_value_types(
                source.element,
                target.element,
                f'each member of {context}',
                allow_orm_conversion=False,
                require_static_port_type_compatibility=True,
            )
        elif require_static_port_type_compatibility:
            msg = f'{context} has incompatible collection member contracts.'
            raise GraphTypeCheckError(msg)
    if target.types is None:
        return
    if source.types is None:
        if not require_static_port_type_compatibility:
            return
        msg = f'{context} has incompatible types: an undeclared type cannot feed {_type_names(target.types)}.'
        raise GraphTypeCheckError(msg)
    if allow_orm_conversion and Data in source.types and not require_static_port_type_compatibility:
        return
    for kind in source.types:
        if (
            kind is type(None)
            and isinstance(target, LeafPortDeclaration)
            and (
                not target.required
                or (
                    allow_orm_conversion
                    and not require_static_port_type_compatibility
                    and isinstance(source, LeafPortDeclaration)
                )
            )
        ):
            continue
        if require_static_port_type_compatibility and not allow_orm_conversion and not issubclass(kind, Data):
            # Collection members are not converted; in particular bool is not int here.
            if kind in target.types:
                continue
        elif any(issubclass(kind, accepted) for accepted in target.types):
            continue
        if allow_orm_conversion and any(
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
    if step.condition_test == 'truthy' and isinstance(source, (ExprStep, HelperCall)):
        context = f'dependency `{source.name}.{predicate.port}` to branch `{step.name}` predicate'
        _check_value_types(origin, LeafType(types=(bool,)), context, allow_orm_conversion=False)


def _type_names(kinds: tuple[type, ...]) -> str:
    """Return the class names of alternative types, as a user reads them in an annotation."""
    return ' or '.join(f'`{kind.__name__}`' for kind in kinds)


def _stored_types(port: t.Any) -> tuple[type, ...]:
    """Return the stored types a port accepts, without nullability."""
    kinds = port.valid_type or ()
    kinds = (kinds,) if isinstance(kinds, type) else kinds
    return tuple(kind for declared in kinds if declared is not type(None) for kind in _infer_node_types(declared))
