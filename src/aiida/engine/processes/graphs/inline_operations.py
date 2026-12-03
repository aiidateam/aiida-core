###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Contracts and implementations for eager inline calls and collection operations."""

from __future__ import annotations

import math
import typing as t
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.graphs.shapes import LeafType, ValueType
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.container import DataDict, DataList
from aiida.orm.nodes.data.dict import Dict
from aiida.orm.nodes.data.enum import EnumData
from aiida.orm.nodes.data.float import Float
from aiida.orm.nodes.data.int import Int
from aiida.orm.nodes.data.list import List
from aiida.orm.nodes.data.str import Str

_LISTS = (list, List, DataList)
_DICTS = (dict, Dict, DataDict)
_INTS = (int, Int)
_TEXT = (str, Str)
_NUMBERS = (int, Int, float, Float)
_ENCODINGS = frozenset({'ascii', 'utf-8', 'latin-1'})
_ITERATION_LIMIT = 100_000


@dataclass(frozen=True)
class MappingItems:
    """A checkpointable snapshot of a mapping's items, not a live Python view."""

    entries: tuple[tuple[str, object], ...]


@dataclass(frozen=True)
class Operation:
    """The type and execution rules for a stable operation identifier."""

    infer: Callable[[tuple[ValueType, ...]], LeafType]
    execute: Callable[[tuple[object, ...]], object]
    builtin: object = None
    aliases: t.Literal['none', 'receiver', 'all'] = 'none'


def _kinds(value: ValueType) -> tuple[type, ...]:
    if isinstance(value, LeafType) and value.types:
        return value.types
    msg = 'inline operations require declared leaf operand types.'
    raise GraphTypeCheckError(msg)


def _accepts(value: ValueType, kinds: tuple[type, ...]) -> bool:
    return all(kind in kinds for kind in _kinds(value))


def _element(value: ValueType, kinds: tuple[type, ...]) -> LeafType:
    if _accepts(value, kinds) and isinstance(value, LeafType) and isinstance(value.element, LeafType):
        return value.element
    msg = 'inline collection operations require a typed collection with a known element type.'
    raise GraphTypeCheckError(msg)


def _arity(values: tuple[ValueType, ...], count: int) -> None:
    if len(values) != count:
        msg = f'inline operation requires {count} positional argument(s).'
        raise GraphTypeCheckError(msg)


def _len_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    (value,) = values
    if not _accepts(value, _TEXT):
        _element(value, _LISTS + _DICTS)
    return LeafType(types=(int,))


def _abs_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    if not _accepts(values[0], _INTS):
        msg = 'inline abs requires a non-nullable integer.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(int,))


def _sum_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    member = _element(values[0], _LISTS)
    if not _accepts(member, _NUMBERS):
        msg = 'inline sum requires a sequence of non-nullable numbers.'
        raise GraphTypeCheckError(msg)
    # Even a float sequence may be empty.
    return LeafType(types=(int,)) if _accepts(member, _INTS) else LeafType(types=(int, float))


def _bytes_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 2)
    if not all(_accepts(value, _TEXT) for value in values):
        msg = 'inline bytes requires a string and an encoding name.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bytes,))


def _index_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 2)
    collection, key = values
    if _accepts(collection, _LISTS) and _accepts(key, _INTS):
        return _element(collection, _LISTS)
    if _accepts(collection, _DICTS) and _accepts(key, _TEXT):
        return _element(collection, _DICTS)
    msg = 'inline indexing requires a list with an integer index or a dict with a string key.'
    raise GraphTypeCheckError(msg)


def _slice_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 4)
    collection, *bounds = values
    if not all(_accepts(bound, _INTS + (type(None),)) for bound in bounds):
        msg = 'inline slice bounds and step must be integers or None.'
        raise GraphTypeCheckError(msg)
    if _accepts(collection, _TEXT):
        return LeafType(types=(str,))
    return LeafType(types=(list,), element=_element(collection, _LISTS))


def _native(value: object) -> object:
    if type(value) in (Int, Float, Str, Bool):
        return t.cast(Int | Float | Str | Bool, value).value
    return value


def _collection(value: object) -> list[object] | dict[str, object] | DataList | DataDict | str:
    if type(value) is List:
        return value.get_list()
    if type(value) is Dict:
        return value.get_dict()
    if type(value) is dict:
        if not all(type(key) is str for key in value):
            msg = 'inline dictionaries require plain string keys.'
            raise GraphRuntimeError(msg)
        return value
    if type(value) in (list, DataList, DataDict, str):
        return t.cast('list[object] | DataList | DataDict | str', value)
    if type(value) is Str:
        return value.value
    msg = 'inline collection operation received an unsupported value.'
    raise GraphRuntimeError(msg)


def _int(value: object) -> int:
    value = _native(value)
    if type(value) is int:
        return value
    msg = 'inline operation expected an integer.'
    raise GraphRuntimeError(msg)


def _text(value: object) -> str:
    value = _native(value)
    if type(value) is str:
        return value
    msg = 'inline operation expected a string.'
    raise GraphRuntimeError(msg)


def _length(args: tuple[object, ...]) -> int:
    return len(_collection(args[0]))


def _sum(args: tuple[object, ...]) -> int | float:
    collection = _collection(args[0])
    if not isinstance(collection, (list, DataList)):
        msg = 'inline sum expected a list.'
        raise GraphRuntimeError(msg)
    total: int | float = 0
    for item in collection:
        value = _native(item)
        if type(value) is not int and (type(value) is not float or not math.isfinite(value)):
            msg = 'inline sum requires finite int or float values.'
            raise GraphRuntimeError(msg)
        total += value
    if type(total) is float and not math.isfinite(total):
        msg = 'inline sum produced a non-finite result.'
        raise GraphRuntimeError(msg)
    return total


def _encode(args: tuple[object, ...]) -> bytes:
    value, encoding = map(_text, args)
    if encoding not in _ENCODINGS:
        msg = f'inline bytes does not support the encoding {encoding!r}.'
        raise GraphRuntimeError(msg)
    return value.encode(encoding)


def _index(args: tuple[object, ...]) -> object:
    collection = _collection(args[0])
    if isinstance(collection, (list, DataList)):
        return collection[_int(args[1])]
    if isinstance(collection, (dict, DataDict)):
        return collection[_text(args[1])]
    msg = 'inline indexing expected a list or dict.'
    raise GraphRuntimeError(msg)


def _slice(args: tuple[object, ...]) -> object:
    collection = _collection(args[0])
    index = slice(*(None if bound is None else _int(bound) for bound in args[1:]))
    if isinstance(collection, DataList):
        return [collection[i] for i in range(*index.indices(len(collection)))]
    if isinstance(collection, (str, list)):
        return collection[index]
    msg = 'inline slicing expected a list or string.'
    raise GraphRuntimeError(msg)


def _display_type(kind: type, members: tuple[ValueType, ...]) -> LeafType:
    if not members or not all(isinstance(member, LeafType) and member.types for member in members):
        msg = 'inline displays require at least one value with a declared element type.'
        raise GraphTypeCheckError(msg)
    first = members[0]
    assert isinstance(first, LeafType)
    kinds: dict[type, None] = {}
    for member in members:
        assert isinstance(member, LeafType) and member.types
        if member.element != first.element:
            msg = 'nested inline displays must share an element contract.'
            raise GraphTypeCheckError(msg)
        kinds.update(dict.fromkeys(member.types))
    return LeafType(types=(kind,), element=LeafType(types=tuple(kinds), element=first.element))


def _dict_display_type(values: tuple[ValueType, ...]) -> LeafType:
    if len(values) % 2 or not all(_accepts(key, _TEXT) for key in values[::2]):
        msg = 'inline dict displays require string keys.'
        raise GraphTypeCheckError(msg)
    return _display_type(dict, values[1::2])


def _dict_display(values: tuple[object, ...]) -> dict[str, object]:
    return {_text(key): value for key, value in zip(values[::2], values[1::2], strict=True)}


def _items_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    return LeafType(types=(MappingItems,), element=_element(values[0], _DICTS))


def _items(values: tuple[object, ...]) -> MappingItems:
    mapping = _collection(values[0])
    if isinstance(mapping, (dict, DataDict)):
        _check_iteration_size(len(mapping))
        return MappingItems(tuple(mapping.items()))
    msg = 'inline items requires a dict.'
    raise GraphRuntimeError(msg)


def _range_type(values: tuple[ValueType, ...]) -> LeafType:
    if not 1 <= len(values) <= 3 or not all(_accepts(value, _INTS) for value in values):
        msg = 'inline range takes one to three integer arguments.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(range,), element=LeafType(types=(int,)))


def _range(values: tuple[object, ...]) -> range:
    return range(*map(_int, values))


def iteration_types(value: ValueType) -> tuple[LeafType, ...]:
    """Determine the lexical bindings for one member of a typed iteration source."""
    if _accepts(value, _DICTS):
        _element(value, _DICTS)
        return (LeafType(types=(str,)),)
    if _accepts(value, (MappingItems,)):
        return (LeafType(types=(str,)), _element(value, (MappingItems,)))
    return (_element(value, _LISTS + (range,)),)


def _check_iteration_size(size: int) -> None:
    if size > _ITERATION_LIMIT:
        msg = f'inline iteration supports at most {_ITERATION_LIMIT} items.'
        raise GraphRuntimeError(msg)


def iteration_rows(value: object) -> t.Iterator[tuple[object, ...]]:
    """Yield only built-in collection members or the declared owned equivalent."""
    if type(value) is MappingItems:
        _check_iteration_size(len(value.entries))
        yield from value.entries
        return
    collection = value if type(value) is range else _collection(value)
    if isinstance(collection, str):
        msg = 'inline comprehensions require a typed collection or range.'
        raise GraphRuntimeError(msg)
    try:
        _check_iteration_size(len(collection))
    except OverflowError as exception:
        msg = 'inline iteration source is too large.'
        raise GraphRuntimeError(msg) from exception
    yield from ((item,) for item in collection)


_NODE_SCALARS: dict[type, type] = {Int: int, Float: float, Str: str, Bool: bool}


def _value_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    kinds = _kinds(values[0])
    if not all(kind in _NODE_SCALARS for kind in kinds):
        msg = 'inline value access requires scalar AiiDA nodes.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=tuple(dict.fromkeys(_NODE_SCALARS[kind] for kind in kinds)))


def _value(values: tuple[object, ...]) -> object:
    if type(values[0]) not in _NODE_SCALARS:
        msg = 'inline value access requires a scalar AiiDA node.'
        raise GraphRuntimeError(msg)
    result = _native(values[0])
    if type(result) is float and not math.isfinite(result):
        msg = 'inline value access requires a finite float.'
        raise GraphRuntimeError(msg)
    return result


def _enum_test_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 3)
    if not all(kind in (EnumData, type(None)) or issubclass(kind, Enum) for kind in _kinds(values[0])):
        msg = 'inline enum comparison requires a declared enum operand.'
        raise GraphTypeCheckError(msg)
    if not all(_accepts(item, _TEXT) for item in values[1:]):
        msg = 'inline enum comparison requires an enum identifier and member name.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bool,))


def _enum_test(values: tuple[object, ...]) -> bool:
    value, kind, member = values
    identifier, name = _text(kind), _text(member)
    if type(value) is EnumData:
        return value.identifier == identifier and value.name == name
    if isinstance(value, Enum):
        return (
            get_object_loader().identify_object(type(value)) == identifier
            and type(value).__members__.get(name) is value
        )
    return False


_MEMBERSHIP_KINDS = (*_NUMBERS, *_TEXT, bool, Bool, bytes, type(None))


def _membership_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 2)
    value, collection = values
    if _accepts(collection, _DICTS):
        _element(collection, _DICTS)
        compatible = _accepts(value, _TEXT)
    elif _accepts(collection, _TEXT):
        compatible = _accepts(value, _TEXT)
    elif _accepts(collection, (range,)):
        compatible = _accepts(value, _INTS)
    else:
        element = _element(collection, _LISTS)
        compatible = _accepts(value, _MEMBERSHIP_KINDS) and _accepts(element, _MEMBERSHIP_KINDS)
        if compatible:
            needle_types = {_NODE_SCALARS.get(kind, kind) for kind in _kinds(value)}
            element_types = {_NODE_SCALARS.get(kind, kind) for kind in _kinds(element)}
            compatible = needle_types <= element_types or needle_types | element_types <= {int, float}
    if not compatible:
        msg = 'inline membership requires a compatible scalar member or a string key.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bool,))


def _membership_scalar(value: object) -> object:
    value = _native(value)
    if type(value) not in (int, float, str, bool, bytes, type(None)):
        msg = 'inline membership requires plain scalar values.'
        raise GraphRuntimeError(msg)
    if type(value) is float and not math.isfinite(value):
        msg = 'inline membership requires finite floats.'
        raise GraphRuntimeError(msg)
    return value


def _membership(values: tuple[object, ...]) -> bool:
    value, container = values
    if type(container) is range:
        return _int(value) in container
    collection = _collection(container)
    if isinstance(collection, (str, dict, DataDict)):
        return _text(value) in collection
    needle = _membership_scalar(value)
    for item in collection:
        member = _membership_scalar(item)
        same_category = type(needle) is type(member) or {type(needle), type(member)} <= {int, float}
        if same_category and needle == member:
            return True
    return False


_OPERATIONS = {
    'len': Operation(_len_type, _length, builtin=len),
    'abs': Operation(_abs_type, lambda args: abs(_int(args[0])), builtin=abs),
    'sum': Operation(_sum_type, _sum, builtin=sum),
    'bytes': Operation(_bytes_type, _encode, builtin=bytes),
    'index': Operation(_index_type, _index, aliases='receiver'),
    'slice': Operation(_slice_type, _slice, aliases='receiver'),
    'list_display': Operation(lambda args: _display_type(list, args), list, aliases='all'),
    'dict_display': Operation(_dict_display_type, _dict_display, aliases='all'),
    'range': Operation(_range_type, _range, builtin=range),
    'items': Operation(_items_type, _items, aliases='receiver'),
    'scalar_value': Operation(_value_type, _value),
    'enum_test': Operation(_enum_test_type, _enum_test),
    'membership': Operation(_membership_type, _membership),
}


def builtin_operation(target: object) -> str | None:
    """Resolve by identity, including aliases without accepting shadowing callables."""
    return next((name for name, spec in _OPERATIONS.items() if spec.builtin is target and target is not None), None)


_METHOD_OPERATIONS: dict[tuple[type, str], str] = {(kind, 'items'): 'items' for kind in _DICTS}


def method_operation(receiver: ValueType, method: str) -> str | None:
    """Resolve the same registered operation for every receiver alternative."""
    if not isinstance(receiver, LeafType) or not receiver.types:
        return None
    operations = {_METHOD_OPERATIONS.get((kind, method)) for kind in receiver.types}
    return next(iter(operations)) if len(operations) == 1 else None


_PROJECTIONS: dict[tuple[type, str], str] = {(kind, 'value'): 'scalar_value' for kind in _NODE_SCALARS}


def projection_operation(receiver: LeafType, attribute: str) -> str | None:
    """Resolve an allowlisted data-node property without arbitrary descriptors."""
    operations = {_PROJECTIONS.get((kind, attribute)) for kind in receiver.types or ()}
    return next(iter(operations)) if len(operations) == 1 else None


def operation_spec(name: str) -> Operation:
    """Look up a saved identifier without resolving or importing arbitrary code."""
    if (spec := _OPERATIONS.get(name)) is not None:
        return spec
    msg = f'unsupported inline operation {name!r}.'
    raise GraphTypeCheckError(msg)


def execute_operation(name: str, operands: tuple[object, ...]) -> object:
    """Apply a registered eager operation to already evaluated arguments."""
    try:
        return operation_spec(name).execute(operands)
    except (IndexError, KeyError, ValueError, OverflowError) as exception:
        msg = f'inline {name} failed: {exception}'
        raise GraphRuntimeError(msg) from exception
