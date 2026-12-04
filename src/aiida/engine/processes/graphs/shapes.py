###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Native value types and separate declarations for process boundaries."""

from __future__ import annotations

import functools
import math
import operator
import typing as t
from collections.abc import Mapping
from dataclasses import dataclass, replace

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.port_model import (
    PortField,
    _fields_of,
    _namespace_value,
    _port_durable,
    _port_field,
    _without_marks,
)
from aiida.engine.processes.ports import _infer_runtime_types

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.lowering import GraphHandle
    from aiida.engine.processes.graphs.tasks import CalcJobTaskHandle, FunctionTaskHandle, WorkChainTaskHandle

__all__ = (
    'Forward',
    'LeafPortDeclaration',
    'PortDeclaration',
    'PortNamespaceDeclaration',
    'dump_shape',
    'load_shape',
    'namespace_shape_for',
    'shape_for_annotation',
)


@dataclass(frozen=True, kw_only=True)
class LeafType:
    """The types of one present value, independent of any input or output port."""

    types: tuple[type, ...] | None = None
    element: ValueType | None = None


@dataclass(frozen=True, kw_only=True)
class NamespaceType:
    """The value types of the named fields of a namespace."""

    fields: tuple[tuple[str, ValueType], ...] = ()

    def select(self, name: str) -> ValueType:
        """Return the type of a declared field."""
        for field_name, value_type in self.fields:
            if name == field_name:
                return value_type
        raise KeyError(name)


ValueType: t.TypeAlias = LeafType | NamespaceType


@dataclass(frozen=True, kw_only=True)
class _PortDeclarationFields:
    """Requiredness, documentation and defaults of a declaration used to build ports."""

    required: bool = True
    help: str | None = None
    default: object = UNSPECIFIED


@dataclass(frozen=True, kw_only=True)
class LeafPortDeclaration(_PortDeclarationFields):
    """One value with optional valid types and an optional member contract."""

    types: tuple[type, ...] | None = None
    element: PortDeclaration | None = None
    mutable: bool = False
    durable: bool = True


@dataclass(frozen=True, kw_only=True)
class PortNamespaceDeclaration(_PortDeclarationFields):
    """Fixed fields declared by a PortModel or a flat set of named output ports."""

    fields: tuple[tuple[str, PortDeclaration], ...] = ()

    def select(self, name: str) -> PortDeclaration:
        """Return a declared field's contract, or reject an unknown field."""
        for field_name, shape in self.fields:
            if name == field_name:
                return shape
        raise KeyError(name)


PortDeclaration: t.TypeAlias = LeafPortDeclaration | PortNamespaceDeclaration


@t.overload
def value_type_of(shape: LeafPortDeclaration) -> LeafType: ...


@t.overload
def value_type_of(shape: PortNamespaceDeclaration) -> NamespaceType: ...


def value_type_of(shape: PortDeclaration) -> ValueType:
    """Project a boundary declaration onto its value type without its port policies."""
    if isinstance(shape, LeafPortDeclaration):
        return LeafType(
            types=shape.types,
            element=value_type_of(shape.element) if shape.element is not None else None,
        )
    return NamespaceType(fields=tuple((name, value_type_of(child)) for name, child in shape.fields))


def required_shape(value_type: ValueType) -> PortDeclaration:
    """Declare a value at a boundary that is guaranteed to supply it."""
    if isinstance(value_type, LeafType):
        return LeafPortDeclaration(
            types=value_type.types,
            element=required_shape(value_type.element) if value_type.element is not None else None,
        )
    return PortNamespaceDeclaration(fields=tuple((name, required_shape(child)) for name, child in value_type.fields))


def value_type_at(scope: NamespaceType, path: str) -> ValueType | None:
    """Find a value type at a dotted path without any notion of absence."""
    value_type: ValueType = scope
    for segment in path.split('.') if path else ():
        if not isinstance(value_type, NamespaceType):
            return None
        try:
            value_type = value_type.select(segment)
        except KeyError:
            return None
    return value_type


def input_guarantees_value(shape: PortDeclaration) -> bool:
    """Return whether launch preparation supplies a value even if the caller omits it."""
    return shape.required or shape.default is not UNSPECIFIED


def input_field(namespace: PortNamespaceDeclaration, name: str) -> PortDeclaration:
    """Resolve an input field, whose default only applies when its namespace is present."""
    child = namespace.select(name)
    if input_guarantees_value(namespace):
        return child
    return replace(child, required=False, default=UNSPECIFIED)


def shape_at(scope: PortNamespaceDeclaration, path: str, *, use_input_defaults: bool = False) -> PortDeclaration | None:
    """Find a declaration, accounting for ancestor presence and input defaults if applicable."""
    shape: PortDeclaration = scope
    for segment in path.split('.') if path else ():
        if not isinstance(shape, PortNamespaceDeclaration):
            return None
        try:
            if use_input_defaults:
                shape = input_field(shape, segment)
            else:
                child = shape.select(segment)
                shape = child if shape.required or not child.required else replace(child, required=False)
        except KeyError:
            return None
    return shape


def _checkpoint_shape(shape: PortDeclaration) -> PortDeclaration:
    """Make every leaf checkpoint-only without changing its type or requiredness."""
    if isinstance(shape, LeafPortDeclaration):
        return replace(shape, durable=False)
    return replace(shape, fields=tuple((name, _checkpoint_shape(child)) for name, child in shape.fields))


def _is_type_var(annotation: object) -> bool:
    """Return whether an annotation is a `TypeVar`, on any supported Python version."""
    return type(annotation).__name__ == 'TypeVar' and hasattr(annotation, '__constraints__')


def _contains_typevar(annotation: t.Any) -> bool:
    """Return whether a `TypeVar` hides inside a generic annotation."""
    return any(_is_type_var(arg) or _contains_typevar(arg) for arg in t.get_args(_without_marks(annotation)))


def _expand_typevar(annotation: t.Any) -> t.Any:
    """Return the union a bare `TypeVar` declares: constraints, bound, or open."""
    constraints = annotation.__constraints__
    if constraints:
        return functools.reduce(operator.or_, constraints)
    if isinstance(annotation.__bound__, type):
        return annotation.__bound__
    return t.Any


def _expanded_annotation(annotation: t.Any) -> t.Any:
    """Expand a bare `TypeVar`, rejecting nested generics."""
    bare = _without_marks(annotation)
    if _is_type_var(bare):
        return _expand_typevar(bare)
    if _contains_typevar(bare):
        msg = 'type variables declare whole ports, not nested generics; declare concrete types instead.'
        raise GraphTypeCheckError(msg)
    return annotation


class Forward:
    """Mirror a task's input contract: `bundle: Annotated[Any, Forward(task, exclude=...)]`."""

    def __init__(
        self,
        task: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle,
        *,
        exclude: tuple[str, ...] | list[str] | str = (),
    ) -> None:
        self.task = task
        self.exclude = _checked_excludes(exclude)


def _checked_excludes(exclude: t.Any) -> tuple[str, ...]:
    """Normalize exclusions to a tuple, accepting a single string as one path."""
    names = (exclude,) if isinstance(exclude, str) else tuple(exclude)
    for name in names:
        if not isinstance(name, str):
            msg = (
                'forward exclusions name input paths, so exclusions must be strings; '
                + f'{name!r} is not excludable; pass dotted input paths instead'
            )
            raise GraphLanguageError(msg)
    return tuple(names)


def _forward_marker(annotation: t.Any) -> Forward | None:
    """Return the `Forward` marker of an annotated declaration, if present."""
    if t.get_origin(annotation) is t.Annotated:
        for mark in t.get_args(annotation)[1:]:
            if isinstance(mark, Forward):
                return mark
    return None


def _shape_paths(shape: PortNamespaceDeclaration, *, path: str = '') -> set[str]:
    """Return every input path of a namespace shape."""
    paths = set()
    for name, child in shape.fields:
        location = f'{path}.{name}' if path else name
        paths.add(location)
        if isinstance(child, PortNamespaceDeclaration):
            paths |= _shape_paths(child, path=location)
    return paths


def _without_excluded(
    shape: PortNamespaceDeclaration, excludes: tuple[str, ...], *, path: str = ''
) -> PortNamespaceDeclaration:
    """Drop excluded input paths from a namespace shape."""
    fields: list[tuple[str, PortDeclaration]] = []
    for name, child in shape.fields:
        location = f'{path}.{name}' if path else name
        if location in excludes:
            continue
        if isinstance(child, PortNamespaceDeclaration):
            pruned = _without_excluded(child, excludes, path=location)
            fields.append((name, pruned))
            continue
        fields.append((name, child))
    return PortNamespaceDeclaration(
        fields=tuple(fields), required=shape.required, help=shape.help, default=shape.default
    )


def _forwarded_shape(
    task: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle,
    exclude: tuple[str, ...],
) -> PortNamespaceDeclaration:
    """Return a task's input contract, minus exclusions, for one graph input namespace."""
    from aiida.engine.processes.graphs.lowering import GraphHandle

    if isinstance(task, GraphHandle):
        shape = task.build().input_declaration
    else:
        spec = getattr(task, '_task_spec', None)
        if spec is None:
            msg = (
                'forward declarations mirror task inputs, so only tasks and graphs forward; '
                + f'{task!r} is neither; pass a task handle instead'
            )
            raise GraphLanguageError(msg)
        shape = spec.input_declaration
    paths = _shape_paths(shape)
    for excluded in exclude:
        if excluded not in paths and not any(path.startswith(excluded + '.') for path in paths):
            msg = (
                'exclusions drop declared inputs, so exclusions name declared input paths; '
                + f'`{excluded}` matches no input here; exclude a declared input path instead'
            )
            raise GraphLanguageError(msg)
    return _without_excluded(shape, exclude)


def _element_shape(annotation: t.Any) -> PortDeclaration | None:
    """Return the member contract of a `list[T]` or `dict[str, T]` declaration, if any."""
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.container import DataList as _DataList

    bare = _without_marks(annotation)
    origin = t.get_origin(bare)
    arguments = t.get_args(bare)
    if origin is list and len(arguments) == 1:
        return shape_for_annotation(arguments[0])
    if origin is dict and len(arguments) == 2 and arguments[0] is str:
        return shape_for_annotation(arguments[1])
    if origin in (_DataList, _DataDict) and len(arguments) == 1:
        return shape_for_annotation(arguments[0])
    if origin is _DataDict and len(arguments) == 2 and arguments[0] is str:
        # Tolerate a two-argument spelling; the container holds one member kind.
        return shape_for_annotation(arguments[1])
    return None


def _container_types(annotation: t.Any) -> tuple[type, ...] | None:
    """Return the container kind for typed collections, including `DataList`/`DataDict`."""
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.container import DataList as _DataList

    bare = _without_marks(annotation)
    origin = t.get_origin(bare)
    if origin is list:
        return (list,)
    if origin is dict:
        return (dict,)
    if origin is _DataList:
        return (_DataList,)
    if origin is _DataDict:
        return (_DataDict,)
    return None


def shape_for_annotation(
    annotation: object,
    *,
    required: bool = True,
    default: object = UNSPECIFIED,
    help: str | None = None,
    mutable: bool = False,
) -> PortDeclaration:
    """Capture a Python declaration without constructing engine input or output ports."""
    if default is not UNSPECIFIED:
        if callable(default):
            try:
                default = default()
            except Exception as exception:
                msg = 'a default factory failed; declare a plain value or a working factory instead.'
                raise GraphTypeCheckError(msg) from exception
        default = json_default(default)
    contract = _port_field(annotation)
    resolved_help = help or contract.help
    try:
        durable = _port_durable(annotation)
    except TypeError as exception:
        raise GraphTypeCheckError(str(exception)) from exception
    marker = _forward_marker(annotation)
    if marker is not None:
        return _forwarded_shape(marker.task, marker.exclude)
    annotation = _without_marks(annotation)
    annotation = _expanded_annotation(annotation)
    fields = _fields_of(annotation)
    if fields is None:
        inferred = _infer_runtime_types(annotation) or _container_types(annotation)
        return LeafPortDeclaration(
            types=inferred or None,
            element=_element_shape(annotation),
            required=required,
            default=default,
            help=resolved_help,
            mutable=mutable or contract.mutable,
            durable=durable,
        )
    if not durable:
        msg = 'checkpoint-only policy must be set on leaf ports, not namespaces.'
        raise GraphTypeCheckError(msg)
    return PortNamespaceDeclaration(
        fields=tuple(
            (
                field.name,
                shape_for_annotation(
                    t.Annotated[field.annotation, PortField(durable=field.durable)],
                    required=field.required,
                    default=field.default,
                    help=field.help,
                    mutable=field.mutable,
                ),
            )
            for field in fields
        ),
        required=required,
        default=default,
        help=resolved_help,
    )


def namespace_shape_for(
    hints: Mapping[str, object], names: tuple[str, ...], defaults: Mapping[str, object] | None = None
) -> PortNamespaceDeclaration:
    """Capture the named inputs of a source graph."""
    given = defaults or {}
    return PortNamespaceDeclaration(
        fields=tuple(
            (
                name,
                shape_for_annotation(hints.get(name), required=name not in given, default=given.get(name, UNSPECIFIED)),
            )
            for name in names
        )
    )


def json_default(value: object) -> object:
    """Copy finite JSON defaults, rejecting identities and executable values."""
    value = _namespace_value(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, list):
        return [json_default(item) for item in value]
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return {key: json_default(item) for key, item in value.items()}
    msg = f'graph default of type `{type(value).__name__}` is not a finite JSON value.'
    raise GraphTypeCheckError(msg)


def dump_shape(shape: PortDeclaration, *, defaults: bool = True) -> dict[str, t.Any]:
    """Serialize a native value contract; no process-port properties are persisted."""
    result: dict[str, t.Any] = {'required': shape.required, 'help': shape.help}
    if defaults and shape.default is not UNSPECIFIED:
        result['default'] = json_default(shape.default)
    if isinstance(shape, LeafPortDeclaration):
        result.update(
            kind='leaf',
            types=None
            if shape.types is None
            else [None if kind is type(None) else get_object_loader().identify_object(kind) for kind in shape.types],
        )
        if shape.mutable:
            result['mutable'] = True
        if shape.element is not None:
            result['element'] = dump_shape(shape.element, defaults=defaults)
        if not shape.durable:
            result['durable'] = False
    elif isinstance(shape, PortNamespaceDeclaration):
        result.update(
            kind='namespace', fields={name: dump_shape(field, defaults=defaults) for name, field in shape.fields}
        )
    return result


def load_shape(data: Mapping[str, t.Any]) -> PortDeclaration:
    """Restore a native contract without importing or constructing process ports."""
    for key in ('required', 'kind'):
        if key not in data:
            msg = f'malformed shape declaration; missing key {key!r}.'
            raise GraphTypeCheckError(msg)
    required, help = data['required'], data.get('help')
    if not isinstance(required, bool) or (help is not None and not isinstance(help, str)):
        msg = 'shape declarations require boolean requiredness and string help.'
        raise GraphTypeCheckError(msg)
    default = json_default(data['default']) if 'default' in data else UNSPECIFIED
    if data['kind'] == 'leaf':
        types = data.get('types')
        mutable = data.get('mutable', False)
        durable = data.get('durable', True)
        if not isinstance(mutable, bool) or not isinstance(durable, bool):
            msg = 'shape declarations require boolean mutable and durable flags.'
            raise GraphTypeCheckError(msg)
        element_data = data.get('element')
        return LeafPortDeclaration(
            mutable=mutable,
            durable=durable,
            types=None
            if types is None
            else tuple(type(None) if kind is None else get_object_loader().load_object(kind) for kind in types),
            element=load_shape(element_data) if element_data is not None else None,
            required=required,
            help=help,
            default=default,
        )
    if data['kind'] == 'namespace':
        if 'extra' in data:
            msg = 'dynamic graph namespaces are not supported.'
            raise GraphTypeCheckError(msg)
        if 'fields' not in data:
            msg = "malformed shape declaration; missing key 'fields'."
            raise GraphTypeCheckError(msg)
        return PortNamespaceDeclaration(
            fields=tuple((name, load_shape(field)) for name, field in data['fields'].items()),
            required=required,
            help=help,
            default=default,
        )
    msg = f'Unknown graph value shape `{data["kind"]}`.'
    raise GraphTypeCheckError(msg)
