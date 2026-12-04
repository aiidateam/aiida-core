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
from collections.abc import Mapping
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
    ValueExpr,
    dump_expression,
    infer_expression,
    load_expression,
)
from aiida.engine.processes.graphs.inputs import _port_for_shape, _shape_from_port
from aiida.engine.processes.graphs.shapes import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    ValueType,
    dump_shape,
    load_shape,
    required_shape,
    shape_at,
    shape_for_annotation,
    value_type_at,
    value_type_of,
)
from aiida.engine.processes.ports import (
    InputPort,
    OutputPort,
    PortNamespace,
    _infer_node_types,
    checkpoint_leaves,
)
from aiida.engine.processes.process import Process
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.tasks import TaskProcess

__all__ = (
    'BranchControl',
    'CheckpointTask',
    'Dependency',
    'Endpoint',
    'ExprStep',
    'GraphCall',
    'GraphIR',
    'GraphStep',
    'LoopControl',
    'OutputTree',
    'ProcessCall',
    'ProcessTask',
    'Source',
    'SubgraphTask',
    'TaskCall',
    'TaskIR',
)

_GRAPH_IR_VERSION: t.Final = '0.1'
_TASK_IR_VERSION: t.Final = '0.1'
_CONDITION_PORT: t.Final = 'condition'
_StepKind: t.TypeAlias = t.Literal['process', 'graph', 'branch', 'loop', 'expression', 'checkpoint']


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
    port: InputPort | OutputPort | PortNamespace, shape: PortDeclaration
) -> InputPort | OutputPort | None:
    """Return a copy of a static leaf narrowed to the solved types, or `None` when incompatible."""
    if isinstance(port, PortNamespace) or not isinstance(shape, LeafPortDeclaration) or shape.types is None:
        return None
    existing = port.valid_type
    existing = (existing,) if isinstance(existing, type) else tuple(existing or ())
    if existing and not all(any(issubclass(kind, expected) for expected in existing) for kind in shape.types):
        return None
    narrowed = copy(port)
    narrowed.valid_type = shape.types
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
    for name, shape in declared.fields:
        location = f'{path}.{name}' if path else name
        existing = ports.get(name)
        if isinstance(existing, PortNamespace) and isinstance(shape, PortNamespaceDeclaration):
            closed[name] = _close_dynamic(existing, shape, port_class, location)
            continue
        if existing is not None:
            narrowed = _narrowed_port(existing, shape) if narrow else None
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
        if isinstance(shape, PortNamespaceDeclaration):
            nested = PortNamespace(name, dynamic=True, valid_type=ports.valid_type)
            closed[name] = _close_dynamic(nested, shape, port_class, location)
            continue
        allowed = ports.valid_type
        if allowed is not None and not all(issubclass(kind, allowed) for kind in shape.types or ()):
            msg = f'`{location}` declares types outside those its dynamic namespace accepts: {allowed}.'
            raise GraphTypeCheckError(msg)
        closed[name] = port_class(name, valid_type=shape.types, required=True)
    if ports.dynamic and not added:
        closed.dynamic = True
        closed.valid_type = ports.valid_type
    return closed


def _helper_ports(ports: PortNamespace, shapes: Mapping[str, PortDeclaration]) -> PortNamespace:
    """Keep process port validation while replacing helper leaves with runtime-only contracts."""
    result = deepcopy(ports)
    for name, shape in shapes.items():
        if name not in result:
            continue
        port = result[name]
        if isinstance(shape, PortNamespaceDeclaration) and isinstance(port, PortNamespace):
            result[name] = _helper_ports(port, dict(shape.fields))
        elif isinstance(shape, LeafPortDeclaration) and isinstance(port, (InputPort, OutputPort)):
            port.durable = False
            port.valid_type = shape.types
            if isinstance(port, InputPort):
                port.non_db = True
    return result


def _static_inputs(process_class: type[Process], declared: PortNamespaceDeclaration) -> PortNamespace:
    """Return the fixed input ports of a task process, rejecting dynamic namespaces."""
    ports = process_class.spec().inputs
    if declared.fields:
        ports = _close_dynamic(ports, declared, InputPort)
    _reject_dynamic_inputs(ports)
    return ports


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
        msg = f'task `{step.name}` declares ports the spec cannot represent.'
        raise GraphTypeCheckError(msg) from exception
    return [
        port for namespace in namespaces if isinstance(port := _port_at(namespace, path), (InputPort, PortNamespace))
    ]


def input_shapes_at(step: GraphStep, path: str) -> tuple[PortDeclaration, ...]:
    """Find the boundary declarations of a dispatched control-flow region."""
    if not path or not isinstance(step, (BranchControl, LoopControl)):
        return ()
    return tuple(shape for namespace in step.input_shapes if (shape := shape_at(namespace, path)) is not None)


def output_binding_at(step: GraphStep, path: str) -> PortDeclaration | ValueType | None:
    """Read a result's declaration, or just its type if it has no port."""
    if isinstance(step, ExprStep):
        return value_type_at(step.output_type, path)
    assert isinstance(step, (ProcessCall, BranchControl, LoopControl))
    return shape_at(step.output_shape, path)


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
    output_elements: tuple[tuple[str, PortDeclaration], ...] = ()
    helper: bool = False
    checkpoint_only: bool = False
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
        output_elements: tuple[tuple[str, PortDeclaration], ...] = (),
        helper: bool = False,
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
            output_elements=output_elements,
            helper=helper,
            checkpoint_only=helper,
        )

    @cached_property
    def process_class(self) -> type[Process]:
        """Return the task process class loaded from its executor reference."""
        return self.executor.load()

    @cached_property
    def execution_process_class(self) -> type[Process]:
        """Use call-site checkpoint ports without changing the shared task process spec."""
        process_class = self.process_class
        if self.helper or not self.checkpoint_only:
            return process_class
        return self._configure_execution_ports(process_class)

    def _configure_execution_ports(self, process_class: type[Process]) -> type[Process]:
        label = process_class.__name__

        def _build_process_label(_self: Process) -> str:
            return label

        # A distinct name forces checkpoint persistence to carry the specialized class to daemon workers.
        configured = t.cast(
            type[Process],
            type(
                f'{label}CheckpointOnly',
                (process_class,),
                {
                    '_spec': deepcopy(process_class.spec()),
                    '__module__': process_class.__module__,
                    '_build_process_label': _build_process_label,
                },
            ),
        )
        for name, port in self.inputs.items():
            configured.spec().inputs[name] = port
        for name, port in self.outputs.items():
            configured.spec().outputs[name] = port
        return configured

    @property
    def helper_process_class(self) -> type[TaskProcess]:
        """Return the function process of a helper, rejecting forged process-class helpers."""
        from aiida.engine.processes.graphs.tasks import TaskProcess

        process_class = self.process_class
        if not issubclass(process_class, TaskProcess):
            msg = 'helper tasks require a plain function task process.'
            raise GraphTypeCheckError(msg)
        return process_class

    @property
    def inputs(self) -> PortNamespace:
        """Return the fixed input ports of the task process."""
        ports = _static_inputs(self.process_class, self.declared_inputs)
        if not self.checkpoint_only:
            return ports
        hints = t.get_type_hints(self.helper_process_class._func, include_extras=True)
        shapes = {name: shape_for_annotation(hint) for name, hint in hints.items() if name != 'return'}
        return _helper_ports(ports, shapes)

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
        if not self.checkpoint_only:
            return ports
        process_class = self.helper_process_class
        annotation = t.get_type_hints(process_class._func, include_extras=True)['return']
        if t.is_typeddict(annotation):
            hints = t.get_type_hints(annotation, include_extras=True)
            shapes = {name: shape_for_annotation(hint) for name, hint in hints.items()}
        elif process_class._named_outputs:
            shape = shape_for_annotation(annotation)
            assert isinstance(shape, PortNamespaceDeclaration)
            shapes = dict(shape.fields)
        else:
            shapes = {next(iter(ports)): shape_for_annotation(annotation)} if ports else {}
        return _helper_ports(ports, shapes)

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
        """Return the fixed input contracts as nested shapes."""
        shape = _shape_from_port(self.inputs)
        assert isinstance(shape, PortNamespaceDeclaration)
        return shape

    @property
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe static output ports including declared collection members."""
        shape = _shape_from_port(self.outputs)
        assert isinstance(shape, PortNamespaceDeclaration)
        if not self.output_elements:
            return shape
        elements = dict(self.output_elements)

        def attach(node: PortDeclaration, path: str) -> PortDeclaration:
            if isinstance(node, LeafPortDeclaration):
                return replace(node, element=elements.get(path))
            return replace(
                node,
                fields=tuple((key, attach(child, f'{path}.{key}' if path else key)) for key, child in node.fields),
            )

        result = attach(shape, '')
        assert isinstance(result, PortNamespaceDeclaration)
        return result

    @property
    def result_shape(self) -> PortDeclaration:
        """Return the result port contracts, or the whole outputs namespace."""
        shape = self.output_shape
        return shape.select(self.result_port) if self.result_port else shape

    def to_dict(self) -> dict[str, t.Any]:
        """Return the task declaration without the live process class."""
        data: dict[str, t.Any] = {'identifier': self.identifier, 'executor': self.executor.to_dict()}
        if self.declared_inputs.fields:
            data['declared_inputs'] = dump_shape(self.declared_inputs)
        if self.declared_outputs.fields:
            data['declared_outputs'] = dump_shape(self.declared_outputs)
        if self.exit_codes:
            data['exit_codes'] = {label: code._asdict() for label, code in self.exit_codes.items()}
        if self.error_enums:
            data['error_enums'] = list(self.error_enums)
        if self.output_elements:
            data['output_elements'] = {path: dump_shape(shape) for path, shape in self.output_elements}
        if self.helper:
            data['helper'] = True
        if self.checkpoint_only != self.helper:
            data['checkpoint_only'] = self.checkpoint_only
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
            output_elements=tuple((path, load_shape(shape)) for path, shape in data.get('output_elements', {}).items()),
            helper=data.get('helper', False),
            checkpoint_only=data.get('checkpoint_only', data.get('helper', False)),
            version=_require_version(data.get('version'), _TASK_IR_VERSION, 'task'),
        )


def _dump_output_tree(source: OutputTree) -> dict[str, t.Any]:
    """Serialize one output leaf or nested mapping, preserving the endpoint shape."""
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
    shape = load_shape(data)
    if not isinstance(shape, PortNamespaceDeclaration):
        msg = 'malformed task declaration; declared ports must form a namespace.'
        raise GraphTypeCheckError(msg)
    return shape


class Source(Enum):
    """A dependency source that is not a step in the graph."""

    GRAPH_INPUT = auto()


@dataclass(frozen=True)
class Endpoint:
    """A task output, or a graph input passed through unchanged."""

    port: str
    task: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        """Return the endpoint as a task name and port pair."""
        return {'task': self.task, 'port': self.port}

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> Endpoint:
        """Rebuild an endpoint from its serialized form."""
        try:
            return cls(task=data['task'], port=data['port'])
        except KeyError as exception:
            msg = f'malformed endpoint declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception


@dataclass(frozen=True)
class Dependency:
    """A value dependency from a graph input or step output to a task input port."""

    source: str | Source
    target: str
    source_port: str
    target_port: str

    def __post_init__(self) -> None:
        # Deserialized data can violate the constructor's annotations.
        if not isinstance(self.source_port, str) or not isinstance(self.target_port, str):  # type: ignore[redundant-expr]
            msg = 'a dependency must name both ports as strings.'  # type: ignore[unreachable]
            raise GraphTypeCheckError(msg)
        if self.source is Source.GRAPH_INPUT and not self.source_port:
            msg = 'a graph-input dependency must name an input port as its source.'
            raise GraphTypeCheckError(msg)

    def to_dict(self) -> dict[str, str | None]:
        """Return the dependency as task and port names."""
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
                source=Source.GRAPH_INPUT if data['source'] is None else data['source'],
                target=data['target'],
                source_port=data['source_port'],
                target_port=data['target_port'],
            )
        except KeyError as exception:
            msg = f'malformed dependency declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception


@dataclass(frozen=True, kw_only=True)
class GraphStep(abc.ABC):
    """A named operation in a graph, with optional directly supplied inputs."""

    KIND: t.ClassVar[_StepKind]
    name: str
    inputs: dict[str, t.Any] = field(default_factory=dict)

    @property
    def kind(self) -> _StepKind:
        """Return the step kind."""
        return self.KIND

    @property
    @abc.abstractmethod
    def output_type(self) -> NamespaceType:
        """Describe the types of named results that can supply dependencies."""

    def to_dict(self) -> dict[str, t.Any]:
        """Return the step without its kind-specific declaration."""
        return {'name': self.name, 'kind': self.kind, 'inputs': deepcopy(self.inputs)}

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> GraphStep:
        """Rebuild the step matching the stored kind."""
        try:
            common = {'name': data['name'], 'inputs': data.get('inputs', {})}
            kind = data.get('kind')
            if kind == 'process':
                return TaskCall(spec=TaskIR.from_dict(data['spec']), **common)
            if kind == 'checkpoint':
                return CheckpointTask(**common)
            if kind == 'expression':
                input_declaration = load_shape(data['input_shape'])
                if not isinstance(input_declaration, PortNamespaceDeclaration):
                    msg = 'an expression step takes a namespace of inputs.'
                    raise GraphTypeCheckError(msg)
                return ExprStep(
                    expression=load_expression(data['expression']),
                    input_type=value_type_of(input_declaration),
                    **common,
                )
            body = GraphIR.from_dict(data['body']) if kind in ('graph', 'branch', 'loop') else None
            if kind == 'graph':
                if body is None:
                    msg = 'malformed graph task declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                return GraphCall(body=body, **common)
            if kind == 'branch':
                if body is None:
                    msg = 'malformed graph task declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                condition_test, condition_member = _branch_condition(data)
                return BranchControl(
                    body=body,
                    otherwise=GraphIR.from_dict(data['otherwise']),
                    condition_port=data.get('condition_port', _CONDITION_PORT),
                    condition_test=condition_test,
                    condition_member=condition_member,
                    **common,
                )
            if kind == 'loop':
                if body is None:
                    msg = 'malformed graph task declaration; missing body.'
                    raise GraphTypeCheckError(msg)
                return LoopControl(
                    body=body,
                    condition_port=data.get('condition_port', _CONDITION_PORT),
                    max_iterations=data['max_iterations'],
                    **common,
                )
        except KeyError as exception:
            msg = f'malformed graph task declaration; missing key {exception}.'
            raise GraphTypeCheckError(msg) from exception
        msg = f'unsupported graph task kind `{kind}`.'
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
        return value_type_of(self.output_shape)

    @property
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe results available from the declared process outputs."""
        shape = _shape_from_port(self.output_ports())
        assert isinstance(shape, PortNamespaceDeclaration)
        return shape


@dataclass(frozen=True, kw_only=True)
class GraphCall(ProcessCall):
    """A graph dispatched once as a child process."""

    KIND: t.ClassVar[_StepKind] = 'graph'
    body: GraphIR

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
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe the results of the called graph."""
        return self.body.output_shape

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the call with the nested template."""
        return {**super().to_dict(), 'body': self.body.to_dict()}


@dataclass(frozen=True, kw_only=True)
class BranchControl(GraphStep):
    """A condition dispatching exactly one of two nested templates.

    The stored ``condition_port`` key names a scheduler binding, not an input of either arm.
    ``condition_test`` records how the condition
    selects a side: truthiness, a presence test against `None`, or an identity
    test against one declared error member, named by ``condition_member`` as an
    enum identifier and member name pair.
    """

    KIND: t.ClassVar[_StepKind] = 'branch'
    body: GraphIR
    condition_port: str = _CONDITION_PORT
    otherwise: GraphIR
    condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
    condition_member: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        """Reject unknown condition tests and member tests without exactly one error member."""
        if self.condition_test not in ('truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'):
            msg = f'unsupported branch condition test `{self.condition_test}`.'
            raise GraphTypeCheckError(msg)
        if (self.condition_test in ('is_member', 'is_not_member')) != (self.condition_member is not None):
            msg = 'member tests need exactly one declared error member.'
            raise GraphTypeCheckError(msg)

    @property
    def branches(self) -> tuple[GraphIR, ...]:
        """Return the branch bodies, taken side first."""
        return self.body, self.otherwise

    @property
    def input_shapes(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Describe the bindings consumed by either arm, excluding the condition."""
        return tuple(branch.input_declaration for branch in self.branches)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the value types of the merged bindings."""
        return value_type_of(self.output_shape)

    @property
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe the merged bindings; both bodies must agree on their contract."""
        return self.body.output_shape

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with both side templates and the condition port."""
        return {
            **super().to_dict(),
            'body': self.body.to_dict(),
            'condition_port': self.condition_port,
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
    condition_port: str = _CONDITION_PORT
    max_iterations: int = 1000

    @property
    def input_shapes(self) -> tuple[PortNamespaceDeclaration, ...]:
        """Describe the initial bindings captured by the loop body."""
        return (self.body.input_declaration,)

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return the value types of the carried bindings."""
        return value_type_of(self.output_shape)

    @property
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe the bindings available once iteration stops."""
        return self.body.output_shape

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the region and its iteration rule."""
        return {
            **super().to_dict(),
            'body': self.body.to_dict(),
            'condition_port': self.condition_port,
            'max_iterations': self.max_iterations,
        }


@dataclass(frozen=True, kw_only=True)
class ExprStep(GraphStep):
    """A pure expression evaluated inline by the scheduler, never as a child process."""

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
            # The template format predates type-only expression slots.
            'input_shape': dump_shape(required_shape(self.input_type)),
        }


@dataclass(frozen=True, kw_only=True)
class CheckpointTask(GraphStep):
    """A scheduler boundary that persists progress without dispatching a child."""

    KIND: t.ClassVar[_StepKind] = 'checkpoint'

    @property
    @override
    def output_type(self) -> NamespaceType:
        """Return no value types: the boundary carries ordering only."""
        return NamespaceType()


@dataclass(frozen=True, kw_only=True)
class TaskCall(ProcessCall):
    """A decorated task function dispatched as one child process."""

    KIND: t.ClassVar[_StepKind] = 'process'
    spec: TaskIR

    @override
    def input_ports(self) -> tuple[PortNamespace, ...]:
        """Return the fixed input contracts of the task process."""
        return (self.spec.inputs,)

    @override
    def output_ports(self) -> PortNamespace:
        """Return the static outputs of the task process."""
        return self.spec.outputs

    @property
    @override
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe the task result, including any collection member contracts."""
        return self.spec.output_shape

    @override
    def to_dict(self) -> dict[str, t.Any]:
        """Return the step with its task declaration."""
        return {**super().to_dict(), 'spec': self.spec.to_dict()}


OutputTree: t.TypeAlias = 'Endpoint | dict[str, OutputTree]'
"""A leaf endpoint or a nested mapping of those regrouping existing nodes."""


# Retain the former names for callers of the IR module.
ProcessTask = TaskCall
SubgraphTask = GraphCall


def _output_port(name: str, shape: PortDeclaration) -> OutputPort | PortNamespace:
    if isinstance(shape, LeafPortDeclaration):
        port = OutputPort(name, valid_type=shape.types, required=shape.required)
        port.durable = shape.durable
        return port
    namespace = PortNamespace(name, required=shape.required)
    for key, child in shape.fields:
        namespace[key] = _output_port(key, child)
    return namespace


@dataclass(frozen=True)
class GraphIR:
    """A static graph template, with fixed inputs and nested outputs regrouping nodes."""

    steps: tuple[GraphStep, ...]
    input_declaration: PortNamespaceDeclaration
    dependencies: tuple[Dependency, ...] = ()
    outputs: dict[str, OutputTree] = field(default_factory=dict)
    identifier: str | None = None
    version: str = _GRAPH_IR_VERSION
    output_typehints: dict[str, tuple[type, ...]] = field(default_factory=dict)
    checkpoint_outputs: tuple[str, ...] = ()
    helper: bool = False

    def __post_init__(self) -> None:
        if self.helper:
            for step in self.steps:
                if isinstance(step, TaskCall) and step.spec.helper:
                    continue
                if isinstance(step, GraphCall) and step.body.helper:
                    continue
                msg = f'helper graph `{self.identifier}` cannot contain non-helper or control-flow step `{step.name}`.'
                raise GraphTypeCheckError(msg)
        # Imported here: validation reads this module's port helpers at runtime.
        from aiida.engine.processes.graphs.validate import validate_graph

        # Keep boundary bindings first, as in the stored representation and input assembly.
        boundary = sorted(
            (edge for edge in self.dependencies if edge.source is Source.GRAPH_INPUT),
            key=lambda edge: edge.source_port,
        )
        internal = (edge for edge in self.dependencies if isinstance(edge.source, str))
        object.__setattr__(self, 'dependencies', (*boundary, *internal))
        validate_graph(self)

    @property
    def input_names(self) -> tuple[str, ...]:
        """Return the declared graph inputs, including inputs not connected to a step."""
        return tuple(name for name, _ in self.input_declaration.fields)

    @property
    def task_names(self) -> tuple[str, ...]:
        """Return the step names in declaration order."""
        return tuple(task.name for task in self.steps)

    def task(self, name: str) -> GraphStep:
        """Return the step with one name, or raise `KeyError`."""
        for task in self.steps:
            if task.name == name:
                return task
        msg = f'no task named `{name}` in this graph.'
        raise KeyError(msg)

    def build_input_namespace(self) -> PortNamespace:
        """Construct process ports for the declared graph input shape."""
        namespace = _port_for_shape('inputs', self.input_declaration)
        assert isinstance(namespace, PortNamespace)
        return namespace

    @property
    def result_port(self) -> str:
        """Return the single output port, or `''` when there is not exactly one."""
        return next(iter(self.outputs)) if len(self.outputs) == 1 else ''

    @property
    def result_shape(self) -> PortDeclaration:
        """Return the single result contract or the whole result namespace."""
        shape = self.output_shape
        return shape.select(self.result_port) if self.result_port else shape

    @property
    def output_shape(self) -> PortNamespaceDeclaration:
        """Describe the bindings exposed by this graph without constructing process ports."""
        return PortNamespaceDeclaration(
            fields=tuple((name, self._output_binding(tree, name)) for name, tree in self.outputs.items())
        )

    def build_output_namespace(self) -> PortNamespace:
        """Adapt the graph's stored output bindings to the process boundary."""
        namespace = _output_port('outputs', self.output_shape)
        assert isinstance(namespace, PortNamespace)
        if self.identifier is not None:
            undeclared = set(checkpoint_leaves(namespace)) - set(self.checkpoint_outputs)
            if undeclared:
                msg = f'graph outputs {sorted(undeclared)} cannot wire a checkpoint-only value to a durable port.'
                raise GraphTypeCheckError(msg)
        for path in self.checkpoint_outputs:
            port = _port_at(namespace, path)
            if isinstance(port, OutputPort):
                port.durable = False
                port.required = False
        return namespace

    @cached_property
    def has_checkpoint_ports(self) -> bool:
        """Whether this template or any nested step uses checkpoint-only ports."""
        if self.checkpoint_outputs or next(checkpoint_leaves(self.build_input_namespace()), None) is not None:
            return True
        for step in self.steps:
            if isinstance(step, ProcessCall):
                if next(checkpoint_leaves(step.output_ports()), None) is not None:
                    return True
            if isinstance(step, GraphCall) and step.body.has_checkpoint_ports:
                return True
            if isinstance(step, BranchControl) and (
                step.body.has_checkpoint_ports or step.otherwise.has_checkpoint_ports
            ):
                return True
            if isinstance(step, LoopControl) and step.body.has_checkpoint_ports:
                return True
        return False

    def _output_binding(self, source: OutputTree, path: str) -> PortDeclaration:
        if isinstance(source, dict):
            return PortNamespaceDeclaration(
                fields=tuple((name, self._output_binding(child, f'{path}.{name}')) for name, child in source.items())
            )
        step = None
        origin: PortDeclaration | ValueType | None
        if source.task is None:
            origin = shape_at(self.input_declaration, source.port)
        else:
            try:
                step = self.task(source.task)
            except KeyError as exception:
                msg = f'graph output `{path}` refers to unknown task `{source.task}`.'
                raise GraphTypeCheckError(msg) from exception
            origin = output_binding_at(step, source.port)
        if not isinstance(origin, (LeafPortDeclaration, LeafType)):
            msg = f'graph output `{path}` must reference a declared leaf.'
            raise GraphTypeCheckError(msg)
        types = origin.types
        if isinstance(step, ExprStep) and (
            not types or not all(issubclass(kind, Data) or kind is type(None) for kind in types)
        ):
            msg = f'graph output `{path}` cannot return a plain Python value; return a stored node from a task.'
            raise GraphTypeCheckError(msg)
        present = isinstance(origin, LeafType) or origin.required
        required = present and (step is not None if types is None else type(None) not in types)
        top = path.split('.', maxsplit=1)[0]
        if isinstance(origin, LeafPortDeclaration) and not origin.durable:
            types = types or ()
        elif hint := self.output_typehints.get(top):
            types = tuple(kind for declared in hint for kind in _infer_node_types(declared))
        elif step is None:
            types = tuple(kind for declared in types or () for kind in _infer_node_types(declared))
        element = origin.element
        if isinstance(element, (LeafType, NamespaceType)):
            element = required_shape(element)
        durable = origin.durable if isinstance(origin, LeafPortDeclaration) else True
        return LeafPortDeclaration(types=types or (Data,), required=required, element=element, durable=durable)

    def predecessors(self, name: str) -> set[str]:
        """Return the tasks one step directly depends on."""
        return {edge.source for edge in self.dependencies if edge.target == name and isinstance(edge.source, str)}

    def to_dict(self) -> dict[str, t.Any]:
        """Return the graph template without live classes."""
        # The persisted format keeps graph-input connections separate from step dependencies.
        inputs: dict[str, list[list[str]]] = {name: [] for name in self.input_names}
        dependencies = []
        for edge in self.dependencies:
            if edge.source is Source.GRAPH_INPUT:
                inputs.setdefault(edge.source_port, []).append([edge.target, edge.target_port])
            else:
                dependencies.append(edge.to_dict())
        return {
            'tasks': [task.to_dict() for task in self.steps],
            'dependencies': dependencies,
            'inputs': inputs,
            'outputs': {name: _dump_output_tree(source) for name, source in self.outputs.items()},
            'identifier': self.identifier,
            'version': self.version,
            'input_namespace': dump_shape(self.input_declaration),
            **({'checkpoint_outputs': list(self.checkpoint_outputs)} if self.checkpoint_outputs else {}),
            **({'helper': True} if self.helper else {}),
            'output_typehints': {
                name: [None if kind is type(None) else get_object_loader().identify_object(kind) for kind in kinds]
                for name, kinds in self.output_typehints.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, t.Any]) -> GraphIR:
        """Rebuild a graph template from its serialized form."""
        version = _require_version(data.get('version'), _GRAPH_IR_VERSION, 'graph')
        try:
            boundary = load_shape(data['input_namespace'])
            steps = tuple(GraphStep.from_dict(task) for task in data['tasks'])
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
                    Dependency(Source.GRAPH_INPUT, target, name, port)
                    for name, targets in inputs.items()
                    for target, port in targets
                ),
                *(Dependency.from_dict(edge) for edge in data.get('dependencies', ())),
            ),
            outputs={name: _load_output_tree(source) for name, source in data.get('outputs', {}).items()},
            identifier=data.get('identifier'),
            version=version,
            checkpoint_outputs=tuple(data.get('checkpoint_outputs', ())),
            helper=data.get('helper', False),
            output_typehints={
                name: tuple(type(None) if kind is None else get_object_loader().load_object(kind) for kind in kinds)
                for name, kinds in data.get('output_typehints', {}).items()
            },
        )
