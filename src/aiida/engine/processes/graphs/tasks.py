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
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import replace
from types import UnionType

from aiida.common.exceptions import (
    GraphError,
    GraphLanguageError,
    GraphRuntimeError,
    GraphTypeCheckError,
    GraphValidationError,
)
from aiida.common.lang import override
from aiida.common.links import validate_link_label
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.calcjobs import CalcJob
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.functions import FunctionProcessBase, P, ProcessFunctionType, process_function
from aiida.engine.processes.generic.ports import UNSPECIFIED, Port
from aiida.engine.processes.graphs.inputs import TaskProcessSpec
from aiida.engine.processes.graphs.ir import TaskIR, TypevarPositions, helper_result_type
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    PortNamespaceDeclaration,
    _expanded_annotation,
    _forward_marker,
    _is_type_var,
    declaration_for_annotation,
    json_serialize_port_default,
)
from aiida.engine.processes.graphs.results import Err, Ok, Result, _error_contract, _error_types, _result_contract
from aiida.engine.processes.port_model import (
    _as_port_model,
    _field_from_annotation,
    _is_structured,
    _namespace_value,
    _unwrap_annotated,
)
from aiida.engine.processes.ports import _NATIVE_TYPES, PortNamespace, _infer_node_types
from aiida.engine.processes.process import Process
from aiida.engine.processes.process_spec import ProcessSpec
from aiida.engine.processes.workchains.workchain import WorkChain
from aiida.engine.utils import is_process_function
from aiida.orm import CalcJobNode, Data, EnumData, TaskNode, WorkChainNode, from_aiida_type, to_aiida_type

__all__ = (
    'CalcJobTaskHandle',
    'FunctionTaskHandle',
    'PortDeclarationMapping',
    'TaskProcess',
    'WorkChainTaskHandle',
    'task',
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
        bare = _unwrap_annotated(hint)
        if _is_type_var(bare):
            inputs.setdefault(bare, []).append(name)
    returned = hints.get('return', inspect.Signature.empty)
    output = None
    if returned is not inspect.Signature.empty and _is_type_var(_unwrap_annotated(returned)):
        output = _unwrap_annotated(returned)
    return inputs, output


PortDeclarationMapping: t.TypeAlias = Mapping[str, 'type[Data] | tuple[type[Data], ...] | PortDeclarationMapping']
"""Names and node types inside dynamic namespaces, nested like the namespaces they fill."""


def _declared_namespace(
    declaration: PortDeclarationMapping | None, *, leaves: bool = False, path: str = ''
) -> PortNamespaceDeclaration:
    """Return the static declaration a dynamic-namespace declaration fixes, rejecting non-node types."""
    fields: list[tuple[str, LeafPortDeclaration | PortNamespaceDeclaration]] = []
    for name, value in (declaration or {}).items():
        location = f'{path}.{name}' if path else name
        if isinstance(value, Mapping):
            if leaves:
                msg = f'declared output `{location}` is a namespace; task outputs are leaves with one node type each.'
                raise GraphTypeCheckError(msg)
            fields.append((name, _declared_namespace(value, path=location)))
            continue
        # Callers outside type checking pass arbitrary objects, so check every entry at runtime.
        given: tuple[object, ...] = value if isinstance(value, tuple) else (value,)
        types = tuple(kind for kind in given if inspect.isclass(kind) and issubclass(kind, Data))
        if not types or len(types) != len(given):
            msg = f'declared port `{location}` takes `Data` subclasses, not `{value!r}`.'
            raise GraphTypeCheckError(msg)
        fields.append((name, LeafPortDeclaration(types=types)))
    return PortNamespaceDeclaration(fields=tuple(fields))


def _declare_output_ports(return_annotation: t.Any, spec: ProcessSpec) -> None:
    """Declare static output ports from the return annotation.

    A scalar annotation declares one ``result`` port; a ``PortModel`` declares named
    outputs. Task registration rejects missing declarations and dynamic namespaces.

    :param return_annotation: the return annotation of the wrapped function, if it has one.
    :param spec: the spec to declare them on.
    """
    if return_annotation is None or return_annotation is type(None):
        return
    if _forward_marker(return_annotation) is not None:
        msg = 'forward declarations mirror inputs for graph inputs; return a task output instead.'
        raise GraphTypeCheckError(msg)
    return_annotation = _expanded_annotation(return_annotation)
    if t.get_origin(return_annotation) is tuple or return_annotation is tuple:
        msg = 'name multiple task outputs with a PortModel instead of a tuple.'
        raise GraphTypeCheckError(msg)
    if _is_structured(return_annotation):
        spec.outputs_from(return_annotation)
        return
    if t.get_origin(return_annotation) in (list, dict):
        origin = t.get_origin(return_annotation)
    else:
        origin = return_annotation
    spec.output(
        Process.SINGLE_OUTPUT_LINKNAME,
        valid_type=_infer_node_types(origin) or (Data,),
    )


class TaskProcess(FunctionProcessBase):
    """Task process with plain Python inputs and static outputs."""

    _allow_persistence = True
    """Task children checkpoint on daemon workers; the generated class travels as bytes."""

    _spec_class: type[TaskProcessSpec] = TaskProcessSpec
    # A PortModel return declares named outputs.
    _named_outputs: t.ClassVar[bool] = False

    @classmethod
    @override
    def _declare_input(
        cls,
        spec: ProcessSpec,
        parameter: inspect.Parameter,
        annotations: dict[str, t.Any],
        param_help_string: dict[str, str | None],
    ) -> None:
        if not isinstance(spec, TaskProcessSpec):
            msg = f'task inputs need a graph spec, not `{type(spec).__name__}`.'
            raise TypeError(msg)
        field = _field_from_annotation(
            parameter.name,
            annotations.get(parameter.name),
            parameter.default if parameter.default is not parameter.empty else UNSPECIFIED,
            param_help_string.get(parameter.name),
        )
        annotation = _expanded_annotation(field.annotation)
        spec.input_from_field(
            parameter.name, replace(field, annotation=annotation), prepare_default=_snapshot_task_default
        )
        spec.bind_input(parameter.name, declaration_for_annotation(annotation, include_defaults=False))

    @classmethod
    @override
    def _declare_outputs(cls, spec: ProcessSpec, annotations: dict[str, t.Any]) -> None:
        assert isinstance(spec, TaskProcessSpec)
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
                kinds = _infer_node_types(annotation)
                spec.output('value', valid_type=kinds or (Data,), required=False)
            # The process port must also allow absence on failure; the annotation describes success only.
            success_required = annotation is not type(None) and type(None) not in t.get_args(annotation)
            spec.bind_output(
                declaration_for_annotation(annotation, required=success_required, include_defaults=False), name='value'
            )
            spec.output('error', valid_type=EnumData, required=False)
            spec.outputs.dynamic = False
            cls._named_outputs = False
            return
        _declare_output_ports(return_annotation, spec)
        cls._named_outputs = _is_structured(return_annotation)
        if spec.outputs:
            name = None if cls._named_outputs else Process.SINGLE_OUTPUT_LINKNAME
            spec.bind_output(declaration_for_annotation(return_annotation, include_defaults=False), name=name)
        spec.outputs.dynamic = False

    @classmethod
    def call_function(cls, inputs: Mapping[str, t.Any], *, helper_name: str | None = None) -> t.Any:
        """Call the wrapped function with the given inputs, without creating a process or a node.

        The input ports fill defaults, validate the inputs, and convert stored nodes to the runtime
        values that the function declares, as at the launch of a task process. A parameter annotated
        with a `TypeVar` receives the plain Python value of a stored node.

        :param inputs: the inputs of the function, keyed by parameter name.
        :param helper_name: the call-site name for an error if a helper returns a node.
        :return: the plain value that the helper returns.
        :raises GraphRuntimeError: if the result contains a stored or unstored data node.
        :raises GraphValidationError: if the inputs violate the input ports of the function, or a
            `TypeVar` parameter receives a node without a plain Python value.
        """
        ports = cls.spec().inputs
        runtime = ports.prepare(ports.pre_process(dict(inputs))).runtime
        assert isinstance(runtime, Mapping)
        if (error := ports.validate(runtime)) is not None:
            msg = f'`{cls._func.__name__}` received invalid inputs: {error}'
            raise GraphValidationError(msg)
        typevar_inputs, _ = _typevar_positions(cls._func)
        generic = {name for names in typevar_inputs.values() for name in names}
        arguments: dict[str, object] = {
            name: cls._plain_value(name, value) if name in generic else value for name, value in runtime.items()
        }
        args, kwargs = cls._arguments_from(arguments)
        result = cls._func(*args, **kwargs)
        if kind := _helper_node_type(result, set()):
            name = helper_name if helper_name is not None else cls._func.__name__
            msg = (
                f'helper `{name}` returned a `Data` node (`{kind.__name__}`), possibly nested in a collection; '
                'return only plain Python values, or drop `helper=True` to store the result as a task output.'
            )
            raise GraphRuntimeError(msg)
        return result

    @classmethod
    def _plain_value(cls, name: str, value: object) -> object:
        """Convert a node bound to a `TypeVar` parameter to its plain Python value."""
        if not isinstance(value, Data):
            return value
        if not isinstance(value, tuple(_NATIVE_TYPES)):
            kind = type(value).__name__
            msg = (
                f'helper `{cls._func.__name__}` received `{kind}` for the generic parameter `{name}`, but a '
                f'generic helper parameter receives a plain Python value and `{kind}` has no plain counterpart; '
                f'annotate `{name}` with `{kind}`, or drop `helper=True` to run `{cls._func.__name__}` as a task.'
            )
            raise GraphValidationError(msg)
        return from_aiida_type(value)

    @override
    def _prepare_result(self, result: t.Any) -> t.Any:
        annotation = t.get_type_hints(self._func, include_extras=True).get('return')
        _, codes = _result_contract(annotation)
        if t.get_origin(annotation) is not Result:
            if isinstance(result, Result):
                msg = 'task exit codes must be declared in a Result return annotation.'
                raise GraphValidationError(msg)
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
        self.out('value', result.value if isinstance(result.value, Data) else to_aiida_type(result.value))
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
            elif child.required:
                msg = f'task value is missing required output `{path}.{name}`.'
                raise GraphValidationError(msg)

    def _store_leaf(self, port: Port, value: t.Any, path: str) -> None:
        """Store one leaf arm; `None` stores nothing, so only an optional port admitting it accepts it."""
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
        missing = [name for name, port in outputs.items() if port.required and name not in value]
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
        stored = {
            name: value if isinstance(value, Data) else to_aiida_type(value)
            for name, value in zip(names, values, strict=True)
        }
        super()._out_result(stored)


def _checked_bind_options(alias: str | None, catch: bool) -> tuple[str | None, bool]:
    """Validate call-site options shared by every handle `bind()`."""
    if alias is not None and not isinstance(t.cast(object, alias), str):
        msg = f'`alias` requires a literal string name, not `{alias!r}`.'
        raise GraphTypeCheckError(msg)
    if alias is not None:
        try:
            validate_link_label(alias)
        except ValueError as exception:
            msg = f'invalid call-site name {alias!r}: {exception}'
            raise GraphTypeCheckError(msg) from exception
    if not isinstance(t.cast(object, catch), bool):
        msg = f'`catch` requires a literal boolean, not `{catch!r}`.'
        raise GraphTypeCheckError(msg)
    return alias, catch


def _catchable(handle: object) -> bool:
    """Return whether a handle declares failures a `catch=True` call may trap."""
    spec = getattr(handle, '_task_spec', None)
    return bool(spec is not None and spec.exit_codes)


@t.final
class _ConfiguredBoundary(t.Generic[P, R]):
    """A task or graph handle with call-site options applied, awaiting invocation in a graph body.

    Call the result in a `@graph` body; it never runs standalone. Arguments keep the
    handle signature, so type checkers still validate them, while the result types as
    `Any`: the compiler rebinds it to the declared task outputs.
    """

    def __init__(
        self,
        handle: FunctionTaskHandle[P, R] | CalcJobTaskHandle | WorkChainTaskHandle | t.Any,
        *,
        alias: str | None = None,
        catch: bool = False,
    ) -> None:
        self._handle = handle
        self._alias = alias
        self._catch = catch

    @property
    def handle(
        self,
    ) -> FunctionTaskHandle[P, R] | CalcJobTaskHandle | WorkChainTaskHandle | t.Any:
        """Return the underlying task or graph handle."""
        return self._handle

    @property
    def alias(self) -> str | None:
        """Return the explicit call-site name, if one was bound."""
        return self._alias

    @property
    def catch(self) -> bool:
        """Return whether a call through this boundary traps declared failures."""
        return self._catch

    def bind(self, alias: str | None = None, catch: bool | None = None) -> _ConfiguredBoundary[P, R]:
        """Overlay call-site options, keeping what this boundary already binds."""
        checked_alias, checked_catch = _checked_bind_options(alias, False if catch is None else catch)
        if checked_catch and not _catchable(self._handle):
            msg = '`catch=True` requires a task with declared failures.'
            raise GraphTypeCheckError(msg)
        return _ConfiguredBoundary(
            self._handle,
            alias=checked_alias if alias is not None else self._alias,
            catch=checked_catch if catch is not None else self._catch,
        )

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> t.Any:
        """Reject direct calls; configured boundaries run at `@graph` call sites."""
        msg = 'a configured boundary declares a call for `@graph` bodies and never runs standalone.'
        raise GraphError(msg)


class FunctionTaskHandle(t.Generic[P, R]):
    """A callable process function carrying its graph declaration."""

    is_process_function: t.ClassVar[bool] = True

    def __init__(
        self,
        function: ProcessFunctionType[P, R, TaskNode],
        *,
        typevar_inputs: TypevarPositions | None = None,
        typevar_output: t.Any | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        helper: bool = False,
    ) -> None:
        self.helper: bool = helper
        self._function: ProcessFunctionType[P, R, TaskNode] = function
        self._task_spec: TaskIR = TaskIR.from_process(
            function,
            typevar_inputs=typevar_inputs,
            typevar_output=typevar_output,
            exit_codes=exit_codes,
        )
        if helper:
            helper_result_type(self._task_spec)
        # Copy name and docstring, not the function state: the handle owns its task spec.
        functools.update_wrapper(self, function, updated=())

    @t.overload
    def __call__(
        self: FunctionTaskHandle[P, Result[_V, _E]], *args: P.args, **kwargs: P.kwargs
    ) -> tuple[_V, _E | None]: ...

    @t.overload
    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R: ...

    def __call__(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Call a helper as plain Python; reject direct calls of every other task.

        A helper runs inside the Python block that calls it, with its task ports preparing the
        inputs. Every other task runs at a `@graph` call site or through `run` and `run_get_node`.

        :raises GraphError: if the task is not a helper.
        :raises GraphValidationError: if a helper receives inputs that violate its task ports.
        :raises GraphRuntimeError: if a helper returns a data node.
        """
        if self.helper:
            arguments = inspect.signature(self._function).bind(*args, **kwargs).arguments
            return self.process_class.call_function(arguments)
        name = getattr(self._function, '__name__', 'task')
        msg = (
            f'`{name}` declares a task for `@graph` bodies and never runs standalone; '
            + 'launch it with `run` or `run_get_node`, or place the call in a graph.'
        )
        raise GraphError(msg)

    def bind(self, alias: str | None = None, catch: bool | None = None) -> _ConfiguredBoundary[P, R]:
        """Apply call-site options without invoking; call the result in a `@graph` body.

        :param alias: an explicit call-site name, unique within the graph.
        :param catch: trap declared failures into `value`/`error` arms instead of failing.
        :return: a configured boundary awaiting invocation.
        """
        checked_alias, checked_catch = _checked_bind_options(alias, False if catch is None else catch)
        if checked_catch and not _catchable(self):
            msg = '`catch=True` requires a task with declared failures.'
            raise GraphTypeCheckError(msg)
        return _ConfiguredBoundary(self, alias=checked_alias, catch=checked_catch)

    @property
    def process_class(self) -> type[TaskProcess]:
        """Return the task process class behind the decorated function."""
        # `_build_task` always decorates with `TaskProcess` as the base class.
        return t.cast(type[TaskProcess], self._function.process_class)

    @property
    def node_class(self) -> type[TaskNode]:
        """Return the provenance node class of task runs."""
        return TaskNode

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Validate the task inputs through the decorated function."""
        return self._function.get_launch_inputs(**inputs)

    def spec(self) -> ProcessSpec:
        """Return the process spec of the task process class."""
        return self.process_class.spec()

    def run(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run the task function locally and return its outputs."""
        return self._function.run(*args, **kwargs)

    def run_get_node(self, *args: P.args, **kwargs: P.kwargs) -> tuple[dict[str, t.Any] | None, TaskNode]:
        """Run the task function locally and return its outputs with the node."""
        return self._function.run_get_node(*args, **kwargs)

    def run_get_pk(self, *args: P.args, **kwargs: P.kwargs) -> tuple[dict[str, t.Any] | None, int]:
        """Run the task function locally and return its outputs with the node pk."""
        return self._function.run_get_pk(*args, **kwargs)

    def recreate_from(self, *args: t.Any, **kwargs: t.Any) -> t.Any:
        """Rebuild the task from a checkpoint; the persistence layer calls this, not users."""
        return self._function.recreate_from(*args, **kwargs)


class CalcJobTaskHandle:
    """A `CalcJob` subclass carrying its graph declaration and execution input contract."""

    is_process_function: t.ClassVar[bool] = False

    def __init__(
        self,
        process_class: type[CalcJob],
        *,
        inputs: PortDeclarationMapping | None = None,
        outputs: PortDeclarationMapping | None = None,
        exit_codes: Mapping[str, ExitCode] | None = None,
        error_enums: tuple[str, ...] | None = None,
    ) -> None:
        self._process_class: type[CalcJob] = process_class
        self._task_spec: TaskIR = TaskIR.from_process(
            process_class,
            declared_inputs=_declared_namespace(inputs),
            declared_outputs=_declared_namespace(outputs, leaves=True),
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

    def bind(self, alias: str | None = None, catch: bool | None = None) -> _ConfiguredBoundary[t.Any, t.Any]:
        """Apply call-site options without invoking; call the result in a `@graph` body.

        :param alias: an explicit call-site name, unique within the graph.
        :param catch: trap declared failures into `value`/`error` arms instead of failing.
        :return: a configured boundary awaiting invocation.
        """
        checked_alias, checked_catch = _checked_bind_options(alias, False if catch is None else catch)
        if checked_catch and not _catchable(self):
            msg = '`catch=True` requires a task with declared failures.'
            raise GraphTypeCheckError(msg)
        return _ConfiguredBoundary(self, alias=checked_alias, catch=checked_catch)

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
    ) -> None:
        self._process_class: type[WorkChain] = process_class
        self._task_spec: TaskIR = TaskIR.from_process(
            process_class,
            declared_inputs=_declared_namespace(inputs),
            declared_outputs=_declared_namespace(outputs, leaves=True),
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

    def bind(self, alias: str | None = None, catch: bool | None = None) -> _ConfiguredBoundary[t.Any, t.Any]:
        """Apply call-site options without invoking; call the result in a `@graph` body.

        :param alias: an explicit call-site name, unique within the graph.
        :param catch: trap declared failures into `value`/`error` arms instead of failing.
        :return: a configured boundary awaiting invocation.
        """
        checked_alias, checked_catch = _checked_bind_options(alias, False if catch is None else catch)
        if checked_catch and not _catchable(self):
            msg = '`catch=True` requires a task with declared failures.'
            raise GraphTypeCheckError(msg)
        return _ConfiguredBoundary(self, alias=checked_alias, catch=checked_catch)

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
        msg = 'name multiple task outputs with a PortModel instead of a tuple.'
        raise GraphTypeCheckError(msg)
    if annotation is inspect.Signature.empty:
        msg = (
            'tasks require a return annotation to wire their outputs; '
            'annotate the function or wrap third-party functions in an annotated one.'
        )
        raise GraphTypeCheckError(msg)


def _snapshot_task_default(default: object) -> object:
    """Freeze factories but leave ordinary process input defaults unchanged."""
    return json_serialize_port_default(default) if callable(default) else default


def _helper_node_type(value: object, seen: set[int]) -> type[Data] | None:
    """Find nested Data without repeatedly visiting shared or cyclic containers."""
    if isinstance(value, Data):
        return type(value)
    if id(value) in seen:
        return None
    members: Iterable[object]
    if isinstance(value, Mapping):
        members = (item for pair in value.items() for item in pair)
    elif isinstance(value, Collection) and not isinstance(value, (str, bytes, bytearray)):
        members = value
    else:
        return None
    seen.add(id(value))
    for member in members:
        if kind := _helper_node_type(member, seen):
            return kind
    return None


def _helper_node_types(annotation: object) -> tuple[type[Data], ...]:
    """Inspect return annotations before port unions discard collection member information."""
    annotation = _unwrap_annotated(_expanded_annotation(annotation))
    if isinstance(annotation, type) and issubclass(annotation, Data):
        return (annotation,)
    return tuple(dict.fromkeys(kind for child in t.get_args(annotation) for kind in _helper_node_types(child)))


def _check_helper_return(function: Callable[..., t.Any], annotation: object) -> None:
    """Reject Data in a helper return before unions erase collection member types."""
    if not (stored := _helper_node_types(annotation)):
        return
    names: str = ', '.join(f'`{kind.__name__}`' for kind in stored)
    msg: str = (
        f'helper `{function.__name__}` returns the stored node type {names}, but a helper result is a plain '
        'Python value without a node; return the native value, or drop `helper=True` to store the result '
        'as a task output.'
    )
    raise GraphTypeCheckError(msg)


def _build_task(
    function: type[CalcJob] | type[WorkChain] | Callable[P, R],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
    helper: bool = False,
) -> CalcJobTaskHandle | WorkChainTaskHandle | FunctionTaskHandle[P, R]:
    """Construct a task handle with static outputs and fixed graph inputs."""
    _check_task_contract(function, declares_ports=bool(inputs or outputs), outputs=outputs, errors=errors)
    if inspect.isclass(function) and issubclass(function, CalcJob):
        exit_codes, error_enums = _error_codes(errors) if errors is not None else ({}, ())
        return CalcJobTaskHandle(
            function, inputs=inputs, outputs=outputs, exit_codes=exit_codes, error_enums=error_enums
        )
    if inspect.isclass(function) and issubclass(function, WorkChain):
        exit_codes, error_enums = _error_codes(errors) if errors is not None else ({}, ())
        return WorkChainTaskHandle(
            function, inputs=inputs, outputs=outputs, exit_codes=exit_codes, error_enums=error_enums
        )
    assert not inspect.isclass(function)
    returned = t.get_type_hints(function, include_extras=True).get('return')
    if helper:
        _check_helper_return(function, returned)
    decorated = process_function(node_class=TaskNode, base_class=TaskProcess)(function)
    typevar_inputs, typevar_output = _typevar_positions(function)
    _, exit_codes = _result_contract(returned)
    return FunctionTaskHandle(
        decorated,
        typevar_inputs=typevar_inputs,
        typevar_output=typevar_output,
        exit_codes=exit_codes,
        helper=helper,
    )


def _function_identifier(function: Callable[..., t.Any]) -> str:
    """Return the function identifier; unimportable modules persist through pickled executors."""
    if not inspect.isfunction(function):
        raise GraphLanguageError('Registered declarations must be Python functions, not process classes or builders')
    if function.__qualname__ != function.__name__:
        raise GraphLanguageError('Registered functions must be defined at module scope, not nested in other code')
    try:
        validate_link_label(function.__name__)
    except ValueError as exception:
        msg = (
            f'declaration name `{function.__name__}` is invalid as a link label ({exception}); '
            + 'use alphanumerics and underscores without leading or trailing underscores instead'
        )
        raise GraphLanguageError(msg) from exception
    return f'{function.__module__}:{function.__name__}'


# `type[CalcJob]`/`type[WorkChain]` intentionally precede `Callable`: classes are
# callable, so the general overload would swallow them (binding `R` to the instance).
# Overload resolution tries these first, which both checkers honor at call sites;
# the `overload-overlap` ignores below record that this overlap is deliberate.
@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[CalcJob],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> CalcJobTaskHandle: ...


@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[WorkChain],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> WorkChainTaskHandle: ...


@t.overload
def task(function: Callable[P, R], *, helper: bool = False) -> FunctionTaskHandle[P, R]: ...


@t.overload
def task(
    function: None = None,
    *,
    helper: bool = False,
) -> Callable[
    [Callable[P, R] | type[CalcJob] | type[WorkChain]],
    FunctionTaskHandle[P, R] | CalcJobTaskHandle | WorkChainTaskHandle,
]: ...


def task(
    function: Callable[..., t.Any] | type[CalcJob] | type[WorkChain] | None = None,
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
    helper: bool = False,
) -> t.Any:
    """Register an importable task with static ports and fixed graph inputs.

    Accepts a task function, a `CalcJob` subclass, or a `WorkChain` subclass.
    Task inputs can come from graph inputs or earlier task outputs.
    Execution inputs for `CalcJob` and `WorkChain` tasks may also come from `runtime_config` at launch.

    :param function: the function, `CalcJob` subclass, or `WorkChain` subclass to decorate.
    :param inputs: names and node types inside dynamic input namespaces of a process class,
        e.g. ``{'nodes': {'text': SinglefileData}}``.
    :param outputs: names and node types of the dynamic outputs of a process class.
    :param errors: an `ExitCodeEnum` subclass, or a union of them, mapping the exit
        statuses a `CalcJob` or `WorkChain` task may finish with onto declared failures.
    :param helper: mark a task function as a helper. Calling a helper runs it as plain Python,
        without a process, a node, or a checkpoint; in a graph body it runs inside the Python
        block holding the call. A helper must be pure and deterministic, because a graph that
        resumes from an earlier checkpoint runs that block again.
    :return: a callable, launchable task handle.
    :raises GraphValidationError: if `helper` is not a boolean.
    :raises GraphTypeCheckError: if `helper` is set for a process class, or for a function that returns
        no single plain value.
    """
    if not isinstance(t.cast(object, helper), bool):
        msg = f'`helper` must be a boolean, not {helper!r}.'
        raise GraphValidationError(msg)

    def decorate(target: Callable[..., t.Any] | type[CalcJob] | type[WorkChain]) -> t.Any:
        """Validate the importable task reference and construct its process wrapper."""
        if not inspect.isclass(target):
            _function_identifier(target)
        elif helper:
            msg = (
                f'`helper=True` applies to task functions; `{target.__name__}` is a process class, '
                'which always runs as a process; drop `helper=True`.'
            )
            raise GraphTypeCheckError(msg)
        return _build_task(target, inputs=inputs, outputs=outputs, errors=errors, helper=helper)

    if function is not None:
        return decorate(function)

    return decorate
