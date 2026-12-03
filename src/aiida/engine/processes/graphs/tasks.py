###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Task construction shared by source declarations and their process runtime."""

from __future__ import annotations

import functools
import inspect
import typing as t
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import UnionType

from typing_extensions import is_typeddict

from aiida.common.exceptions import GraphError, GraphTypeCheckError, GraphValidationError
from aiida.common.extendeddicts import AttributesFrozendict
from aiida.common.lang import override
from aiida.common.links import validate_link_label
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.calcjobs import CalcJob
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.functions import FunctionProcessBase, P, ProcessFunctionType, process_function
from aiida.engine.processes.generic.ports import UNSPECIFIED, Port
from aiida.engine.processes.graphs.ir import TaskIR, TypevarPositions
from aiida.engine.processes.graphs.results import Err, Ok, Result, _error_contract, _error_types, _result_contract
from aiida.engine.processes.graphs.shapes import (
    LeafPortDeclaration,
    PortDeclaration,
    PortNamespaceDeclaration,
    _expanded_annotation,
    _forward_marker,
    _is_type_var,
    shape_for_annotation,
)
from aiida.engine.processes.port_model import (
    _as_port_model,
    _field_from_annotation,
    _is_structured,
    _namespace_value,
    _port_durable,
    _without_marks,
)
from aiida.engine.processes.ports import (
    InputPort,
    PortNamespace,
    _infer_node_types,
    _infer_runtime_types,
    _runtime_value,
    checkpoint_leaves,
)
from aiida.engine.processes.process import Process
from aiida.engine.processes.process_spec import GraphProcessSpec, ProcessSpec
from aiida.engine.processes.workchains.workchain import WorkChain
from aiida.engine.utils import is_process_function
from aiida.orm import CalcJobNode, Data, EnumData, GraphNode, TaskNode, WorkChainNode, to_aiida_type

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.ir import TaskCall

__all__ = (
    'CalcJobTaskHandle',
    'FunctionTaskHandle',
    'PortDeclarationMapping',
    'TaskProcess',
    'WorkChainTaskHandle',
)


R = t.TypeVar('R')
_V = t.TypeVar('_V')
_E = t.TypeVar('_E')


def _typevar_solution(
    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle,
) -> tuple[TypevarPositions, t.Any | None]:
    """Return a task handle's type variable map from its declaration."""
    return target._task_spec.typevar_inputs, target._task_spec.typevar_output


def _typevar_positions(function: Callable[..., t.Any]) -> tuple[TypevarPositions, t.Any | None]:
    """Map each bare `TypeVar` to its input ports and output flag."""
    hints = t.get_type_hints(function, include_extras=True)
    inputs: TypevarPositions = {}
    for name, parameter in inspect.signature(function).parameters.items():
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        hint = hints.get(name, parameter.annotation)
        if hint is inspect.Parameter.empty:
            continue
        bare = _without_marks(hint)
        if _is_type_var(bare):
            inputs.setdefault(bare, []).append(name)
    returned = hints.get('return', inspect.Signature.empty)
    output = None
    if returned is not inspect.Signature.empty and _is_type_var(_without_marks(returned)):
        output = _without_marks(returned)
    return inputs, output


PortDeclarationMapping: t.TypeAlias = Mapping[str, 'type[Data] | tuple[type[Data], ...] | PortDeclarationMapping']
"""Names and node types inside dynamic namespaces, nested like the namespaces they fill."""


def _declared_shape(
    declaration: PortDeclarationMapping | None, *, leaves: bool = False, path: str = ''
) -> PortNamespaceDeclaration:
    """Return the static shape a dynamic-namespace declaration fixes, rejecting non-node types."""
    fields: list[tuple[str, LeafPortDeclaration | PortNamespaceDeclaration]] = []
    for name, value in (declaration or {}).items():
        location = f'{path}.{name}' if path else name
        if isinstance(value, Mapping):
            if leaves:
                msg = f'declared output `{location}` is a namespace; task outputs are leaves with one node type each.'
                raise GraphTypeCheckError(msg)
            fields.append((name, _declared_shape(value, path=location)))
            continue
        # Callers outside type checking pass arbitrary objects, so check every entry at runtime.
        given: tuple[object, ...] = value if isinstance(value, tuple) else (value,)
        types = tuple(kind for kind in given if inspect.isclass(kind) and issubclass(kind, Data))
        if not types or len(types) != len(given):
            msg = f'declared port `{location}` takes `Data` subclasses, not `{value!r}`.'
            raise GraphTypeCheckError(msg)
        fields.append((name, LeafPortDeclaration(types=types)))
    return PortNamespaceDeclaration(fields=tuple(fields))


def _output_options(annotation: object, *, fallback: type[Data] = Data) -> dict[str, t.Any]:
    """Return the output port options for one annotation, honoring durability.

    Checkpoint-only outputs are published to the calling graph's checkpoint store instead
    of being emitted as nodes, so the process port must not require them.
    """
    durable = _port_durable(annotation)
    infer = _infer_node_types if durable else _infer_runtime_types
    return {'valid_type': infer(annotation) or ((fallback,) if durable else None), 'durable': durable}


def _declare_output_ports(return_annotation: t.Any, spec: ProcessSpec) -> None:
    """Declare static output ports from the return annotation.

    A scalar annotation declares one ``result`` port; a total ``TypedDict`` declares one
    port per key. Task registration rejects missing declarations and dynamic namespaces.

    :param return_annotation: the return annotation of the wrapped function, if it has one.
    :param spec: the spec to declare them on.
    """
    if return_annotation is None or return_annotation is type(None):
        return
    if _forward_marker(return_annotation) is not None:
        msg = 'forward declarations mirror inputs for graph inputs; return a task output instead.'
        raise GraphTypeCheckError(msg)
    return_annotation = _expanded_annotation(return_annotation)
    if is_typeddict(return_annotation):
        hints = t.get_type_hints(return_annotation, include_extras=True)
        if set(hints) != set(return_annotation.__required_keys__):
            msg = 'TypedDict task outputs must be total; declare every output.'
            raise GraphTypeCheckError(msg)
        for key, raw in hints.items():
            hint = _expanded_annotation(raw)
            spec.output(key, **_output_options(hint))
        return
    if t.get_origin(return_annotation) is tuple or return_annotation is tuple:
        msg = 'name multiple task outputs with a TypedDict instead of a tuple.'
        raise GraphTypeCheckError(msg)
    if _is_structured(return_annotation):
        spec.outputs_from(return_annotation)
        return
    if t.get_origin(return_annotation) in (list, dict):
        origin = t.get_origin(return_annotation)
    else:
        origin = return_annotation
    spec.output(Process.SINGLE_OUTPUT_LINKNAME, **_output_options(origin))


def _task_argument(port: Port | PortNamespace, value: object) -> object:
    """Copy writable leaves for the invocation, not for input links or caching."""
    if isinstance(port, PortNamespace) and isinstance(value, Mapping):
        return AttributesFrozendict({name: _task_argument(port[name], child) for name, child in value.items()})
    if isinstance(port, InputPort) and port.mutable and isinstance(value, Data):
        return value.clone()
    return value


class TaskProcess(FunctionProcessBase):
    """Task process with plain Python inputs and static outputs."""

    _allow_persistence = True
    """Task children checkpoint on daemon workers; the generated class travels as bytes."""

    _spec_class: type[GraphProcessSpec] = GraphProcessSpec
    # Set at declaration: a total `TypedDict` or a `PortModel` return declares one port per field.
    _named_outputs: t.ClassVar[bool] = False

    @classmethod
    def checkpoint_ports(cls) -> dict[str, tuple[str, ...]]:
        """Return checkpoint-only leaves by direction."""
        return {
            key: paths for key in ('inputs', 'outputs') if (paths := tuple(checkpoint_leaves(getattr(cls.spec(), key))))
        }

    @override
    def _setup_db_record(self) -> None:
        ports = self.checkpoint_ports()
        if ports and not isinstance(self.get_parent_calc(), GraphNode):
            msg = 'checkpoint-only task ports require a calling graph.'
            raise GraphValidationError(msg)
        super()._setup_db_record()
        if ports:
            self.node.base.attributes.set('checkpoint_ports', ports)
            self.node.base.caching.is_valid_cache = False

    @override
    async def run(self) -> ExitCode | None:
        self._checkpoint_outputs: dict[str, t.Any] = {}
        result = await super().run()
        if 'outputs' in self.checkpoint_ports():
            from aiida.engine.processes.graphs._checkpoint_outputs import publish_outputs

            publish_outputs(self.node, self._checkpoint_outputs)
        return result

    @classmethod
    @override
    def _declare_input(
        cls,
        spec: ProcessSpec,
        parameter: inspect.Parameter,
        annotations: dict[str, t.Any],
        param_help_string: dict[str, str | None],
    ) -> None:
        if not isinstance(spec, GraphProcessSpec):
            msg = f'task inputs need a graph spec, not `{type(spec).__name__}`.'
            raise TypeError(msg)
        field = _field_from_annotation(
            parameter.name,
            annotations.get(parameter.name),
            parameter.default if parameter.default is not parameter.empty else UNSPECIFIED,
            param_help_string.get(parameter.name),
        )
        spec.input_from_field(parameter.name, replace(field, annotation=_expanded_annotation(field.annotation)))

    @classmethod
    @override
    def _declare_outputs(cls, spec: ProcessSpec, annotations: dict[str, t.Any]) -> None:
        return_annotation = annotations.get('return')
        annotation, codes = _result_contract(return_annotation)
        for label, code in codes.items():
            if label in spec.exit_codes or any(existing.status == code.status for existing in spec.exit_codes.values()):
                msg = f'task exit code `{label}` ({code.status}) conflicts with an engine exit code.'
                raise GraphTypeCheckError(msg)
            assert code.message is not None
            spec.exit_code(code.status, label, code.message, invalidates_cache=code.invalidates_cache)
        if t.get_origin(return_annotation) is Result:
            success = _as_port_model(annotation)
            if _is_structured(success):
                spec.outputs_from(t.cast(type, success), prefix='value.')
                spec.outputs['value'].required = False
            else:
                options = _output_options(annotation, fallback=Data)
                options['required'] = False
                spec.output('value', **options)
            spec.output('error', valid_type=EnumData, required=False)
            spec.outputs.dynamic = False
            cls._named_outputs = False
            return
        _declare_output_ports(return_annotation, spec)
        spec.outputs.dynamic = False
        cls._named_outputs = is_typeddict(return_annotation) or _is_structured(return_annotation)

    @override
    def _function_arguments(self) -> tuple[list[t.Any], dict[str, t.Any]]:
        args, kwargs = super()._function_arguments()
        bound = inspect.signature(self._func).bind(*args, **kwargs)
        for name, value in bound.arguments.items():
            if (port := self.spec().inputs.get(name)) is not None:
                bound.arguments[name] = _task_argument(port, value)
        return list(bound.args), bound.kwargs

    @override
    def _prepare_result(self, result: t.Any) -> t.Any:
        annotation = t.get_type_hints(self._func, include_extras=True).get('return')
        _, codes = _result_contract(annotation)
        if t.get_origin(annotation) is not Result:
            if isinstance(result, Result):
                msg = 'task exit codes must be declared in a Result return annotation.'
                raise GraphValidationError(msg)
            if result is None and not self._named_outputs and self.SINGLE_OUTPUT_LINKNAME in self.spec().outputs:
                port = self.spec().outputs[self.SINGLE_OUTPUT_LINKNAME]
                if not port.durable:
                    self._store_leaf(port, None, self.SINGLE_OUTPUT_LINKNAME)
            return super()._prepare_result(result)
        if isinstance(result, Ok):
            return self._prepare_ok(result, annotation)
        if isinstance(result, Err):
            return self._prepare_error(result, annotation, codes)
        msg = 'a task annotated with Result must return `Ok` outputs or `Err` error.'
        raise GraphValidationError(msg)

    def _prepare_ok(self, result: Ok[t.Any, t.Any], annotation: t.Any) -> ExitCode:
        """Store successful outputs and exit cleanly."""
        if isinstance(result.value, (ExitCode, Result)):
            msg = 'Ok must contain task outputs, not an exit code or another Result.'
            raise GraphValidationError(msg)
        success = t.get_args(annotation)[0]
        if result.value is None and success is not type(None) and type(None) not in t.get_args(success):
            msg = 'the successful Result type does not allow None.'
            raise GraphValidationError(msg)
        if result.value is None:
            # No value arm is stored; dependents read the absent arm as `None`.
            return ExitCode()
        if _is_structured(_as_port_model(success)):
            self._store_value(self.spec().outputs['value'], result.value, 'value')
            return ExitCode()
        self._store_value(self.spec().outputs['value'], result.value, 'value')
        return ExitCode()

    def _store_value(self, port: Port | PortNamespace, value: t.Any, path: str) -> None:
        """Store one success arm under its dotted path, expanding namespaces."""
        value = _namespace_value(value)
        if isinstance(port, PortNamespace):
            self._store_namespace(port, value, path)
        else:
            self._store_leaf(port, value, path)

    def _store_namespace(self, port: PortNamespace, value: t.Any, path: str) -> None:
        """Store the declared fields of one namespace arm, rejecting undeclared and missing fields."""
        if value is None:
            if port.required:
                msg = f'task value `{path}` is required but missing.'
                raise GraphValidationError(msg)
            return
        if not isinstance(value, Mapping):
            msg = f'task value `{path}` must match its declared output namespace.'
            raise GraphValidationError(msg)
        extra = [name for name in value if name not in port]
        if extra:
            msg = f'task value `{path}` returned undeclared outputs {extra}; return only declared outputs.'
            raise GraphValidationError(msg)
        for name, child in port.items():
            if name in value:
                self._store_value(child, value[name], f'{path}.{name}')
            elif getattr(child, 'value_required', child.required):
                msg = f'task value is missing required output `{path}.{name}`.'
                raise GraphValidationError(msg)

    def _store_leaf(self, port: Port, value: t.Any, path: str) -> None:
        """Store one leaf arm; checkpoint-only values stay in workflow state."""
        if not port.durable:
            from aiida.engine._checkpoint_pickle import validate_port_value

            value = _runtime_value(port.valid_type, value)
            error = port.validate(value)
            if error:
                raise GraphValidationError(str(error))
            validate_port_value(path, value)
            self._checkpoint_outputs[path] = value
            return
        if value is not None:
            self.out(path, value if isinstance(value, Data) else to_aiida_type(value))
            return
        if port.required:
            msg = (
                f'task value `{path}` is a required output and cannot be None; '
                'return a value or make the field optional with a default.'
            )
            raise GraphValidationError(msg)
        kinds = port.valid_type
        if type(None) not in ((kinds,) if isinstance(kinds, type) else kinds or ()):
            msg = f'task value `{path}` does not allow None.'
            raise GraphValidationError(msg)

    def _store_named(self, outputs: PortNamespace, value: Mapping[str, t.Any]) -> None:
        """Store a mapping return by output name, rejecting undeclared and missing required outputs."""
        missing = [
            name
            for name, port in outputs.items()
            if getattr(port, 'value_required', port.required) and name not in value
        ]
        if missing:
            msg = f'task omitted required outputs {missing}; return every required output.'
            raise GraphValidationError(msg)
        extra = [name for name in value if name not in outputs]
        if extra:
            msg = f'task returned undeclared outputs {extra}; return only declared outputs.'
            raise GraphValidationError(msg)
        for name, port in outputs.items():
            if name in value:
                self._store_value(port, value[name], name)

    def _prepare_error(self, result: Err[t.Any, t.Any], annotation: t.Any, codes: Mapping[str, ExitCode]) -> ExitCode:
        """Store the declared error member and exit with its code."""
        error = result.error
        kinds = _error_types(t.get_args(annotation)[1])
        if isinstance(error, ExitCodeEnum):
            if not isinstance(error, kinds):
                msg = f'task returned an error from an undeclared enum: {error!r}.'
                raise GraphValidationError(msg)
            error = error.value
        if isinstance(error, ExitCode) and any(
            error.status == code.status and error.invalidates_cache == code.invalidates_cache for code in codes.values()
        ):
            member = next(member for kind in kinds for member in kind if member.value.status == error.status)
            stored = to_aiida_type(member)
            stored.label = f'{type(member).__name__}.{member.name}'
            self.out('error', stored)
            return error
        msg = f'task returned an undeclared exit code: {error!r}.'
        raise GraphValidationError(msg)

    @override
    def _out_result(self, result: t.Any) -> None:
        outputs = self.spec().outputs
        names = list(outputs)
        value = _namespace_value(result)
        if isinstance(value, Mapping) and self._named_outputs:
            # Named outputs fill by key; a model instance converts to its mapping first,
            # and a structured input returned unchanged already is one.
            self._store_named(outputs, value)
            return
        if self._named_outputs and not isinstance(value, Mapping):
            msg = f'task declares named outputs {names} but returned a single value; return a mapping instead.'
            raise GraphValidationError(msg)
        values = result if isinstance(result, tuple) else (result,)
        if not names and result is None:
            return
        if len(values) != len(names):
            msg = f'task declares {len(names)} outputs {names} but returned {len(values)} values.'
            raise GraphValidationError(msg)
        if len(names) == 1 and not outputs[names[0]].durable:
            self._store_leaf(outputs[names[0]], result, names[0])
            return
        stored = {
            name: value if isinstance(value, Data) else to_aiida_type(value)
            for name, value in zip(names, values, strict=True)
        }
        super()._out_result(stored)


class FunctionTaskHandle(t.Generic[P, R]):
    """A callable process function carrying its graph declaration."""

    is_process_function: t.ClassVar[bool] = True

    def __init__(
        self,
        function: ProcessFunctionType[P, R, TaskNode],
        *,
        checkpoint: bool = True,
        typevar_inputs: TypevarPositions | None = None,
        typevar_output: t.Any | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        helper: bool = False,
        output_elements: tuple[tuple[str, PortDeclaration], ...] = (),
    ) -> None:
        self.helper: bool = helper
        self._function: ProcessFunctionType[P, R, TaskNode] = function
        self.checkpoint: bool = checkpoint
        self._task_spec: TaskIR = TaskIR.from_process(
            function,
            typevar_inputs=typevar_inputs,
            typevar_output=typevar_output,
            exit_codes=exit_codes,
            helper=helper,
            output_elements=output_elements,
        )
        # Copy name and docstring, not the function state: the handle owns its task spec.
        functools.update_wrapper(self, function, updated=())

    @t.overload
    def __call__(
        self: FunctionTaskHandle[P, Result[_V, _E]], *args: P.args, **kwargs: P.kwargs
    ) -> tuple[_V, _E | None]: ...

    @t.overload
    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R: ...

    def __call__(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Reject direct calls; tasks run at `@graph` call sites or through `run` and `run_get_node`."""
        name = getattr(self._function, '__name__', 'task')
        msg = (
            f'`{name}` declares a task for `@graph` bodies and never runs standalone; '
            + 'launch it with `run` or `run_get_node`, or place the call in a graph.'
        )
        raise GraphError(msg)

    @property
    def process_class(self) -> type[TaskProcess]:
        """Return the task process class behind the decorated function."""
        if self.helper:
            msg = 'helper tasks run only inside a parent graph.'
            raise GraphError(msg)
        # `_build_task` always decorates with `TaskProcess` as the base class.
        return t.cast(type[TaskProcess], self._function.process_class)

    @property
    def node_class(self) -> type[TaskNode]:
        """Return the provenance node class of task runs."""
        return TaskNode

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Validate the task inputs through the decorated function."""
        if self.helper:
            msg = 'helper tasks run only inside a parent graph.'
            raise GraphError(msg)
        return self._function.get_launch_inputs(**inputs)

    def spec(self) -> ProcessSpec:
        """Return the process spec of the task process class."""
        return self.process_class.spec()

    def run(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run the task function locally and return its outputs."""
        if self.helper:
            msg = 'helper tasks run only inside a parent graph.'
            raise GraphError(msg)
        return self._function.run(*args, **kwargs)

    def run_get_node(self, *args: P.args, **kwargs: P.kwargs) -> tuple[dict[str, t.Any] | None, TaskNode]:
        """Run the task function locally and return its outputs with the node."""
        if self.helper:
            msg = 'helper tasks run only inside a parent graph.'
            raise GraphError(msg)
        return self._function.run_get_node(*args, **kwargs)

    def run_get_pk(self, *args: P.args, **kwargs: P.kwargs) -> tuple[dict[str, t.Any] | None, int]:
        """Run the task function locally and return its outputs with the node pk."""
        if self.helper:
            msg = 'helper tasks run only inside a parent graph.'
            raise GraphError(msg)
        return self._function.run_get_pk(*args, **kwargs)

    def recreate_from(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Rebuild the task from a checkpoint; the persistence layer calls this, not users."""
        return self._function.recreate_from(*args, **kwargs)


class CalcJobTaskHandle:
    """A `CalcJob` subclass carrying its graph declaration, launched with metadata for each call site."""

    is_process_function: t.ClassVar[bool] = False

    def __init__(
        self,
        process_class: type[CalcJob],
        *,
        inputs: PortDeclarationMapping | None = None,
        outputs: PortDeclarationMapping | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        error_enums: tuple[str, ...] | None = None,
        checkpoint: bool = True,
    ) -> None:
        self._process_class: type[CalcJob] = process_class
        self.checkpoint: bool = checkpoint
        self._task_spec: TaskIR = TaskIR.from_process(
            process_class,
            declared_inputs=_declared_shape(inputs),
            declared_outputs=_declared_shape(outputs, leaves=True),
            exit_codes=exit_codes,
            error_enums=error_enums,
        )
        # Copy name and docstring, not the class state: the handle owns its task spec.
        functools.update_wrapper(self, process_class, updated=())

    def __call__(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Execute the task and return its node."""
        if args:
            msg = 'CalcJob tasks take named inputs only; pass each input by name instead.'
            raise GraphError(msg)
        from aiida.engine.launch import run_get_node

        _, node = run_get_node(self._process_class, **kwargs)
        return node

    @property
    def process_class(self) -> type[CalcJob]:
        """Return the task process class behind the handle."""
        return self._process_class

    @property
    def node_class(self) -> type[CalcJobNode]:
        """Return the provenance node class of task runs."""
        return CalcJobNode

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Return the task inputs; the process prepares and validates them against its spec."""
        return dict(inputs)

    def spec(self) -> ProcessSpec:
        """Return the process spec of the task process class."""
        return self._process_class.spec()


class WorkChainTaskHandle:
    """A `WorkChain` subclass paired with its graph port declaration."""

    is_process_function: t.ClassVar[bool] = False

    def __init__(
        self,
        process_class: type[WorkChain],
        *,
        inputs: PortDeclarationMapping | None = None,
        outputs: PortDeclarationMapping | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        error_enums: tuple[str, ...] | None = None,
        checkpoint: bool = True,
    ) -> None:
        self._process_class: type[WorkChain] = process_class
        self.checkpoint: bool = checkpoint
        self._task_spec: TaskIR = TaskIR.from_process(
            process_class,
            declared_inputs=_declared_shape(inputs),
            declared_outputs=_declared_shape(outputs, leaves=True),
            exit_codes=exit_codes,
            error_enums=error_enums,
        )
        # Copy name and docstring, not the class state: the handle owns its task spec.
        functools.update_wrapper(self, process_class, updated=())

    def __call__(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Execute the task and return its node."""
        if args:
            msg = 'WorkChain tasks take named inputs only; pass each input by name instead.'
            raise GraphError(msg)
        from aiida.engine.launch import run_get_node

        _, node = run_get_node(self._process_class, **kwargs)
        return node

    @property
    def process_class(self) -> type[WorkChain]:
        """Return the task process class behind the handle."""
        return self._process_class

    @property
    def node_class(self) -> type[WorkChainNode]:
        """Return the provenance node class of task runs."""
        return WorkChainNode

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Return the task inputs; the process prepares and validates them against its spec."""
        return dict(inputs)

    def spec(self) -> ProcessSpec:
        """Return the process spec of the task process class."""
        return self._process_class.spec()


def _needs_metadata(task: t.Any) -> t.TypeGuard[TaskCall]:
    """Return whether a graph step dispatches a `CalcJob` directly."""
    from aiida.engine.processes.graphs.ir import TaskCall

    if not isinstance(task, TaskCall):
        return False
    return issubclass(task.spec.process_class, CalcJob)


def _merge_task_metadata(task: TaskCall, provided: Mapping[str, t.Any], inputs: dict[str, t.Any]) -> dict[str, t.Any]:
    """Merge the `CalcJob` metadata for this call site, failing loudly when absent."""
    call_site_name = task.name
    try:
        metadata = provided[call_site_name]
    except KeyError:
        msg = (
            f'task `{call_site_name}` is a `CalcJob` and needs launch metadata; '
            f"pass it keyed by call site name, e.g. `task_metadata={{'{call_site_name}': {{...}}}}`."
        )
        raise GraphValidationError(msg) from None
    if not isinstance(metadata, Mapping):
        msg = f'task `{call_site_name}` metadata must be a mapping of metadata inputs, not `{type(metadata)}`.'
        raise GraphValidationError(msg)
    # The stash wins: graph-wired inputs never carry `metadata` (it is excluded from the
    # graph contract and popped at launch).
    return {**inputs, 'metadata': dict(metadata)}


def _error_codes(errors: type[ExitCodeEnum] | UnionType) -> tuple[dict[str, ExitCode], tuple[str, ...]]:
    """Validate a task-level error declaration and return its codes and enum identifiers.

    The declaration mirrors the error half of a `Result` annotation, so unions
    qualify their labels and duplicate statuses fail here, not at runtime.
    """
    kinds = _error_types(errors)
    return _error_contract(kinds), tuple(get_object_loader().identify_object(kind) for kind in kinds)


def _check_task_contract(
    function: type[CalcJob] | type[WorkChain] | Callable[..., t.Any],
    *,
    declares_ports: bool,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> None:
    """Reject task declarations the graph runtime cannot represent.

    Ports are checked when the task declaration is built, in `TaskIR.from_process`.
    """
    if is_process_function(function):
        msg = 'tasks take plain functions, not decorated process functions; pass the undecorated function instead.'
        raise GraphTypeCheckError(msg)
    if errors is not None and not (inspect.isclass(function) and issubclass(function, (CalcJob, WorkChain))):
        msg = 'task errors belong in the `Result` return annotation; `errors` applies to process classes.'
        raise GraphTypeCheckError(msg)
    if inspect.isclass(function) and issubclass(function, (CalcJob, WorkChain)):
        try:
            validate_link_label(function.__name__)
        except ValueError as exception:
            msg = (
                f'declaration name `{function.__name__}` is invalid as a link label ({exception}); '
                + 'use alphanumerics and underscores without leading or trailing underscores instead'
            )
            raise GraphTypeCheckError(msg) from exception
        if errors is not None and ('error' in function.spec().outputs or 'error' in (outputs or {})):
            msg = (
                f'`{function.__name__}` already declares an `error` output, which the declared failure arm needs; '
                + 'map its failures with a wrapping work chain, or drop `errors`'
            )
            raise GraphTypeCheckError(msg)
        return
    if declares_ports:
        msg = 'task functions declare their ports through annotations; `inputs` and `outputs` apply to process classes.'
        raise GraphTypeCheckError(msg)
    if inspect.isclass(function):
        msg = 'tasks accept functions, a `CalcJob` subclass, or a `WorkChain` subclass; not other process classes.'
        raise GraphTypeCheckError(msg)
    hints = t.get_type_hints(function, include_extras=True)
    returned = hints.get('return', inspect.Signature.empty)
    annotation, _ = _result_contract(returned)
    if t.get_origin(returned) is Result and (t.get_origin(annotation) is tuple or annotation is tuple):
        msg = 'name multiple task outputs with a TypedDict instead of a tuple.'
        raise GraphTypeCheckError(msg)
    if annotation is inspect.Signature.empty:
        msg = (
            'tasks require a return annotation to wire their outputs; '
            'annotate the function or wrap third-party functions in an annotated one.'
        )
        raise GraphTypeCheckError(msg)


def _output_elements(annotation: object, name: str) -> tuple[tuple[str, PortDeclaration], ...]:
    """Extract member contracts at task declaration time, not when a bound value is read."""
    if is_typeddict(annotation):
        return tuple(
            element
            for key, field in t.get_type_hints(t.cast(type, annotation), include_extras=True).items()
            for element in _output_elements(field, f'{name}.{key}' if name else key)
        )
    shape = shape_for_annotation(annotation)

    def walk(node: PortDeclaration, path: str) -> t.Iterator[tuple[str, PortDeclaration]]:
        if isinstance(node, LeafPortDeclaration):
            if node.element is not None:
                yield path or Process.SINGLE_OUTPUT_LINKNAME, node.element
        else:
            for key, field in node.fields:
                yield from walk(field, f'{path}.{key}' if path else key)

    return tuple(walk(shape, name))


def _build_task(
    function: type[CalcJob] | type[WorkChain] | Callable[P, R],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
    checkpoint: bool = True,
    helper: bool = False,
) -> CalcJobTaskHandle | WorkChainTaskHandle | FunctionTaskHandle[P, R]:
    """Construct a task handle with static outputs and fixed graph inputs."""
    _check_task_contract(function, declares_ports=bool(inputs or outputs), outputs=outputs, errors=errors)
    if helper and (inspect.isclass(function) or t.get_origin(t.get_type_hints(function).get('return')) is Result):
        msg = 'helper tasks require plain functions without process classes or Result exit codes.'
        raise GraphTypeCheckError(msg)
    if not checkpoint and inspect.isclass(function):
        msg = (
            'submitted sub-processes need their checkpoint for resumability, so `checkpoint=False` '
            + f'is rejected for process class `{function.__name__}`; only synchronous function tasks opt out.'
        )
        raise GraphTypeCheckError(msg)
    if inspect.isclass(function) and issubclass(function, CalcJob):
        exit_codes, error_enums = _error_codes(errors) if errors is not None else ({}, ())
        return CalcJobTaskHandle(
            function,
            inputs=inputs,
            outputs=outputs,
            exit_codes=exit_codes,
            error_enums=error_enums,
            checkpoint=checkpoint,
        )
    if inspect.isclass(function) and issubclass(function, WorkChain):
        exit_codes, error_enums = _error_codes(errors) if errors is not None else ({}, ())
        return WorkChainTaskHandle(
            function,
            inputs=inputs,
            outputs=outputs,
            exit_codes=exit_codes,
            error_enums=error_enums,
            checkpoint=checkpoint,
        )
    assert not inspect.isclass(function)
    decorated = process_function(node_class=TaskNode, base_class=TaskProcess)(function)
    typevar_inputs, typevar_output = _typevar_positions(function)
    returned = t.get_type_hints(function, include_extras=True).get('return')
    success, exit_codes = _result_contract(returned)
    elements = _output_elements(success, 'value' if t.get_origin(returned) is Result else '')
    return FunctionTaskHandle(
        decorated,
        checkpoint=checkpoint,
        typevar_inputs=typevar_inputs,
        typevar_output=typevar_output,
        exit_codes=exit_codes,
        helper=helper,
        output_elements=elements,
    )
