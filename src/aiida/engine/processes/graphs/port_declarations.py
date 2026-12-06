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
import inspect
import math
import operator
import typing as t
from collections.abc import Mapping
from dataclasses import dataclass, replace

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.generic.ports import UNSPECIFIED, VALIDATOR_TYPE
from aiida.engine.processes.port_model import _fields_of, _namespace_value, _port_field, _unwrap_annotated
from aiida.engine.processes.ports import _infer_node_types, _infer_runtime_types, _is_union
from aiida.orm.nodes.data.container import DataDict, DataList
from aiida.orm.nodes.data.data import Data

if t.TYPE_CHECKING:
    from aiida.engine.processes.graphs.lowering import GraphHandle
    from aiida.engine.processes.graphs.tasks import CalcJobTaskHandle, FunctionTaskHandle, WorkChainTaskHandle

__all__ = (
    'Forward',
    'LeafPortDeclaration',
    'PortDeclaration',
    'PortNamespaceDeclaration',
    'declaration_for_annotation',
    'dump_declaration',
    'json_serialize_port_default',
    'load_declaration',
    'namespace_declaration_for',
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
    validator: str | None = None


@dataclass(frozen=True, kw_only=True)
class LeafPortDeclaration(_PortDeclarationFields):
    """One value with optional valid types and an optional member contract."""

    types: tuple[type, ...] | None = None
    element: PortDeclaration | None = None
    mutable: bool = False


@dataclass(frozen=True, kw_only=True)
class PortNamespaceDeclaration(_PortDeclarationFields):
    """Fixed fields declared by a PortModel or a flat set of named output ports."""

    fields: tuple[tuple[str, PortDeclaration], ...] = ()

    def select(self, name: str) -> PortDeclaration:
        """Return a declared field's contract, or reject an unknown field."""
        for field_name, declaration in self.fields:
            if name == field_name:
                return declaration
        raise KeyError(name)


PortDeclaration: t.TypeAlias = LeafPortDeclaration | PortNamespaceDeclaration


def without_port_validators(declaration: PortDeclaration) -> PortDeclaration:
    """Keep the value contract but leave executable behavior on the original boundary."""
    if isinstance(declaration, PortNamespaceDeclaration):
        return replace(
            declaration,
            validator=None,
            fields=tuple((name, without_port_validators(child)) for name, child in declaration.fields),
        )
    return replace(declaration, validator=None)


def join_declarations(first: PortDeclaration, second: PortDeclaration, *, context: str) -> PortDeclaration:
    """Combine the alternatives for a binding with the same shape on both paths."""
    required = first.required and second.required
    if isinstance(first, LeafPortDeclaration) and isinstance(second, LeafPortDeclaration):
        types = (
            None if first.types is None or second.types is None else tuple(dict.fromkeys((*first.types, *second.types)))
        )
        element = (
            join_declarations(first.element, second.element, context=context)
            if first.element is not None and second.element is not None
            else None
        )
        return LeafPortDeclaration(types=types, element=element, required=required)
    if isinstance(first, PortNamespaceDeclaration) and isinstance(second, PortNamespaceDeclaration):
        fields = dict(second.fields)
        if fields.keys() == dict(first.fields).keys():
            return PortNamespaceDeclaration(
                required=required,
                fields=tuple(
                    (name, join_declarations(child, fields[name], context=context)) for name, child in first.fields
                ),
            )
    raise GraphTypeCheckError(context)


def stored_declaration(declaration: PortDeclaration) -> PortDeclaration:
    """Describe the value after graph input serialization, without converting collection members."""
    if isinstance(declaration, PortNamespaceDeclaration):
        return replace(
            declaration, fields=tuple((name, stored_declaration(value)) for name, value in declaration.fields)
        )
    kinds = tuple(
        node_type
        for kind in declaration.types or ()
        for node_type in ((type(None),) if kind is type(None) else _infer_node_types(kind) or (Data,))
    )
    return replace(declaration, types=tuple(dict.fromkeys(kinds)) or (Data,))


@t.overload
def value_type_of(declaration: LeafPortDeclaration) -> LeafType: ...


@t.overload
def value_type_of(declaration: PortNamespaceDeclaration) -> NamespaceType: ...


def value_type_of(declaration: PortDeclaration) -> ValueType:
    """Project a boundary declaration onto its value type without its port policies."""
    if isinstance(declaration, LeafPortDeclaration):
        return LeafType(
            types=declaration.types,
            element=value_type_of(declaration.element) if declaration.element is not None else None,
        )
    return NamespaceType(fields=tuple((name, value_type_of(child)) for name, child in declaration.fields))


def required_declaration(value_type: ValueType) -> PortDeclaration:
    """Declare a value at a boundary that is guaranteed to supply it."""
    if isinstance(value_type, LeafType):
        return LeafPortDeclaration(
            types=value_type.types,
            element=required_declaration(value_type.element) if value_type.element is not None else None,
        )
    return PortNamespaceDeclaration(
        fields=tuple((name, required_declaration(child)) for name, child in value_type.fields)
    )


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


def input_guarantees_value(declaration: PortDeclaration) -> bool:
    """Return whether launch preparation supplies a value even if the caller omits it."""
    return declaration.required or declaration.default is not UNSPECIFIED


def input_field(namespace: PortNamespaceDeclaration, name: str) -> PortDeclaration:
    """Resolve an input field, whose default only applies when its namespace is present."""
    child = namespace.select(name)
    if input_guarantees_value(namespace):
        return child
    return replace(child, required=False, default=UNSPECIFIED)


def declaration_at(
    scope: PortNamespaceDeclaration, path: str, *, use_input_defaults: bool = False
) -> PortDeclaration | None:
    """Find a declaration, accounting for ancestor presence and input defaults if applicable."""
    declaration: PortDeclaration = scope
    for segment in path.split('.') if path else ():
        if not isinstance(declaration, PortNamespaceDeclaration):
            return None
        try:
            if use_input_defaults:
                declaration = input_field(declaration, segment)
            else:
                child = declaration.select(segment)
                declaration = child if declaration.required or not child.required else replace(child, required=False)
        except KeyError:
            return None
    return declaration


def _is_type_var(annotation: object) -> bool:
    """Return whether an annotation is a `TypeVar`, on any supported Python version."""
    return type(annotation).__name__ == 'TypeVar' and hasattr(annotation, '__constraints__')


def _contains_typevar(annotation: t.Any) -> bool:
    """Return whether a `TypeVar` hides inside a generic annotation."""
    return any(_is_type_var(arg) or _contains_typevar(arg) for arg in t.get_args(_unwrap_annotated(annotation)))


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
    bare = _unwrap_annotated(annotation)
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


def _declaration_paths(declaration: PortNamespaceDeclaration, *, path: str = '') -> set[str]:
    """Return every input path of a namespace declaration."""
    paths = set()
    for name, child in declaration.fields:
        location = f'{path}.{name}' if path else name
        paths.add(location)
        if isinstance(child, PortNamespaceDeclaration):
            paths |= _declaration_paths(child, path=location)
    return paths


def _without_excluded(
    declaration: PortNamespaceDeclaration, excludes: tuple[str, ...], *, path: str = ''
) -> PortNamespaceDeclaration:
    """Drop excluded input paths from a namespace declaration."""
    fields: list[tuple[str, PortDeclaration]] = []
    for name, child in declaration.fields:
        location = f'{path}.{name}' if path else name
        if location in excludes:
            continue
        if isinstance(child, PortNamespaceDeclaration):
            pruned = _without_excluded(child, excludes, path=location)
            fields.append((name, pruned))
            continue
        fields.append((name, child))
    return PortNamespaceDeclaration(
        fields=tuple(fields), required=declaration.required, help=declaration.help, default=declaration.default
    )


def _forwarded_declaration(
    task: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle,
    exclude: tuple[str, ...],
) -> PortNamespaceDeclaration:
    """Return a task's input contract, minus exclusions, for one graph input namespace."""
    from aiida.engine.processes.graphs.lowering import GraphHandle

    if isinstance(task, GraphHandle):
        declaration = task.build().input_declaration
    else:
        spec = getattr(task, '_task_spec', None)
        if spec is None:
            msg = (
                'forward declarations mirror task inputs, so only tasks and graphs forward; '
                + f'{task!r} is neither; pass a task handle instead'
            )
            raise GraphLanguageError(msg)
        declaration = spec.input_declaration
    paths = _declaration_paths(declaration)
    for excluded in exclude:
        if excluded not in paths and not any(path.startswith(excluded + '.') for path in paths):
            msg = (
                'exclusions drop declared inputs, so exclusions name declared input paths; '
                + f'`{excluded}` matches no input here; exclude a declared input path instead'
            )
            raise GraphLanguageError(msg)
    return _without_excluded(declaration, exclude)


def declaration_for_annotation(
    annotation: object,
    *,
    required: bool = True,
    default: object = UNSPECIFIED,
    help: str | None = None,
    mutable: bool = False,
    include_defaults: bool = True,
    validator: VALIDATOR_TYPE | None = None,
) -> PortDeclaration:
    """Capture a Python declaration without constructing engine input or output ports.

    :param include_defaults: Whether to evaluate and retain defaults. Output contracts do not supply defaults.
    """
    if not include_defaults:
        default = UNSPECIFIED
    if default is not UNSPECIFIED:
        default = json_serialize_port_default(default)
    contract = _port_field(annotation)
    resolved_help = help or contract.help
    check = validator if validator is not None else contract.validator
    validator_id = _validator_identifier(check) if check is not None else None
    marker = _forward_marker(annotation)
    if marker is not None:
        return replace(_forwarded_declaration(marker.task, marker.exclude), validator=validator_id)
    annotation = _unwrap_annotated(annotation)
    annotation = _expanded_annotation(annotation)
    fields = _fields_of(annotation)
    if fields is None:
        alternatives = (
            tuple(_unwrap_annotated(item) for item in t.get_args(annotation))
            if _is_union(annotation)
            else (annotation,)
        )
        elements: list[PortDeclaration | None] = []
        for alternative in alternatives:
            if alternative is type(None):
                continue
            origin = t.get_origin(alternative)
            if origin is None or alternative in (t.List, t.Dict):  # noqa: UP006 - recognize unparameterized aliases
                elements.append(None)
                continue
            if origin in (DataList, DataDict):
                msg = 'Declare graph collections with `list[T]` or `dict[str, T]`, not parameterized ORM containers.'
                raise GraphTypeCheckError(msg)
            arguments = t.get_args(alternative)
            if origin is list and len(arguments) == 1:
                member = arguments[0]
            elif origin is dict and len(arguments) == 2 and arguments[0] is str:
                member = arguments[1]
            else:
                msg = f'Unsupported graph annotation `{alternative}`; use `list[T]` or `dict[str, T]`.'
                raise GraphTypeCheckError(msg)
            element = declaration_for_annotation(member, include_defaults=False)
            if element != without_port_validators(element):
                msg = 'collection members cannot declare port validators; validate the collection port instead.'
                raise GraphTypeCheckError(msg)
            elements.append(element)
        inferred = _infer_runtime_types(annotation)
        return LeafPortDeclaration(
            types=inferred or None,
            # One member contract cannot describe different whole-value alternatives.
            element=elements[0] if len(elements) == 1 else None,
            required=required,
            default=default,
            help=resolved_help,
            mutable=mutable or contract.mutable,
            validator=validator_id,
        )
    return PortNamespaceDeclaration(
        fields=tuple(
            (
                field.name,
                declaration_for_annotation(
                    field.annotation,
                    required=field.required,
                    default=field.default,
                    help=field.help,
                    mutable=field.mutable,
                    include_defaults=include_defaults,
                    validator=field.validator,
                ),
            )
            for field in fields
        ),
        required=required,
        default=default,
        help=resolved_help,
        validator=validator_id,
    )


def _validator_identifier(validator: VALIDATOR_TYPE) -> str:
    """Reference executable behavior by name without serializing the callable."""
    msg = f'port validator {validator!r} must be an importable module-level function.'
    if not inspect.isfunction(validator):
        raise GraphTypeCheckError(msg)
    loader = get_object_loader()
    try:
        identifier = loader.identify_object(validator)
        if loader.load_object(identifier) is validator:
            return identifier
    except ImportError as exception:
        raise GraphTypeCheckError(msg) from exception
    raise GraphTypeCheckError(msg)


def namespace_declaration_for(
    hints: Mapping[str, object], names: tuple[str, ...], defaults: Mapping[str, object] | None = None
) -> PortNamespaceDeclaration:
    """Capture the named inputs of a source graph."""
    given = defaults or {}
    return PortNamespaceDeclaration(
        fields=tuple(
            (
                name,
                declaration_for_annotation(
                    hints.get(name), required=name not in given, default=given.get(name, UNSPECIFIED)
                ),
            )
            for name in names
        )
    )


def json_serialize_port_default(default: object) -> object:
    """Evaluate a zero-argument default factory while declaring the input and copy the result."""
    if callable(default):
        try:
            default = default()
        except Exception as exception:
            msg = 'a default factory failed; declare a plain value or a working factory instead.'
            raise GraphTypeCheckError(msg) from exception
    return json_default(default)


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


def dump_declaration(declaration: PortDeclaration, *, defaults: bool = True) -> dict[str, t.Any]:
    """Serialize a native value contract; no process-port properties are persisted."""
    result: dict[str, t.Any] = {'required': declaration.required, 'help': declaration.help}
    if defaults and declaration.default is not UNSPECIFIED:
        result['default'] = json_default(declaration.default)
    if declaration.validator is not None:
        result['validator'] = declaration.validator
    if isinstance(declaration, LeafPortDeclaration):
        result.update(
            kind='leaf',
            types=None
            if declaration.types is None
            else [
                None if kind is type(None) else get_object_loader().identify_object(kind) for kind in declaration.types
            ],
        )
        if declaration.mutable:
            result['mutable'] = True
        if declaration.element is not None:
            result['element'] = dump_declaration(declaration.element, defaults=defaults)
    elif isinstance(declaration, PortNamespaceDeclaration):
        result.update(
            kind='namespace',
            fields={name: dump_declaration(field, defaults=defaults) for name, field in declaration.fields},
        )
    return result


def load_declaration(data: Mapping[str, t.Any]) -> PortDeclaration:
    """Restore a native contract without importing or constructing process ports."""
    for key in ('required', 'kind'):
        if key not in data:
            msg = f'malformed port declaration; missing key {key!r}.'
            raise GraphTypeCheckError(msg)
    required, help = data['required'], data.get('help')
    if not isinstance(required, bool) or (help is not None and not isinstance(help, str)):
        msg = 'port declarations require boolean requiredness and string help.'
        raise GraphTypeCheckError(msg)
    default = json_default(data['default']) if 'default' in data else UNSPECIFIED
    validator = data.get('validator')
    if validator is not None and not isinstance(validator, str):
        msg = 'a port validator must be an importable function reference.'
        raise GraphTypeCheckError(msg)
    if data['kind'] == 'leaf':
        types = data.get('types')
        mutable = data.get('mutable', False)
        if not isinstance(mutable, bool):
            msg = 'port declarations require a boolean mutable flag.'
            raise GraphTypeCheckError(msg)
        element_data = data.get('element')
        return LeafPortDeclaration(
            mutable=mutable,
            types=None
            if types is None
            else tuple(type(None) if kind is None else get_object_loader().load_object(kind) for kind in types),
            element=load_declaration(element_data) if element_data is not None else None,
            required=required,
            help=help,
            default=default,
            validator=validator,
        )
    if data['kind'] == 'namespace':
        if 'extra' in data:
            msg = 'dynamic graph namespaces are not supported.'
            raise GraphTypeCheckError(msg)
        if 'fields' not in data:
            msg = "malformed port declaration; missing key 'fields'."
            raise GraphTypeCheckError(msg)
        return PortNamespaceDeclaration(
            fields=tuple((name, load_declaration(field)) for name, field in data['fields'].items()),
            required=required,
            help=help,
            default=default,
            validator=validator,
        )
    msg = f'Unknown graph port declaration `{data["kind"]}`.'
    raise GraphTypeCheckError(msg)
