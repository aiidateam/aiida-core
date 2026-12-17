###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Bind execution inputs without changing the scientific graph wiring."""

from __future__ import annotations

import typing as t
from collections.abc import Iterator, Mapping

from aiida.common.exceptions import GraphValidationError
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    GraphCall,
    GraphIR,
    HelperCall,
    LoopControl,
    MapCall,
    TaskCall,
)
from aiida.engine.processes.ports import PortNamespace

__all__ = ('bind_runtime_config', 'copy_config', 'merge_runtime_inputs')


def copy_config(value: t.Any) -> t.Any:
    """Snapshot runtime config without validating it or copying nodes and entities.

    :param value: Raw runtime config or a value within it.
    :return: A recursive copy of mappings, lists and tuples, with other values retained by reference.
    """
    if isinstance(value, Mapping):
        return {key: copy_config(child) for key, child in value.items()}
    if isinstance(value, list):
        return [copy_config(child) for child in value]
    if isinstance(value, tuple):
        return tuple(copy_config(child) for child in value)
    return value


def _runtime_placements(
    graph: GraphIR, prefix: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], TaskCall | HelperCall, GraphIR]]:
    """Visit static task and helper addresses, independently of control-flow execution."""
    for step in graph.steps:
        if isinstance(step, (TaskCall, HelperCall)):
            yield (*prefix, step.name), step, graph
        elif isinstance(step, GraphCall):
            yield from _runtime_placements(step.body, (*prefix, step.name))
        elif isinstance(step, BranchControl):
            yield from _runtime_placements(step.body, prefix)
            yield from _runtime_placements(step.otherwise, prefix)
        elif isinstance(step, LoopControl):
            yield from _runtime_placements(step.body, prefix)
        elif isinstance(step, MapCall):
            # Every item shares the map's placement, like loop iterations share their body placements.
            item = step.item_call()
            if isinstance(item, TaskCall):
                yield (*prefix, step.name), item, graph
            else:
                yield from _runtime_placements(item.body, (*prefix, step.name))


def _wired_ports(owner: GraphIR, task: TaskCall) -> set[str]:
    """Return the inputs of a placement that the graph wires at dispatch.

    A map item receives its element through the callee input, never through the map's `collection` edge.
    """
    step = owner.step(task.id)
    if isinstance(step, MapCall):
        return {step.item_input_name}
    return {edge.target_port for edge in owner.incoming(task.id)}


def _split_call_sites(graph: GraphIR) -> tuple[list[tuple[tuple[str, ...], TaskCall, GraphIR]], set[tuple[str, ...]]]:
    """Return the task call sites of a graph with their owning graphs, and the addresses of its helpers."""
    placements: list[tuple[tuple[str, ...], TaskCall, GraphIR]] = []
    helpers: set[tuple[str, ...]] = set()
    for address, step, owner in _runtime_placements(graph):
        if isinstance(step, HelperCall):
            helpers.add(address)
        else:
            placements.append((address, step, owner))
    return placements, helpers


def _literal_paths(ports: PortNamespace, values: Mapping[str, t.Any], prefix: str = '') -> Iterator[str]:
    """Treat mapping-valued leaves as atomic, but allow filling disjoint namespace fields."""
    for name, value in values.items():
        path = f'{prefix}.{name}' if prefix else name
        port = ports.get(name)
        if isinstance(port, PortNamespace) and isinstance(value, Mapping):
            yield from _literal_paths(port, value, path)
        else:
            yield path


def _fail(placement: str, path: str, reason: str) -> t.NoReturn:
    msg = f'runtime_config placement `{placement}`, input `{path}`: {reason}'
    raise GraphValidationError(msg)


def merge_runtime_inputs(
    task: TaskCall, configured: Mapping[str, t.Any], inputs: Mapping[str, t.Any]
) -> dict[str, t.Any]:
    """Add execution config to a placement's graph inputs without overwriting them.

    Only declared port namespaces are merged recursively; mapping-valued leaf inputs are atomic.

    :param task: Task placement whose process spec defines the input namespaces.
    :param configured: Prepared execution inputs for this placement, not the entire graph's config.
    :param inputs: Inputs supplied by the graph for this placement.
    :return: A new mapping combining both sets of inputs. Neither argument is modified.
    :raises GraphValidationError: If both mappings supply the same input.
    """

    def merge(
        ports: PortNamespace, left: Mapping[str, t.Any], right: Mapping[str, t.Any], prefix: str
    ) -> dict[str, t.Any]:
        result = dict(left)
        for name, value in right.items():
            path = f'{prefix}.{name}' if prefix else name
            port = ports.get(name)
            if name not in result:
                result[name] = copy_config(value)
            elif isinstance(port, PortNamespace) and isinstance(result[name], Mapping) and isinstance(value, Mapping):
                result[name] = merge(port, result[name], value, path)
            else:
                _fail(task.name, path, 'already explicitly wired by the graph.')
        return result

    return merge(task.spec.process_class.spec().inputs, inputs, configured, '')


def bind_runtime_config(graph: GraphIR, provided: object) -> dict[str, t.Any]:
    """Validate and snapshot the execution config for a graph launch.

    Check all static placements, including those in branches that may not execute. Validation that
    depends on values from unresolved graph wires is left to the child process at dispatch.

    :param graph: Graph whose placements and explicit wiring define the eligible execution inputs.
    :param provided: Raw config; a mapping keyed by placement name, nested for named subgraph calls.
    :return: A config snapshot containing serialized input values and retaining node and entity references.
    :raises GraphValidationError: If a placement or execution binding violates the graph's launch constraints.
    """
    from aiida.engine.processes.calcjobs import CalcJob

    if not isinstance(provided, Mapping):
        msg = '`runtime_config` must be a mapping keyed by placement path.'
        raise GraphValidationError(msg)
    result = copy_config(provided)
    placements, helpers = _split_call_sites(graph)
    addresses = {address for address, _, _ in placements}

    def check_addresses(values: Mapping[str, t.Any], prefix: tuple[str, ...] = ()) -> None:
        for name, value in values.items():
            if not isinstance(name, str):
                _fail('.'.join(prefix), repr(name), 'placement names must be strings.')
            address = (*prefix, name)
            label = '.'.join(address)
            if address in helpers:
                _fail(
                    label,
                    '',
                    'a helper call site runs without a process, so it takes no inputs or metadata at launch; '
                    'remove it from `runtime_config`.',
                )
            if not isinstance(value, Mapping):
                _fail(label, '', 'expected a mapping.')
            if address in addresses:
                if any(other[: len(address)] == address and len(other) > len(address) for other in addresses):
                    _fail(label, '', 'ambiguous process and nested graph placement.')
            elif any(other[: len(address)] == address for other in addresses | helpers):
                check_addresses(value, address)
            else:
                _fail(label, '', 'unknown placement path.')

    check_addresses(result)
    for address, task, owner in placements:
        label = '.'.join(address)
        values: Mapping[str, t.Any] = result
        for part in address:
            values = values.get(part, {})
        allowed = task.spec.runtime_input_paths()
        if not values and not allowed:
            continue
        process_class = task.spec.process_class
        ports = process_class.spec().inputs
        deferred = _wired_ports(owner, task)
        wired = deferred.union(_literal_paths(ports, task.inputs))

        def check(namespace: PortNamespace, mapping: Mapping[str, t.Any], prefix: str = '') -> None:
            for name, value in mapping.items():
                if not isinstance(name, str):
                    _fail(label, repr(name), 'input names must be strings.')
                path = f'{prefix}.{name}' if prefix else name
                port = namespace.get(name)
                classified = any(path == root or path.startswith(f'{root}.') for root in allowed)
                if not classified and not any(root.startswith(f'{path}.') for root in allowed):
                    _fail(label, path, 'not an inferred execution input; wire it in the graph instead.')
                if any(path == wire or path.startswith(f'{wire}.') for wire in wired):
                    _fail(label, path, 'already explicitly wired by the graph.')
                if path == 'metadata.call_link_label':
                    _fail(label, path, 'call link labels are owned by the graph.')
                if isinstance(port, PortNamespace):
                    if not isinstance(value, Mapping):
                        _fail(label, path, 'expected a namespace mapping.')
                    check(port, value, path)
                elif port is None and not namespace.dynamic:
                    _fail(label, path, 'unknown process input.')
                elif any(wire.startswith(f'{path}.') for wire in wired):
                    _fail(label, path, 'contains inputs explicitly wired by the graph.')

        check(ports, values)
        # Use full original ports: serializers, defaults and namespace validators must survive inference.
        serialized = ports.serialize(dict(values)) or {}
        combined = merge_runtime_inputs(task, serialized, task.inputs)
        runtime = ports.prepare(ports.pre_process(combined)).runtime
        assert isinstance(runtime, Mapping)
        if isinstance(metadata := runtime.get('metadata'), Mapping):
            if metadata.get('store_provenance') is False:
                _fail(label, 'metadata.store_provenance', 'child provenance cannot be disabled.')
            if metadata.get('dry_run') is True:
                _fail(label, 'metadata.dry_run', 'dry runs cannot satisfy graph output contracts.')
        if (
            issubclass(process_class, CalcJob)
            and 'code' in ports
            and not {'code', 'remote_folder'}.intersection(deferred)
            and runtime.get('code') is None
            and runtime.get('remote_folder') is None
        ):
            _fail(label, 'code', 'supply a code or a remote_folder.')

        def validate_config(namespace: PortNamespace, given: Mapping[str, t.Any], prefix: str = '') -> None:
            """Validate complete execution inputs; the child validates dependent namespaces at dispatch."""
            for name, port in namespace.items():
                path = f'{prefix}.{name}' if prefix else name
                if any(path == wire or path.startswith(f'{wire}.') for wire in deferred):
                    continue
                classified = any(path == root or path.startswith(f'{root}.') for root in allowed)
                has_deferred_fields = any(wire.startswith(f'{path}.') for wire in deferred)
                if classified and not has_deferred_fields:
                    if error := port.validate(given.get(name, UNSPECIFIED)):
                        _fail(label, path, str(error))
                elif isinstance(port, PortNamespace) and (given.get(name) or port.required or has_deferred_fields):
                    validate_config(port, given.get(name, {}), path)

        if deferred:
            validate_config(ports, runtime)
        elif error := ports.validate(runtime):
            _fail(label, '', str(error))
        if values:
            target = result
            for part in address[:-1]:
                target = target[part]
            target[address[-1]] = serialized
    return result
