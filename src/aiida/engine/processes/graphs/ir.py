###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Static graph declarations, independent of scheduling and source authoring."""

from __future__ import annotations

import abc
import base64
import contextlib
import sys
import typing as t
from collections.abc import Collection, Iterator, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from functools import cached_property

from aiida.common import _callables as callables
from aiida.common.exceptions import GraphTypeCheckError
from aiida.common.lang import override
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.graphs.expressions import (
    Literal,
    ValueExpr,
    dump_expression,
    infer_expression,
    load_expression,
)
from aiida.engine.processes.graphs.inputs import TaskProcessSpec, _declaration_from_port, _port_for_declaration
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    ValueType,
    declaration_at,
    dump_declaration,
    join_declarations,
    load_declaration,
    required_declaration,
    value_type_at,
    value_type_of,
)
from aiida.engine.processes.ports import _NATIVE_TYPES, InputPort, OutputPort, PortNamespace, _infer_node_types
from aiida.engine.processes.process import Process
from aiida.orm import Code, DataDict, DataList, Dict, List, from_aiida_type
from aiida.orm.nodes.data.data import Data

__all__ = (
    'BranchControl',
    'Dependency',
    'Endpoint',
    'ExprStep',
    'GraphCall',
    'GraphIR',
    'GraphStep',
    'HelperCall',
    'LoopControl',
    'OrderDependency',
    'OutputTree',
    'ProcessCall',
    'ProcessTask',
    'Source',
    'StepId',
    'SubgraphTask',
    'TaskCall',
    'TaskIR',
)

_GRAPH_IR_VERSION: t.Final = '0.1'
_TASK_IR_VERSION: t.Final = '0.1'
_CONDITION_PORT: t.Final = 'condition'
_StepKind: t.TypeAlias = t.Literal['process', 'graph', 'branch', 'loop', 'map', 'expression', 'helper']


class MapContainer(str, Enum):
    """The collection kind a map iterates and the owned container kind it collects into."""

    LIST = 'list'
    DICT = 'dict'

    @property
    def result_type(self) -> type[DataList[Data]] | type[DataDict[Data]]:
        """Return the owned container class that collects the item outputs."""
        return DataList if self is MapContainer.LIST else DataDict

    @property
    def collection_types(self) -> tuple[type, ...]:
        """Return the owned and native collection types the map iterates.

        Native collections are declared as `list` or `dict` and arrive as `List` or `Dict` nodes.
        """
        return (DataList, List, list) if self is MapContainer.LIST else (DataDict, Dict, dict)

    def members(self, collection: object) -> tuple[list[t.Any], tuple[str, ...] | None]:
        """Return the members of a collection of this kind in order, with their keys for a mapping.

        Owned containers yield their member nodes; `List` and `Dict` nodes yield their plain members.

        :raises TypeError: if the collection is of another kind.
        """
        plain: object = from_aiida_type(collection) if isinstance(collection, (List, Dict)) else collection
        if self is MapContainer.LIST and isinstance(plain, (DataList, list)):
            return list(plain), None
        if self is MapContainer.DICT and isinstance(plain, (DataDict, dict)):
            keys: tuple[str, ...] = tuple(plain)
            return [plain[key] for key in keys], keys
        names = [f'`{kind.__name__}`' for kind in self.collection_types]
        msg = f'a {self.value} collection is one of {", ".join(names)}, not `{type(collection).__name__}`.'
        raise TypeError(msg)


def _map_container(value: object) -> MapContainer:
    """Parse a serialized map container kind."""
    try:
        return MapContainer(value)
    except ValueError as exception:
        msg = f'maps collect `list` or `dict` containers, not `{value}`.'
        raise GraphTypeCheckError(msg) from exception


def _require_version(version: object, supported: str, what: str) -> str:
    """Reject declarations whose format this implementation cannot read."""
    if version != supported:
        msg = f'cannot read a {what} declaration of version `{version}`; supported version is `{supported}`.'
        raise GraphTypeCheckError(msg)
    return supported


def _port_at(ports: PortNamespace, path: str) -> InputPort | OutputPort | PortNamespace | None:
    """Find a declared path, without treating dynamic ports as known names."""
    port: t.Any = ports
    for segment in path.split('.') if path else ():
        if not isinstance(port, PortNamespace) or segment not in port:
            return None
        port = port[segment]
    return port


def _reject_dynamic_inputs(ports: PortNamespace) -> None:
    """Reject dynamic non-metadata inputs, but permit the engine's metadata options."""
    if ports.dynamic and ports.required:
        msg = f'graph tasks require fixed inputs; namespace `{ports.name}` is dynamic.'
        raise GraphTypeCheckError(msg)
    for child in ports.values():
        if isinstance(child, PortNamespace) and not child.is_metadata and (child.required or not child.dynamic):
            _reject_dynamic_inputs(child)


def _reject_dynamic_outputs(ports: PortNamespace) -> None:
    """Reject dynamic output namespaces at any depth; graph outputs stay fixed."""
    if ports.dynamic:
        msg = (
            'graph tasks require static outputs, not dynamic outputs; '
            'declare the outputs of a dynamic namespace with `task(..., outputs={...})`.'
        )
        raise GraphTypeCheckError(msg)
    for child in ports.values():
        if isinstance(child, PortNamespace):
            _reject_dynamic_outputs(child)


def _narrowed_port(
    port: InputPort | OutputPort | PortNamespace, declaration: PortDeclaration
) -> InputPort | OutputPort | None:
    """Return a copy of a static leaf narrowed to the solved types, or `None` when incompatible."""
    if isinstance(port, PortNamespace) or not isinstance(declaration, LeafPortDeclaration) or declaration.types is None:
        return None
    existing = port.valid_type
    existing = (existing,) if isinstance(existing, type) else tuple(existing or ())
    if existing and not all(any(issubclass(kind, expected) for expected in existing) for kind in declaration.types):
        return None
    narrowed = copy(port)
    narrowed.valid_type = declaration.types
    return narrowed


def _close_dynamic(
    ports: PortNamespace,
    declared: PortNamespaceDeclaration,
    port_class: type[InputPort] | type[OutputPort],
    path: str = '',
    *,
    narrow: bool = False,
) -> PortNamespace:
    """Return a copy of ``ports`` whose dynamic namespaces hold exactly the declared fields.

    The class spec is shared by every call site, so declared ports go into a copy: a namespace
    receiving new names becomes static, and every other port is kept as is. Solved generic
    outputs narrow matching static leaves instead, when ``narrow`` holds.
    """
    closed = PortNamespace(ports.name, help=ports.help, required=ports.required)
    for name, child in ports.items():
        closed[name] = child
    added = False
    for name, declaration in declared.fields:
        location = f'{path}.{name}' if path else name
        existing = ports.get(name)
        if isinstance(existing, PortNamespace) and isinstance(declaration, PortNamespaceDeclaration):
            closed[name] = _close_dynamic(existing, declaration, port_class, location)
            continue
        if existing is not None:
            narrowed = _narrowed_port(existing, declaration) if narrow else None
            if narrowed is not None:
                closed[name] = narrowed
                added = True
                continue
            msg = f'`{location}` is already a declared port; declare only names inside dynamic namespaces.'
            raise GraphTypeCheckError(msg)
        if not ports.dynamic:
            msg = f'`{location}` lies in a static namespace; declare only names inside dynamic namespaces.'
            raise GraphTypeCheckError(msg)
        added = True
        if isinstance(declaration, PortNamespaceDeclaration):
            nested = PortNamespace(name, dynamic=True, valid_type=ports.valid_type)
            closed[name] = _close_dynamic(nested, declaration, port_class, location)
            continue
        allowed = ports.valid_type
        if allowed is not None and not all(issubclass(kind, allowed) for kind in declaration.types or ()):
            msg = f'`{location}` declares types outside those its dynamic namespace accepts: {allowed}.'
            raise GraphTypeCheckError(msg)
        closed[name] = port_class(name, valid_type=declaration.types, required=True)
    if ports.dynamic and not added:
        closed.dynamic = True
        closed.valid_type = ports.valid_type
    return closed


def _static_inputs(process_class: type[Process], declared: PortNamespaceDeclaration) -> PortNamespace:
    """Return the fixed input ports of a task process, rejecting dynamic namespaces."""
    ports = process_class.spec().inputs
    if declared.fields:
        ports = _close_dynamic(ports, declared, InputPort)
    _reject_dynamic_inputs(ports)
    return ports


def _code_only_types(valid_type: t.Any) -> bool:
    """Return whether every accepted non-`None` type is an `orm.Code` subclass."""
    kinds = valid_type if isinstance(valid_type, (tuple, list)) else (valid_type,)
    kept = tuple(kind for kind in kinds if kind is not None and kind is not type(None))
    return bool(kept) and all(isinstance(kind, type) and issubclass(kind, Code) for kind in kept)


def _is_runtime_config_path(
    process_class: type[Process],
    ports: PortNamespace,
    segments: tuple[str, ...],
    seen: frozenset[type[Process]] | None = None,
) -> bool:
    """Return whether one concrete input path may be supplied by runtime configuration."""
    from aiida.engine.processes.calcjobs import CalcJob
    from aiida.engine.processes.workchains.workchain import WorkChain

    port = _port_at(ports, '.'.join(segments))
    if port is None:
        return False
    for base in (CalcJob, WorkChain):
        if issubclass(process_class, base) and segments[0] in base.spec().inputs:
            return True
    if _code_only_types(getattr(port, 'valid_type', None)):
        return True
    return _is_exposed_runtime_path(process_class, segments, seen or frozenset())


def _is_exposed_runtime_path(
    process_class: type[Process], segments: tuple[str, ...], seen: frozenset[type[Process]]
) -> bool:
    """Return whether an input path classifies through an `expose_inputs` chain."""
    if process_class in seen:
        return False
    seen = seen | {process_class}
    for namespace, source_class, absorbed in process_class.spec().input_exposures():
        if not issubclass(source_class, Process):
            continue
        prefix = tuple(namespace.split('.')) if namespace else ()
        if len(segments) <= len(prefix) or segments[: len(prefix)] != prefix:
            continue
        rest = segments[len(prefix) :]
        if rest[0] not in absorbed:
            continue
        if _is_runtime_config_path(source_class, source_class.spec().inputs, rest, seen):
            return True
    return False


def _static_outputs(process_class: type[Process], declared: PortNamespaceDeclaration) -> PortNamespace:
    """Return the static output ports of a task process, rejecting dynamic namespaces."""
    ports = process_class.spec().outputs
    if declared.fields:
        ports = _close_dynamic(ports, declared, OutputPort, narrow=True)
    _reject_dynamic_outputs(ports)
    return ports


def _input_ports_at(step: GraphStep, path: str) -> list[InputPort | PortNamespace]:
    """Find input ports only on an explicit process call."""
    if not isinstance(step, ProcessCall):
        return []
    try:
        namespaces = step.input_ports()
    except GraphTypeCheckError as exception:
        msg = f'step `{step.name}` declares ports the spec cannot represent.'
        raise GraphTypeCheckError(msg) from exception
    return [
        port for namespace in namespaces if isinstance(port := _port_at(namespace, path), (InputPort, PortNamespace))
    ]


def input_declarations_at(step: GraphStep, path: str) -> tuple[PortDeclaration, ...]:
    """Find the declared inputs of a dispatched process or region."""
    return tuple(
        declaration
        for namespace in step.input_declarations
        if (declaration := declaration_at(namespace, path)) is not None
    )


def output_binding_at(step: GraphStep, path: str) -> PortDeclaration | ValueType | None:
    """Read a result's declaration, or just its type if it has no port."""
    if isinstance(step, (ExprStep, HelperCall)):
        return value_type_at(step.output_type, path)
    assert isinstance(step, (ProcessCall, BranchControl, LoopControl))
    return declaration_at(step.output_declaration, path)


@dataclass(frozen=True)
class ExecutorReference:
    """The importable name of a decorated task function, with an optional pickled executor."""

    module: str
    name: str
    payload: str | None = None

    def load(self) -> type[Process]:
        """Return the task process class, preferring a pickled executor over re-import."""
        if self.payload is not None:
            try:
                loaded = callables.loads(base64.b64decode(self.payload))
            except Exception as exception:
                msg = (
                    f'executor payload for `{self.module}:{self.name}` could not be deserialized '
                    f'({exception}); keep task declarations importable on the daemon.'
                )
                raise ImportError(msg) from exception
            if isinstance(loaded, type) and issubclass(loaded, Process):
                return loaded
            msg = f'executor payload for `{self.module}:{self.name}` did not resolve to a task process.'
            raise ImportError(msg)
        loaded = get_object_loader().load_object(f'{self.module}:{self.name}')
        if getattr(loaded, 'is_process_function', False):
            return loaded.process_class
        if isinstance(loaded, type) and issubclass(loaded, Process):
            return loaded
        msg = f'`{self.module}:{self.name}` does not resolve to a task process; keep task declarations importable.'
        raise ImportError(msg)

    def to_dict(self) -> dict[str, str]:
        """Return the executor reference without the live process class."""
        if self.payload is None:
            return {'module': self.module, 'name': self.name}
        return {'module': self.module, 'name': self.name, 'payload': self.payload}

    @classmethod
    def from_dict(cls, data: Mapping[str, str]) -> ExecutorReference:
        """Rebuild an executor reference from its serialized form."""
        return cls(module=data['module'], name=data['name'], payload=data.get('payload'))


TypevarPositions: t.TypeAlias = dict[t.Any, list[str]]
"""Bare type variables mapped to the input ports declaring them."""


@dataclass(frozen=True)
class TaskIR:
    """A task's executor and its static input/output contracts.

    ``declared_inputs`` and ``declared_outputs`` fix the names and types inside dynamic
    namespaces of the process spec, so the task contract stays static.
    ``typevar_inputs`` and ``typevar_output`` serve lowering only: solved types land in
    ``declared_outputs``, so neither is serialized nor compared.
    """

    identifier: str
    executor: ExecutorReference
    declared_inputs: PortNamespaceDeclaration = field(default_factory=PortNamespaceDeclaration)
    declared_outputs: PortNamespaceDeclaration = field(default_factory=PortNamespaceDeclaration)
    typevar_inputs: TypevarPositions = field(default_factory=dict, compare=False)
    typevar_output: t.Any = field(default=None, compare=False)
    exit_codes: dict[str, ExitCode] = field(default_factory=dict)
    error_enums: tuple[str, ...] = field(default_factory=tuple)
    version: str = _TASK_IR_VERSION

    def __post_init__(self) -> None:
        """Normalize containers so copies compare equal on this frozen dataclass."""
        object.__setattr__(self, 'exit_codes', dict(self.exit_codes))
        object.__setattr__(self, 'error_enums', tuple(self.error_enums))

    @classmethod
    def from_process(
        cls,
        process: t.Callable[..., t.Any],
        *,
        declared_inputs: PortNamespaceDeclaration | None = None,
        declared_outputs: PortNamespaceDeclaration | None = None,
        typevar_inputs: TypevarPositions | None = None,
        typevar_output: t.Any | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        error_enums: tuple[str, ...] | None = None,
    ) -> TaskIR:
        """Reference a decorated task function, a `CalcJob` subclass, or a `WorkChain` subclass.

        Every task handle builds its declaration here, so the static port contract is checked once.
        The check reads the live class: loading the payload while the task module imports would
        overwrite the module's classes with their pickled state.

        :raises GraphTypeCheckError: if the inputs or outputs include a dynamic namespace.
        """
        module, name = process.__module__, process.__name__
        # Payloads travel with the template, so executors from notebooks, sibling modules, or any
        # uninstalled location resolve without re-import; import-by-reference stays the fallback.
        process_class = getattr(process, 'process_class', None)
        if not (isinstance(process_class, type) and issubclass(process_class, Process)):
            process_class = process if (isinstance(process, type) and issubclass(process, Process)) else None
        inputs: PortNamespaceDeclaration = declared_inputs or PortNamespaceDeclaration()
        outputs: PortNamespaceDeclaration = declared_outputs or PortNamespaceDeclaration()
        payload: str | None = None
        if process_class is not None:
            _static_inputs(process_class, inputs)
            _static_outputs(process_class, outputs)
            import cloudpickle

            module_object = sys.modules.get(module)
            ours = module_object is not None and module not in cloudpickle.list_registry_pickle_by_value()
            if ours:
                cloudpickle.register_pickle_by_value(module_object)
            try:
                with contextlib.suppress(TypeError):
                    payload = base64.b64encode(callables.dumps(process_class)).decode('ascii')
            finally:
                if ours:
                    cloudpickle.unregister_pickle_by_value(module_object)
        return cls(
            identifier=name,
            executor=ExecutorReference(module, name, payload),
            declared_inputs=inputs,
            declared_outputs=outputs,
            typevar_inputs=typevar_inputs or {},
            typevar_output=typevar_output,
            exit_codes=dict(exit_codes or {}),
            error_enums=tuple(error_enums or ()),
        )

    @cached_property
    def process_class(self) -> type[Process]:
        """Return the task process class loaded from its executor reference."""
        return self.executor.load()

    @property
    def inputs(self) -> PortNamespace:
        """Return the fixed input ports of the task process."""
        return _static_inputs(self.process_class, self.declared_inputs)

    @property
    def outputs(self) -> PortNamespace:
        """Return the static output ports of the task process.

        Process classes declaring error enums expose a synthetic `error` arm,
        so failed children branch the same way `Result` tasks do. The arm
        carries no process port; it only names the declared failure.
        """
        ports = _static_outputs(self.process_class, self.declared_outputs)
        if self.exit_codes and 'error' not in ports:
            ports = _with_error_arm(ports)
        if self.error_enums:
            ports = _optional_success_arms(ports)
        return ports

    @property
    def result_port(self) -> str:
        """Return the single leaf output port, or `''` when the result is the whole outputs namespace."""
        outputs: PortNamespace = self.outputs
        if len(outputs) != 1:
            return ''
        name, port = next(iter(outputs.items()))
        # A namespace result binds whole, so dotted reads select from the task outputs.
        return '' if isinstance(port, PortNamespace) else name

    @property
    def input_declaration(self) -> PortNamespaceDeclaration:
        """Return the fixed input declaration."""
        spec = self.process_class.spec()
        contract = spec.input_contract if isinstance(spec, TaskProcessSpec) else None
        declaration = _declaration_from_port(self.inputs, contract)
        assert isinstance(declaration, PortNamespaceDeclaration)
        return declaration

    @property
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Describe static output ports including declared collection members."""
        spec = self.process_class.spec()
        contract = spec.output_contract if isinstance(spec, TaskProcessSpec) else None
        declaration = _declaration_from_port(self.outputs, contract)
        assert isinstance(declaration, PortNamespaceDeclaration)
        return declaration

    @property
    def result_declaration(self) -> PortDeclaration:
        """Return the result port contracts, or the whole outputs namespace."""
        declaration = self.output_declaration
        return declaration.select(self.result_port) if self.result_port else declaration

    def runtime_input_paths(self) -> frozenset[str]:
        """Return the minimal input path prefixes runtime configuration may supply."""
        from aiida.engine.processes.calcjobs import CalcJob
        from aiida.engine.processes.workchains.workchain import WorkChain

        process_class = self.process_class
        if not (issubclass(process_class, CalcJob) or issubclass(process_class, WorkChain)):
            return frozenset()
        ports = self.inputs
        found: set[str] = set()

        def visit(namespace: PortNamespace, prefix: str) -> None:
            """Collect the topmost configuration-capable paths without descending beneath them."""
            for name, child in namespace.items():
                path = f'{prefix}.{name}' if prefix else name
                if _is_runtime_config_path(process_class, ports, tuple(path.split('.'))):
                    found.add(path)
                elif isinstance(child, PortNamespace):
                    visit(child, path)

        visit(ports, '')
        return frozenset(found)

    def to_dict(self) -> dict[str, t.Any]:
        """Return the task declaration without the live process class."""
        data: dict[str, t.Any] = {'identifier': self.identifier, 'executor': self.executor.to_dict()}
        if self.declared_inputs.fields:
            data['declared_inputs'] = dump_declaration(self.declared_inputs)
        if self.declared_outputs.fields:
            data['declared_outputs'] = dump_declaration(self.declared_outputs)
        if self.exit_codes:
            data['exit_codes'] = {label: code._asdict() for label, code in self.exit_codes.items()}
        if self.error_enums:
            data['error_enums'] = list(self.error_enums)
        return {**data, 'version': self.version}

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> TaskIR:
        """Rebuild a task declaration from its serialized form."""
        return cls(
            identifier=data['identifier'],
            executor=ExecutorReference.from_dict(data['executor']),
            declared_inputs=_load_declared(data.get('declared_inputs')),
            declared_outputs=_load_declared(data.get('declared_outputs')),
            exit_codes={label: ExitCode(**code) for label, code in data.get('exit_codes', {}).items()},
            error_enums=tuple(data.get('error_enums', ())),
            version=_require_version(data.get('version'), _TASK_IR_VERSION, 'task'),
        )


def _dump_output_tree(source: OutputTree) -> dict[str, t.Any]:
    """Serialize one output leaf or nested mapping of endpoints."""
    if isinstance(source, dict):
        return {'nested': {name: _dump_output_tree(child) for name, child in source.items()}}
    return source.to_dict()


def _load_output_tree(data: Mapping[str, t.Any]) -> OutputTree:
    """Rebuild one output leaf or nested mapping from its serialized form."""
    if 'nested' in data:
        nested = data['nested']
        if not isinstance(nested, Mapping):
            msg = 'malformed graph declaration; nested outputs must form a mapping.'
            raise GraphTypeCheckError(msg)
        children: Mapping[str, t.Any] = nested
        return {name: _load_output_tree(child) for name, child in children.items()}
    return Endpoint.from_dict(data)


def _with_error_arm(ports: PortNamespace) -> PortNamespace:
    """Return a copy of ``ports`` with a synthetic `error` arm for declared failures."""
    from aiida.orm import EnumData

    fresh = PortNamespace(ports.name, help=ports.help, required=ports.required)
    for name, child in ports.items():
        fresh[name] = child
    fresh['error'] = OutputPort('error', valid_type=EnumData, required=False)
    return fresh


def _optional_success_arms(ports: PortNamespace) -> PortNamespace:
    """Return a copy of ``ports`` with every success arm optional for mapped failures.

    A mapped failure leaves its success arms absent; like `Result` arms they travel
    as `None`. Presence on the success path stays enforced by the runtime
    missing-output check for declared outputs, not by the port contract.
    """
    optional = PortNamespace(ports.name, help=ports.help, required=ports.required)
    for name, child in ports.items():
        if name == 'error' or not child.required:
            optional[name] = child
            continue
        relaxed = copy(child)
        relaxed.required = False
        optional[name] = relaxed
    return optional


def _branch_condition(
    data: Mapping[str, t.Any],
) -> tuple[t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'], tuple[str, str] | None]:
    """Return the stored branch condition, defaulting to the pre-test truthiness check."""
    stored_member = data.get('condition_member')
    member = tuple(stored_member) if stored_member is not None else None
    if member is not None and len(member) != 2:
        msg = 'a branch `condition_member` names an enum identifier and member name pair.'
        raise GraphTypeCheckError(msg)
    return data.get('condition_test', 'truthy'), t.cast('tuple[str, str] | None', member)


def _load_declared(data: Mapping[str, t.Any] | None) -> PortNamespaceDeclaration:
    """Restore a dynamic-namespace declaration, empty when none was stored."""
    if data is None:
        return PortNamespaceDeclaration()
    declaration = load_declaration(data)
    if not isinstance(declaration, PortNamespaceDeclaration):
        msg = 'malformed task declaration; declared ports must form a namespace.'
        raise GraphTypeCheckError(msg)
    return declaration


StepId = t.NewType('StepId', int)
"""A step's identity within its graph body, independent of its label."""


def _decode_step_id(value: object) -> StepId:
    if type(value) is not int or value < 0:
        msg = f'a graph step ID must be a non-negative integer, got {value!r}.'
        raise GraphTypeCheckError(msg)
    return StepId(value)


class Source(Enum):
    """A dependency source that is not a step in the graph."""

    GRAPH_INPUT = auto()


@dataclass(frozen=True)
class Endpoint:
    """A step output, or a graph input passed through unchanged."""

    port: str
    step: StepId | None = None  # None denotes a graph input.

    def __post_init__(self) -> None:
        if self.step is not None:
            _decode_step_id(self.step)

    def to_dict(self) -> dict[str, str | StepId | None]:
        """Return the endpoint as a step ID and port pair."""
        return {'task': self.step, 'port': self.port}

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> Endpoint:
        """Rebuild an endpoint from its serialized form."""
        try:
            step = data['task']
            return cls(step=None if step is None else _decode_step_id(step), port=data['port'])
        except KeyError as exception:
            msg = f'malformed endpoint declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception


@dataclass(frozen=True)
class Dependency:
    """A value dependency from a graph input or step output to a step input port."""

    source: StepId | Source
    target: StepId
    source_port: str
    target_port: str

    def __post_init__(self) -> None:
        if self.source is not Source.GRAPH_INPUT:
            _decode_step_id(self.source)
        _decode_step_id(self.target)
        # Deserialized data can violate the constructor's annotations.
        if not isinstance(self.source_port, str) or not isinstance(self.target_port, str):  # type: ignore[redundant-expr]
            msg = 'a dependency must name both ports as strings.'  # type: ignore[unreachable]
            raise GraphTypeCheckError(msg)
        if self.source is Source.GRAPH_INPUT and not self.source_port:
            msg = 'a graph-input dependency must name an input port as its source.'
            raise GraphTypeCheckError(msg)

    def to_dict(self) -> dict[str, str | StepId | None]:
        """Return the dependency as step IDs and port names."""
        return {
            'source': None if self.source is Source.GRAPH_INPUT else self.source,
            'target': self.target,
            'source_port': self.source_port,
            'target_port': self.target_port,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> Dependency:
        """Rebuild a dependency from its serialized form."""
        try:
            return cls(
                source=Source.GRAPH_INPUT if data['source'] is None else _decode_step_id(data['source']),
                target=_decode_step_id(data['target']),
                source_port=data['source_port'],
                target_port=data['target_port'],
            )
        except KeyError as exception:
            msg = f'malformed dependency declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception


@dataclass(frozen=True, kw_only=True)
class OrderDependency:
    """Require one step to finish before another begins, without passing a value."""

    source: StepId
    target: StepId

    def __post_init__(self) -> None:
        _decode_step_id(self.source)
        _decode_step_id(self.target)

    def to_dict(self) -> dict[str, str | StepId]:
        """Serialize this edge without ports."""
        return {'kind': 'order', 'source': self.source, 'target': self.target}


def _load_dependency(data: Mapping[str, t.Any]) -> Dependency | OrderDependency:
    if 'kind' not in data:
        return Dependency.from_dict(data)
    if data['kind'] != 'order':
        msg = f'unknown dependency kind `{data["kind"]}`.'
        raise GraphTypeCheckError(msg)
    try:
        return OrderDependency(source=_decode_step_id(data['source']), target=_decode_step_id(data['target']))
    except KeyError as exception:
        msg = f'malformed ordering dependency; missing key {exception}.'
        raise GraphTypeCheckError(msg) from exception


@dataclass(frozen=True, kw_only=True)
class GraphStep(abc.ABC):
    """A named operation in a graph, with optional directly supplied inputs."""

    KIND: t.ClassVar[_StepKind]
    id: StepId
    name: str
    inputs: dict[str, t.Any] = field(default_factory=dict)
    parallel: bool = False

    @property
    def kind(self) -> _StepKind:
        """Return the step kind."""
        return self.KIND

    @property
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Return the input contracts of dispatched bodies; native steps have none."""
        return ()

    @property
    @abc.abstractmethod
    def output_type(self) -> NamespaceType:
        """Describe the types of named results that can supply dependencies."""

    def to_dict(self) -> dict[str, t.Any]:
        """Return the step without its kind-specific declaration."""
        return {
            'id': self.id,
            'name': self.name,
            'kind': self.kind,
            'inputs': deepcopy(self.inputs),
            **({'parallel': True} if self.parallel else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> GraphStep:
        """Rebuild the step matching the stored kind."""
        try:
            common = {'id': _decode_step_id(data['id']), 'name': data['name'], 'inputs': data.get('inputs', {})}
            parallel = data.get('parallel', False)
            if not isinstance(parallel, bool):
                msg = 'graph call-site parallel flag must be a boolean.'
                raise GraphTypeCheckError(msg)
            common['parallel'] = parallel
            kind = data.get('kind')
            if kind == 'process':
                catch = data.get('catch', False)
                if not isinstance(catch, bool):
                    msg = 'a task call requires a boolean catch flag.'
                    raise GraphTypeCheckError(msg)
                return TaskCall(spec=TaskIR.from_dict(data['spec']), catch=catch, **common)
            if kind == 'expression':
                input_declaration = load_declaration(data['input_type'])
                if not isinstance(input_declaration, PortNamespaceDeclaration):
                    msg = 'an expression step takes a namespace of inputs.'
                    raise GraphTypeCheckError(msg)
                return ExprStep(
                    expression=load_expression(data['expression']),
                    input_type=value_type_of(input_declaration),
                    **common,
                )
            if kind == 'helper':
                return HelperCall(spec=TaskIR.from_dict(data['spec']), **common)
            if kind == 'map':
                native_result = data.get('native_result', False)
                if not isinstance(native_result, bool):
                    msg = 'a map step requires a boolean native-result flag.'
                    raise GraphTypeCheckError(msg)
                callee = TaskIR.from_dict(data['spec']) if 'spec' in data else GraphIR.from_dict(data['body'])
                return MapCall(
                    callee=callee, container=_map_container(data['container']), native_result=native_result, **common
                )
            body = GraphIR.from_dict(data['body']) if kind in ('graph', 'branch', 'loop') else None
            if kind == 'graph':
                if body is None:
                    msg = 'malformed graph step declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                return GraphCall(body=body, **common)
            if kind == 'branch':
                if body is None:
                    msg = 'malformed graph step declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                condition_test, condition_member = _branch_condition(data)
                predicate = data['predicate']
                condition = (
                    Endpoint.from_dict(predicate)
                    if isinstance(predicate, Mapping) and 'task' in predicate
                    else load_expression(predicate)
                )
                if not isinstance(condition, (Endpoint, Literal)):
                    msg = 'a branch predicate must be an endpoint or a literal.'
                    raise GraphTypeCheckError(msg)
                return BranchControl(
                    body=body,
                    otherwise=GraphIR.from_dict(data['otherwise']),
                    predicate=condition,
                    condition_test=condition_test,
                    condition_member=condition_member,
                    **common,
                )
            if kind == 'loop':
                if body is None:
                    msg = 'malformed graph step declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                initial_state = load_declaration(data['initial_state'])
                if not isinstance(initial_state, PortNamespaceDeclaration):
                    msg = 'a loop initial state must be a namespace.'
                    raise GraphTypeCheckError(msg)
                return LoopControl(
                    body=body,
                    initial_state=initial_state,
                    condition_port=data.get('condition_port', _CONDITION_PORT),
                    max_iterations=data['max_iterations'],
                    **common,
                )
        except KeyError as exception:
            msg = f'malformed graph step declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception
        msg = f'unsupported graph step kind `{kind}`.'
        raise GraphTypeCheckError(msg)


class ProcessCall(GraphStep):
    """An explicit call across a process boundary."""

    @abc.abstractmethod
    def input_ports(self) -> tuple[PortNamespace, ...]:
        """Return the declared process inputs."""

    @abc.abstractmethod
    def output_ports(self) -> PortNamespace:
        """Return the declared process outputs."""

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Project the process output ports onto their value types."""
        return value_type_of(self.output_declaration)

    @property
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Describe results available from the declared process outputs."""
        declaration = _declaration_from_port(self.output_ports())
        assert isinstance(declaration, PortNamespaceDeclaration)
        return declaration


@dataclass(frozen=True, kw_only=True)
class GraphCall(ProcessCall):
    """A graph dispatched once as a child process."""

    KIND: t.ClassVar[_StepKind] = 'graph'
    body: GraphIR

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Return the called graph's input contract."""
        return (self.body.input_declaration,)

    @override
    def input_ports(self) -> tuple[PortNamespace, ...]:
        """Return the called graph's process inputs."""
        return (self.body.build_input_namespace(),)

    @override
    def output_ports(self) -> PortNamespace:
        """Return the called graph's process outputs."""
        return self.body.build_output_namespace()

    @property
    @override
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Describe the results of the called graph."""
        return self.body.output_declaration

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the call with the nested template."""
        return {**super().to_dict(), 'body': self.body.to_dict()}


@dataclass(frozen=True, kw_only=True)
class BranchControl(GraphStep):
    """A condition dispatching exactly one of two nested templates.

    The predicate is independent of either arm's inputs. ``condition_test`` selects
    a side by truthiness, a presence test against `None`, or an identity
    test against one declared error member, named by ``condition_member`` as an
    enum identifier and member name pair.
    """

    KIND: t.ClassVar[_StepKind] = 'branch'
    body: GraphIR
    otherwise: GraphIR
    predicate: Endpoint | Literal
    condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
    condition_member: tuple[str, str] | None = None
    output_declaration: PortNamespaceDeclaration = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Validate the predicate and join the bindings of both arms."""
        if self.condition_test not in ('truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'):
            msg = f'unsupported branch condition test `{self.condition_test}`.'
            raise GraphTypeCheckError(msg)
        if (self.condition_test in ('is_member', 'is_not_member')) != (self.condition_member is not None):
            msg = 'member tests need exactly one declared error member.'
            raise GraphTypeCheckError(msg)
        msg = f'both branches of `{self.name}` must return the same outputs (matching names and namespace structure).'
        joined = join_declarations(
            self.body.region_output_declaration, self.otherwise.region_output_declaration, context=msg
        )
        assert isinstance(joined, PortNamespaceDeclaration)
        object.__setattr__(self, 'output_declaration', joined)

    @property
    def branches(self) -> tuple[GraphIR, ...]:
        """Return the branch bodies, taken side first."""
        return self.body, self.otherwise

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Describe the bindings consumed by either arm, excluding the condition."""
        return tuple(branch.input_declaration for branch in self.branches)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the value types of the merged bindings."""
        return value_type_of(self.output_declaration)

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with both side templates and the predicate."""
        return {
            **super().to_dict(),
            'body': self.body.to_dict(),
            'predicate': self.predicate.to_dict()
            if isinstance(self.predicate, Endpoint)
            else dump_expression(self.predicate),
            'condition_test': self.condition_test,
            'condition_member': list(self.condition_member) if self.condition_member is not None else None,
            'otherwise': self.otherwise.to_dict(),
        }


@dataclass(frozen=True, kw_only=True)
class LoopControl(GraphStep):
    """Reevaluate a condition and carry bindings between body iterations.

    The stored ``condition_port`` key names the condition binding, not a process port.
    It must be available initially and updated by the body.
    """

    KIND: t.ClassVar[_StepKind] = 'loop'
    body: GraphIR
    initial_state: PortNamespaceDeclaration
    condition_port: str = _CONDITION_PORT
    max_iterations: int = 1000

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Describe the initial bindings captured by the loop body."""
        return (self.body.input_declaration,)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the value types of the carried bindings."""
        return value_type_of(self.output_declaration)

    @cached_property
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Combine the skipped path and the final iteration's bindings."""
        msg = f'loop `{self.name}` must preserve the shape of its carried state.'
        joined = join_declarations(self.initial_state, self.body.region_output_declaration, context=msg)
        assert isinstance(joined, PortNamespaceDeclaration)
        return joined

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the region and its iteration rule."""
        return {
            **super().to_dict(),
            'body': self.body.to_dict(),
            'initial_state': dump_declaration(self.initial_state),
            'condition_port': self.condition_port,
            'max_iterations': self.max_iterations,
        }


_ReturnKind: t.TypeAlias = t.Literal['native', 'orm', 'mixed', 'unresolved']


def _classify_return_types(kinds: tuple[type, ...] | None) -> _ReturnKind:
    """Classify declared return types as native values, ORM nodes, a mix, or undecidable."""
    if kinds is None:
        return 'unresolved'
    if len(kinds) == 0 or any(not isinstance(kind, type) or kind is object for kind in kinds):  # type: ignore[redundant-expr]
        return 'unresolved'
    stored = [issubclass(kind, Data) for kind in kinds]
    if all(stored):
        return 'orm'
    if not any(stored):
        return 'native'
    return 'mixed'


def _callee_return(callee: TaskIR | GraphIR) -> tuple[_ReturnKind, LeafPortDeclaration | None]:
    """Return how the callee's single result is declared, with its native contract when native.

    Function-task contracts and graph output hints retain the declared annotation, while the
    stored result declaration alone cannot tell a native ``int`` from an ``Int`` node.
    """
    if isinstance(callee, TaskIR):
        spec = callee.process_class.spec()
        if isinstance(spec, TaskProcessSpec):
            try:
                declared = spec.output_contract.select(callee.result_port)
            except KeyError:
                return 'unresolved', None
            if not isinstance(declared, LeafPortDeclaration):
                return 'unresolved', None
            kind = _classify_return_types(declared.types)
            element = replace(declared, types=tuple(dict.fromkeys(declared.types or ()))) if kind == 'native' else None
            return kind, element
        if callee.declared_outputs.fields:
            declared = callee.result_declaration
            return (_classify_return_types(declared.types if isinstance(declared, LeafPortDeclaration) else None), None)
        # A process task such as a work chain only exposes stored nodes.
        return 'orm', None
    hints = callee.output_typehints.get(callee.result_port)
    declared = callee.result_declaration
    if hints is None or not isinstance(declared, LeafPortDeclaration):
        return 'unresolved', None
    kind = _classify_return_types(hints)
    element = replace(declared, types=tuple(dict.fromkeys(hints))) if kind == 'native' else None
    return kind, element


def _unsupported_native_enum_types(declaration: PortDeclaration) -> tuple[type, ...]:
    """Return declared `Enum` types whose members a native `orm.List`/`orm.Dict` result cannot store.

    Enum returns are stored as `EnumData` nodes, while the native collector stores the plain values
    unwrapped from item outputs; plain enum members are not cleaned to a storable native value.
    """

    def declared_enum_types(current: PortDeclaration) -> Iterator[type]:
        if isinstance(current, PortNamespaceDeclaration):
            for _, member in current.fields:
                yield from declared_enum_types(member)
            return
        yield from (kind for kind in current.types or () if issubclass(kind, Enum))
        if current.element is not None:
            yield from declared_enum_types(current.element)

    return tuple(dict.fromkeys(declared_enum_types(declaration)))


@dataclass(frozen=True, kw_only=True)
class MapCall(ProcessCall):
    """A fan-out call of one unary task or graph, repeated as a child process per collection element.

    The ``collection`` input receives a `DataList` or `list[T]` wire, or a `DataDict` or
    `dict[str, T]` wire, and ``callee`` holds the mapped task or graph. ``container`` records the
    lowered collection kind. A native collection mapped to a native return exposes a
    ``list[U]`` or ``dict[str, U]`` wire; every other map exposes the owned container.
    The scheduler dispatches one child per element plus a collector calculation that creates the
    result container; the graph itself only returns that existing container.
    """

    KIND: t.ClassVar[_StepKind] = 'map'
    callee: TaskIR | GraphIR
    container: MapContainer
    # Lowering records the inferred result representation, which the stored callee and
    # container alone cannot reconstruct; omitted map descriptors mean an owned result.
    native_result: bool = False

    def __post_init__(self) -> None:
        """Reject maps of a callable that is not unary with one output."""
        if (reason := self.callee_shape_error(self.callee, f'the callable of map `{self.name}`')) is not None:
            msg = f'{reason}.'
            raise GraphTypeCheckError(msg)
        if self.native_result:
            kind, element = _callee_return(self.callee)
            if kind != 'native':
                msg = f'map `{self.name}` records a native result but its callable does not declare a native return.'
                raise GraphTypeCheckError(msg)
            declaration = element if element is not None else self.callee.result_declaration
            if unsupported := _unsupported_native_enum_types(declaration):
                names = ', '.join(f'`{kind.__name__}`' for kind in unsupported)
                stored = 'List' if self.container is MapContainer.LIST else 'Dict'
                msg = (
                    f'map `{self.name}` cannot collect {names} into a native `orm.{stored}` result because '
                    + '`Enum` members cannot be stored as native values; declare the callable return as '
                    + '`EnumData` or map over an owned container instead'
                )
                raise GraphTypeCheckError(msg)

    @staticmethod
    def callee_shape_error(callee: TaskIR | GraphIR, name: str) -> str | None:
        """Return why a callable cannot be mapped, naming it as ``name``, or `None` for a unary single-output one."""
        if MapCall.declares_failures(callee):
            return (
                f'`parallel_map` cannot map {name} yet: it declares failures with `Result`; '
                + 'map a task without declared failures instead'
            )
        fields = callee.input_declaration.fields
        if len(fields) != 1 or not isinstance(fields[0][1], LeafPortDeclaration):
            return (
                'maps wire one element into one input, so the callable takes exactly one input; '
                + f'{name} must declare exactly one input (a data port, not a namespace)'
            )
        if not callee.result_port or not isinstance(callee.result_declaration, LeafPortDeclaration):
            return (
                'maps collect one output per element into the result container, so the callable returns exactly '
                + f'one value; {name} must declare a single output; map a unary task or graph with one output instead'
            )
        return None

    @staticmethod
    def declares_failures(callee: TaskIR | GraphIR) -> bool:
        """Return whether a callable declares failures, which maps do not handle per item yet."""
        return isinstance(callee, TaskIR) and bool(callee.exit_codes or callee.error_enums)

    @property
    def item_input_name(self) -> str:
        """Return the name of the single callee input that receives each member."""
        return self.callee.input_declaration.fields[0][0]

    @property
    def item_declaration(self) -> LeafPortDeclaration:
        """Return the contract of the single callee input that receives each member."""
        declaration = self.callee.input_declaration.fields[0][1]
        assert isinstance(declaration, LeafPortDeclaration)
        return declaration

    def item_call(self) -> TaskCall | GraphCall:
        """Return the process call dispatching the mapped callee for one element.

        Every item shares the map's name, which keys its `runtime_config` like loop iterations share
        their body placements; each item dispatches under its own call-link label. Items always
        dispatch concurrently, like calls in a `dataflow()` block.
        """
        if isinstance(self.callee, TaskIR):
            return TaskCall(id=self.id, name=self.name, spec=self.callee, parallel=True)
        return GraphCall(id=self.id, name=self.name, body=self.callee, parallel=True)

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Return the collection input contract, whose members feed the single callee input."""
        collection = LeafPortDeclaration(types=self.container.collection_types, element=self.item_declaration)
        return (PortNamespaceDeclaration(fields=(('collection', collection),)),)

    @override
    def input_ports(self) -> tuple[PortNamespace, ...]:
        """Return the collection input accepting the lowered container kind."""
        namespace = PortNamespace('inputs')
        namespace['collection'] = InputPort('collection', valid_type=self.container.collection_types)
        return (namespace,)

    @property
    @override
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Describe the result wire: a native collection for a native result, else the owned container."""
        if not self.native_result:
            return super().output_declaration
        kind, element = _callee_return(self.callee)
        assert kind == 'native' and element is not None
        # Like every process output declaration, this describes the stored node; the native
        # member contract rides on `element`, so loop and branch outputs keep a node-backed type.
        result_type = List if self.container is MapContainer.LIST else Dict
        leaf = LeafPortDeclaration(types=(result_type,), element=element)
        return PortNamespaceDeclaration(fields=(('result', leaf),))

    @override
    def output_ports(self) -> PortNamespace:
        """Return the single result container of the lowered collection kind."""
        namespace = PortNamespace('outputs')
        if self.native_result:
            # The collector stores a native collection as an `orm.List` or `orm.Dict` node.
            valid: type[Data] = List if self.container is MapContainer.LIST else Dict
        else:
            valid = self.container.result_type
        namespace['result'] = OutputPort('result', valid_type=valid)
        return namespace

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with its mapped callee, container kind, and recorded native result."""
        callee = {'spec': self.callee.to_dict()} if isinstance(self.callee, TaskIR) else {'body': self.callee.to_dict()}
        data = {**super().to_dict(), **callee, 'container': self.container.value}
        if self.native_result:
            data['native_result'] = True
        return data


@dataclass(frozen=True, kw_only=True)
class ExprStep(GraphStep):
    """An expression the scheduler evaluates without launching a child process."""

    KIND: t.ClassVar[_StepKind] = 'expression'
    expression: ValueExpr
    input_type: NamespaceType = field(default_factory=NamespaceType)

    def __post_init__(self) -> None:
        """Reject invalid expressions before adding the step to a graph."""
        _ = self._result_type

    @cached_property
    def _result_type(self) -> LeafType:
        """Infer the type of the result from the expression and its inputs."""
        return infer_expression(self.expression, self.input_type)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the native type of the ``result`` slot."""
        return NamespaceType(fields=(('result', self._result_type),))

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with its serializable expression and contracts."""
        return {
            **super().to_dict(),
            'expression': dump_expression(self.expression),
            'input_type': dump_declaration(required_declaration(self.input_type)),
        }


def helper_result_type(spec: TaskIR) -> LeafType:
    """Return the type of the plain value that the function of a helper task returns.

    :param spec: the task declaration of the helper function.
    :raises GraphTypeCheckError: if the declaration holds no task function, or the function returns no
        single value or a stored node type.
    """
    process_spec = spec.process_class.spec()
    if not isinstance(process_spec, TaskProcessSpec):
        msg = f'helper `{spec.identifier}` must be a task function; `CalcJob` and `WorkChain` tasks run as processes.'
        raise GraphTypeCheckError(msg)
    fields = dict(process_spec.output_contract.fields)
    result = fields.get(Process.SINGLE_OUTPUT_LINKNAME)
    if spec.exit_codes or len(fields) != 1 or not isinstance(result, LeafPortDeclaration):
        msg = (
            f'helper `{spec.identifier}` must return one plain value; '
            'return named outputs or a `Result` from a task without `helper=True`.'
        )
        raise GraphTypeCheckError(msg)
    if stored := _stored_node_types(result):
        names = ', '.join(f'`{kind.__name__}`' for kind in stored)
        msg = (
            f'helper `{spec.identifier}` returns the stored node type {names}, but a helper result is a plain '
            'Python value without a node; return the native value, or drop `helper=True` to store the result '
            'as a task output.'
        )
        raise GraphTypeCheckError(msg)
    narrowed: PortDeclaration | None = declaration_at(spec.declared_outputs, Process.SINGLE_OUTPUT_LINKNAME)
    if isinstance(narrowed, LeafPortDeclaration) and narrowed.types is not None:
        # An open TypeVar has no declared runtime types; only infer types with an unambiguous stored counterpart.
        native_types: tuple[type, ...] = result.types or tuple(_NATIVE_TYPES.values())
        matching: tuple[type, ...] = tuple(
            kind for kind in native_types if any(node in narrowed.types for node in _infer_node_types(kind))
        )
        if matching:
            result = replace(result, types=matching)
    return value_type_of(result)


def _stored_node_types(declaration: PortDeclaration) -> tuple[type[Data], ...]:
    """Return the `Data` subclasses a declaration admits, including those of its members and fields."""
    if isinstance(declaration, PortNamespaceDeclaration):
        return tuple(kind for _, child in declaration.fields for kind in _stored_node_types(child))
    own = tuple(kind for kind in declaration.types or () if issubclass(kind, Data))
    members = _stored_node_types(declaration.element) if declaration.element is not None else ()
    return (*own, *members)


@dataclass(frozen=True, kw_only=True)
class HelperCall(GraphStep):
    """A helper function the scheduler calls without launching a process.

    Like an `ExprStep`, a helper records no node and holds its plain Python result in the run state.
    Its function travels as the executor payload of `spec`, like the function of a task call.
    """

    KIND: t.ClassVar[_StepKind] = 'helper'
    spec: TaskIR

    def __post_init__(self) -> None:
        """Reject a helper function without a single plain result before adding the step to a graph."""
        _ = self._result_type

    @cached_property
    def _result_type(self) -> LeafType:
        """Return the plain value type of the function result."""
        return helper_result_type(self.spec)

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Return the input contract of the helper function."""
        return (self.spec.input_declaration,)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the plain value type of the ``result`` slot."""
        return NamespaceType(fields=(('result', self._result_type),))

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with the task declaration of its function."""
        return {**super().to_dict(), 'spec': self.spec.to_dict()}


@dataclass(frozen=True, kw_only=True)
class TaskCall(ProcessCall):
    """A decorated task function dispatched as one child process."""

    KIND: t.ClassVar[_StepKind] = 'process'
    spec: TaskIR
    catch: bool = False

    def __post_init__(self) -> None:
        if self.catch and not self.spec.exit_codes:
            msg = 'a task call may only catch declared failures.'
            raise GraphTypeCheckError(msg)

    @property
    @override
    def input_declarations(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Return the fixed input contract of the task process."""
        return (self.spec.input_declaration,)

    @override
    def input_ports(self) -> tuple[PortNamespace, ...]:
        """Return the fixed input contracts of the task process."""
        return (self.spec.inputs,)

    @override
    def output_ports(self) -> PortNamespace:
        """Return the outputs visible to callers of this step."""
        if not self.spec.exit_codes:
            return self.spec.outputs
        ports = _output_port('outputs', self.output_declaration)
        assert isinstance(ports, PortNamespace)
        return ports

    @cached_property
    def success_declaration(self) -> PortNamespaceDeclaration:
        """Describe the child's successful outputs at their original paths."""
        if not self.spec.exit_codes:
            return self.spec.output_declaration
        spec = self.spec.process_class.spec()
        if isinstance(spec, TaskProcessSpec):
            value = self.spec.output_declaration.select('value')
            required = spec.output_contract.select('value').required
            return PortNamespaceDeclaration(fields=(('value', replace(value, required=required)),))
        ports = _static_outputs(self.spec.process_class, self.spec.declared_outputs)
        declaration = _declaration_from_port(ports)
        assert isinstance(declaration, PortNamespaceDeclaration)
        return declaration

    @property
    def success_port(self) -> str:
        """Return the original port for the success value, or the whole namespace."""
        if self.spec.exit_codes and isinstance(self.spec.process_class.spec(), TaskProcessSpec):
            return 'value'
        fields = self.success_declaration.fields
        if len(fields) == 1 and isinstance(fields[0][1], LeafPortDeclaration):
            return fields[0][0]
        return ''

    @property
    @override
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Expose the success outputs, or the optional value/error pair when catching."""
        success = self.success_declaration
        if not self.catch:
            return success
        value = success.select(self.success_port) if self.success_port else success
        error = self.spec.output_declaration.select('error')
        return PortNamespaceDeclaration(fields=(('value', replace(value, required=False)), ('error', error)))

    @property
    def result_port(self) -> str:
        """Return the call's value path, or the whole pair for a caught call."""
        return '' if self.catch else self.success_port

    @property
    def result_declaration(self) -> PortDeclaration:
        """Describe the value bound by invoking the task."""
        return self.output_declaration.select(self.result_port) if self.result_port else self.output_declaration

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with its task declaration and failure policy."""
        data = {**super().to_dict(), 'spec': self.spec.to_dict()}
        if self.catch:
            data['catch'] = True
        return data


OutputTree: t.TypeAlias = 'Endpoint | dict[str, OutputTree]'
"""A leaf endpoint or a nested mapping of those regrouping existing nodes."""


# Retain the former names for callers of the IR module.
ProcessTask = TaskCall
SubgraphTask = GraphCall


def _output_port(name: str, declaration: PortDeclaration) -> OutputPort | PortNamespace:
    if isinstance(declaration, LeafPortDeclaration):
        return OutputPort(name, valid_type=declaration.types, required=declaration.required)
    namespace = PortNamespace(name, required=declaration.required)
    for key, child in declaration.fields:
        namespace[key] = _output_port(key, child)
    return namespace


@dataclass(frozen=True)
class GraphIR:
    """A static graph template, with fixed inputs and nested outputs regrouping nodes."""

    steps: tuple[GraphStep, ...]
    input_declaration: PortNamespaceDeclaration
    dependencies: tuple[Dependency | OrderDependency, ...] = ()
    outputs: dict[str, OutputTree] = field(default_factory=dict)
    identifier: str | None = None
    version: str = _GRAPH_IR_VERSION
    output_typehints: dict[str, tuple[type, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Imported here: validation reads this module's port helpers at runtime.
        from aiida.engine.processes.graphs.validate import validate_graph

        for step in self.steps:
            _decode_step_id(step.id)
        # Keep boundary bindings first, as in the stored representation and input assembly.
        boundary = sorted(
            (edge for edge in self.dependencies if isinstance(edge, Dependency) and edge.source is Source.GRAPH_INPUT),
            key=lambda edge: edge.source_port,
        )
        internal = (edge for edge in self.dependencies if edge.source is not Source.GRAPH_INPUT)
        object.__setattr__(self, 'dependencies', (*boundary, *internal))
        validate_graph(self)

    @property
    def input_names(self) -> tuple[str, ...]:
        """Return the declared graph inputs, including inputs not connected to a step."""
        return tuple(name for name, _ in self.input_declaration.fields)

    @property
    def step_names(self) -> tuple[str, ...]:
        """Return the step names in declaration order."""
        return tuple(step.name for step in self.steps)

    @cached_property
    def _steps_by_id(self) -> dict[StepId, GraphStep]:
        return {step.id: step for step in self.steps}

    def step(self, reference: StepId | str) -> GraphStep:
        """Look up a step by ID or by an unambiguous label."""
        if not isinstance(reference, str):
            return self._steps_by_id[reference]
        matches = [step for step in self.steps if step.name == reference]
        if len(matches) == 1:
            return matches[0]
        if matches:
            msg = f'multiple steps labeled `{reference}`; use a step ID.'
        else:
            msg = f'no step labeled `{reference}` in this graph.'
        raise KeyError(msg)

    def build_input_namespace(self) -> PortNamespace:
        """Build process ports from the graph input declaration."""
        namespace = _port_for_declaration('inputs', self.input_declaration)
        assert isinstance(namespace, PortNamespace)
        return namespace

    @property
    def result_port(self) -> str:
        """Return the single output port, or `''` when there is not exactly one."""
        return next(iter(self.outputs)) if len(self.outputs) == 1 else ''

    @property
    def result_declaration(self) -> PortDeclaration:
        """Return the single result contract or the whole result namespace."""
        declaration = self.output_declaration
        return declaration.select(self.result_port) if self.result_port else declaration

    @property
    def region_output_declaration(self) -> PortNamespaceDeclaration:
        """Describe carried bindings, preserving native values and stored nodes."""
        return PortNamespaceDeclaration(
            fields=tuple((name, self._output_binding(tree, name)) for name, tree in self.outputs.items())
        )

    @property
    def output_declaration(self) -> PortNamespaceDeclaration:
        """Describe the stored nodes exposed at a graph process boundary."""
        return PortNamespaceDeclaration(
            fields=tuple((name, self._process_output_binding(tree, name)) for name, tree in self.outputs.items())
        )

    def build_output_namespace(self) -> PortNamespace:
        """Validate and adapt stored output bindings to the process boundary."""
        from aiida.engine.processes.graphs.validate import validate_process_boundary

        validate_process_boundary(self)
        namespace = _output_port('outputs', self.output_declaration)
        assert isinstance(namespace, PortNamespace)
        return namespace

    def _output_binding(self, source: OutputTree, path: str) -> PortDeclaration:
        if isinstance(source, dict):
            return PortNamespaceDeclaration(
                fields=tuple((name, self._output_binding(child, f'{path}.{name}')) for name, child in source.items())
            )
        step = None
        origin: PortDeclaration | ValueType | None
        if source.step is None:
            origin = declaration_at(self.input_declaration, source.port)
        else:
            try:
                step = self.step(source.step)
            except KeyError as exception:
                msg = f'graph output `{path}` refers to unknown step `{source.step}`.'
                raise GraphTypeCheckError(msg) from exception
            origin = output_binding_at(step, source.port)
        if not isinstance(origin, (LeafPortDeclaration, LeafType)):
            msg = f'graph output `{path}` must reference a declared leaf.'
            raise GraphTypeCheckError(msg)
        types: tuple[type, ...] | None = origin.types
        present: bool = isinstance(origin, LeafType) or origin.required
        required: bool = present and (step is not None if types is None else type(None) not in types)
        element = origin.element
        if isinstance(element, (LeafType, NamespaceType)):
            element = required_declaration(element)
        return LeafPortDeclaration(types=types, required=required, element=element)

    def _process_output_binding(self, source: OutputTree, path: str) -> PortDeclaration:
        if isinstance(source, dict):
            return PortNamespaceDeclaration(
                fields=tuple(
                    (name, self._process_output_binding(child, f'{path}.{name}')) for name, child in source.items()
                )
            )
        origin: PortDeclaration = self._output_binding(source, path)
        assert isinstance(origin, LeafPortDeclaration)
        types: tuple[type, ...] | None = origin.types
        step: GraphStep | None = self.step(source.step) if source.step is not None else None
        if isinstance(step, HelperCall):
            msg = (
                f'graph output `{path}` holds the plain Python result of helper `{step.name}`, which has no node; '
                'pass it to a task to store it, or drop `helper=True` from the helper.'
            )
            raise GraphTypeCheckError(msg)
        if isinstance(step, (ExprStep, BranchControl, LoopControl)) and (
            not types or not all(issubclass(kind, Data) or kind is type(None) for kind in types)
        ):
            if isinstance(step, ExprStep):
                msg = (
                    f'graph output `{path}` is computed by an expression, which has no stored node; '
                    'pass it to a task to store it.'
                )
            else:
                msg = (
                    f'graph output `{path}` cannot return a plain Python value from {step.kind} `{step.name}`; '
                    'return a stored node from a task.'
                )
            raise GraphTypeCheckError(msg)
        top: str = path.split('.', maxsplit=1)[0]
        if hint := self.output_typehints.get(top):
            types = tuple(kind for declared in hint for kind in _infer_node_types(declared))
        elif step is None:
            types = tuple(kind for declared in types or () for kind in _infer_node_types(declared))
        return replace(origin, types=types or (Data,))

    def incoming(self, step_id: StepId, *, inputs: Collection[str] | None = None) -> Iterator[Dependency]:
        """Iterate over incoming value bindings, optionally filtering by top-level input name."""
        for edge in self.dependencies:
            if isinstance(edge, Dependency) and edge.target == step_id:
                if inputs is None or edge.target_port.partition('.')[0] in inputs:
                    yield edge

    def ordering_predecessors(self, step_id: StepId) -> set[StepId]:
        """Return the steps that must finish without supplying an input binding."""
        return {
            edge.source for edge in self.dependencies if isinstance(edge, OrderDependency) and edge.target == step_id
        }

    def predecessors(self, step_id: StepId) -> set[StepId]:
        """Return all possible source steps, including a branch's predicate producer."""
        steps = {
            edge.source
            for edge in self.dependencies
            if edge.target == step_id and edge.source is not Source.GRAPH_INPUT
        }
        step = self.step(step_id)
        if isinstance(step, BranchControl) and isinstance(step.predicate, Endpoint) and step.predicate.step is not None:
            steps.add(step.predicate.step)
        return steps

    def to_dict(self) -> dict[str, t.Any]:
        """Return the graph template without live classes."""
        # The persisted format calls steps 'tasks' and keeps graph-input connections separate.
        inputs: dict[str, list[list[StepId | str]]] = {name: [] for name in self.input_names}
        dependencies = []
        for edge in self.dependencies:
            if isinstance(edge, Dependency) and edge.source is Source.GRAPH_INPUT:
                inputs.setdefault(edge.source_port, []).append([edge.target, edge.target_port])
            else:
                dependencies.append(edge.to_dict())
        return {
            'tasks': [step.to_dict() for step in self.steps],
            'dependencies': dependencies,
            'inputs': inputs,
            'outputs': {name: _dump_output_tree(source) for name, source in self.outputs.items()},
            'identifier': self.identifier,
            'version': self.version,
            'input_namespace': dump_declaration(self.input_declaration),
            'output_typehints': {
                name: [None if kind is type(None) else get_object_loader().identify_object(kind) for kind in kinds]
                for name, kinds in self.output_typehints.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> GraphIR:
        """Rebuild a graph template from its serialized form."""
        _require_version(data.get('version'), _GRAPH_IR_VERSION, 'graph')
        try:
            boundary = load_declaration(data['input_namespace'])
            steps = tuple(GraphStep.from_dict(step) for step in data['tasks'])
        except KeyError as exception:
            msg = f'malformed graph declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception
        if not isinstance(boundary, PortNamespaceDeclaration):
            msg = 'the graph boundary must be a namespace.'
            raise GraphTypeCheckError(msg)
        inputs = data.get('inputs', {})
        expected = {name for name, _ in boundary.fields}
        received = {name.split('.', maxsplit=1)[0] for name in inputs}
        if expected != received:
            msg = (
                'the graph boundary namespace must declare exactly the graph inputs; '
                f'expected {sorted(expected)}, received {sorted(received)}.'
            )
            raise GraphTypeCheckError(msg)
        return cls(
            input_declaration=boundary,
            steps=steps,
            dependencies=(
                *(
                    Dependency(Source.GRAPH_INPUT, _decode_step_id(target), name, port)
                    for name, targets in inputs.items()
                    for target, port in targets
                ),
                *(_load_dependency(edge) for edge in data.get('dependencies', ())),
            ),
            outputs={name: _load_output_tree(source) for name, source in data.get('outputs', {}).items()},
            identifier=data.get('identifier'),
            output_typehints={
                name: tuple(type(None) if kind is None else get_object_loader().load_object(kind) for kind in kinds)
                for name, kinds in data.get('output_typehints', {}).items()
            },
        )
