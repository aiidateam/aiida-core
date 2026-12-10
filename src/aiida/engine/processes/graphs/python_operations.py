###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Type and execution rules for supported Python operations in graphs."""

from __future__ import annotations

import math
import typing as t
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.graphs.port_declarations import LeafType, ValueType
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.dict import Dict
from aiida.orm.nodes.data.enum import EnumData
from aiida.orm.nodes.data.float import Float
from aiida.orm.nodes.data.int import Int
from aiida.orm.nodes.data.list import List
from aiida.orm.nodes.data.str import Str

_LISTS = (list, List)
_DICTS = (dict, Dict)
_INTS = (int, Int)
_TEXT = (str, Str)
_NUMBERS = (int, Int, float, Float)
_ENCODINGS = frozenset({'ascii', 'utf-8', 'latin-1'})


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


def _kinds(value: ValueType) -> tuple[type, ...]:
    if isinstance(value, LeafType) and value.types:
        return value.types
    msg = 'graph expression operations require declared leaf operand types.'
    raise GraphTypeCheckError(msg)


def _accepts(value: ValueType, kinds: tuple[type, ...]) -> bool:
    return all(kind in kinds for kind in _kinds(value))


def _element(value: ValueType, kinds: tuple[type, ...]) -> LeafType:
    if _accepts(value, kinds) and isinstance(value, LeafType) and isinstance(value.element, LeafType):
        return value.element
    msg = 'collection operations require a typed collection with a known element type.'
    raise GraphTypeCheckError(msg)


def _arity(values: tuple[ValueType, ...], count: int) -> None:
    if len(values) != count:
        msg = f'expression operation requires {count} positional argument(s).'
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
        msg = '`abs()` requires a non-nullable integer.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(int,))


def _sum_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    member = _element(values[0], _LISTS)
    if not _accepts(member, _NUMBERS):
        msg = '`sum()` requires a sequence of non-nullable numbers.'
        raise GraphTypeCheckError(msg)
    # Even a float sequence may be empty.
    return LeafType(types=(int,)) if _accepts(member, _INTS) else LeafType(types=(int, float))


def _bytes_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 2)
    if not all(_accepts(value, _TEXT) for value in values):
        msg = '`bytes()` requires a string and an encoding name.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bytes,))


def _index_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 2)
    collection, key = values
    if _accepts(collection, _LISTS) and _accepts(key, _INTS):
        return _element(collection, _LISTS)
    if _accepts(collection, _DICTS) and _accepts(key, _TEXT):
        return _element(collection, _DICTS)
    msg = 'indexing requires a list with an integer index or a dict with a string key.'
    raise GraphTypeCheckError(msg)


def _slice_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 4)
    collection, *bounds = values
    if not all(_accepts(bound, _INTS + (type(None),)) for bound in bounds):
        msg = 'slice bounds and step must be integers or None.'
        raise GraphTypeCheckError(msg)
    if _accepts(collection, _TEXT):
        return LeafType(types=(str,))
    return LeafType(types=(list,), element=_element(collection, _LISTS))


def _native(value: object) -> object:
    if type(value) in (Int, Float, Str, Bool):
        return t.cast(Int | Float | Str | Bool, value).value
    return value


def _collection(value: object) -> list[object] | dict[str, object] | str:
    if type(value) is List:
        return value.get_list()
    if type(value) is Dict:
        return value.get_dict()
    if type(value) is dict:
        if not all(type(key) is str for key in value):
            msg = 'dictionaries require plain string keys.'
            raise GraphRuntimeError(msg)
        return value
    if type(value) in (list, str):
        return t.cast('list[object] | str', value)
    if type(value) is Str:
        return value.value
    msg = 'collection operation received an unsupported value.'
    raise GraphRuntimeError(msg)


def _int(value: object) -> int:
    value = _native(value)
    if type(value) is int:
        return value
    msg = 'expression operation expected an integer.'
    raise GraphRuntimeError(msg)


def _text(value: object) -> str:
    value = _native(value)
    if type(value) is str:
        return value
    msg = 'expression operation expected a string.'
    raise GraphRuntimeError(msg)


def _length(args: tuple[object, ...]) -> int:
    return len(_collection(args[0]))


def _sum(args: tuple[object, ...]) -> int | float:
    collection = _collection(args[0])
    if not isinstance(collection, list):
        msg = '`sum()` expected a list.'
        raise GraphRuntimeError(msg)

    def numbers() -> t.Iterator[int | float]:
        for item in collection:
            value = _native(item)
            if type(value) is not int and (type(value) is not float or not math.isfinite(value)):
                msg = '`sum()` requires finite int or float values.'
                raise GraphRuntimeError(msg)
            yield value

    total = sum(numbers())
    if type(total) is float and not math.isfinite(total):
        msg = '`sum()` produced a non-finite result.'
        raise GraphRuntimeError(msg)
    return total


def _encode(args: tuple[object, ...]) -> bytes:
    value, encoding = map(_text, args)
    if encoding not in _ENCODINGS:
        msg = f'`bytes()` does not support the encoding {encoding!r}.'
        raise GraphRuntimeError(msg)
    return value.encode(encoding)


def _index(args: tuple[object, ...]) -> object:
    collection = _collection(args[0])
    if isinstance(collection, list):
        return collection[_int(args[1])]
    if isinstance(collection, dict):
        return collection[_text(args[1])]
    msg = 'indexing expected a list or dict.'
    raise GraphRuntimeError(msg)


def _slice(args: tuple[object, ...]) -> object:
    collection = _collection(args[0])
    index = slice(*(None if bound is None else _int(bound) for bound in args[1:]))
    if isinstance(collection, (str, list)):
        return collection[index]
    msg = 'slicing expected a list or string.'
    raise GraphRuntimeError(msg)


def _display_type(kind: type, members: tuple[ValueType, ...]) -> LeafType:
    if not members or not all(isinstance(member, LeafType) and member.types for member in members):
        msg = 'displays require at least one value with a declared element type.'
        raise GraphTypeCheckError(msg)
    first = members[0]
    assert isinstance(first, LeafType)
    kinds: dict[type, None] = {}
    for member in members:
        assert isinstance(member, LeafType) and member.types
        if member.element != first.element:
            msg = 'nested displays must share an element contract.'
            raise GraphTypeCheckError(msg)
        kinds.update(dict.fromkeys(member.types))
    return LeafType(types=(kind,), element=LeafType(types=tuple(kinds), element=first.element))


def _tuple_display_type(values: tuple[ValueType, ...]) -> LeafType:
    """Keep the type of each position even when the tuple is heterogeneous."""
    if any(not isinstance(value, LeafType) for value in values):
        msg = 'tuple displays require values, not namespaces.'
        raise GraphTypeCheckError(msg)
    element = values[0] if values and all(value == values[0] for value in values) else None
    return LeafType(types=(tuple,), items=values, element=element)


def _dict_display_type(values: tuple[ValueType, ...]) -> LeafType:
    if len(values) % 2 or not all(_accepts(key, _TEXT) for key in values[::2]):
        msg = 'dict displays require string keys.'
        raise GraphTypeCheckError(msg)
    return _display_type(dict, values[1::2])


def _dict_display(values: tuple[object, ...]) -> dict[str, object]:
    return {_text(key): value for key, value in zip(values[::2], values[1::2], strict=True)}


def mapping_items_type(receiver: ValueType) -> LeafType:
    """Preserve the mapping's declared value type when iterating over pairs."""
    return LeafType(types=(MappingItems,), element=_element(receiver, _DICTS))


def snapshot_mapping_items(mapping: dict[str, object]) -> MappingItems:
    """Return a checkpointable snapshot of a native mapping."""
    if not all(type(key) is str for key in mapping):
        msg = 'dictionaries require plain string keys.'
        raise GraphRuntimeError(msg)
    return MappingItems(tuple(mapping.items()))


def _range_type(values: tuple[ValueType, ...]) -> LeafType:
    if not 1 <= len(values) <= 3 or not all(_accepts(value, _INTS) for value in values):
        msg = '`range()` takes one to three integer arguments.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(range,), element=LeafType(types=(int,)))


def _range(values: tuple[object, ...]) -> range:
    return range(*map(_int, values))


IterationItemType: t.TypeAlias = LeafType | tuple[LeafType, LeafType]


def iteration_item_type(value: ValueType) -> IterationItemType:
    """Distinguish a single item to bind directly from a pair to unpack."""
    if _accepts(value, _DICTS):
        _element(value, _DICTS)
        return LeafType(types=(str,))
    if _accepts(value, (MappingItems,)):
        return (LeafType(types=(str,)), _element(value, (MappingItems,)))
    return _element(value, _LISTS + (range,))


def iteration_rows(value: object) -> t.Iterator[tuple[object, ...]]:
    """Yield only members of supported Python collections."""
    if type(value) is MappingItems:
        yield from value.entries
        return
    collection = value if type(value) is range else _collection(value)
    if isinstance(collection, str):
        msg = 'comprehensions require a typed collection or range.'
        raise GraphRuntimeError(msg)
    yield from ((item,) for item in collection)


_NODE_SCALARS: dict[type, type] = {Int: int, Float: float, Str: str, Bool: bool}


def _value_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    kinds = _kinds(values[0])
    if not all(kind in _NODE_SCALARS for kind in kinds):
        msg = '`.value` access requires scalar AiiDA nodes.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=tuple(dict.fromkeys(_NODE_SCALARS[kind] for kind in kinds)))


def _value(values: tuple[object, ...]) -> object:
    if type(values[0]) not in _NODE_SCALARS:
        msg = '`.value` access requires a scalar AiiDA node.'
        raise GraphRuntimeError(msg)
    result = _native(values[0])
    if type(result) is float and not math.isfinite(result):
        msg = '`.value` access requires a finite float.'
        raise GraphRuntimeError(msg)
    return result


def _enum_test_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 3)
    if not all(kind in (EnumData, type(None)) or issubclass(kind, Enum) for kind in _kinds(values[0])):
        msg = 'enum comparison requires a declared enum operand.'
        raise GraphTypeCheckError(msg)
    if not all(_accepts(item, _TEXT) for item in values[1:]):
        msg = 'enum comparison requires an enum identifier and member name.'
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
        msg = 'membership requires a compatible scalar member or a string key.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bool,))


def _membership_scalar(value: object) -> object:
    value = _native(value)
    if type(value) not in (int, float, str, bool, bytes, type(None)):
        msg = 'membership requires plain scalar values.'
        raise GraphRuntimeError(msg)
    if type(value) is float and not math.isfinite(value):
        msg = 'membership requires finite floats.'
        raise GraphRuntimeError(msg)
    return value


def _membership(values: tuple[object, ...]) -> bool:
    value, container = values
    if type(container) is range:
        return _int(value) in container
    collection = _collection(container)
    if isinstance(collection, (str, dict)):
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
    'index': Operation(_index_type, _index),
    'slice': Operation(_slice_type, _slice),
    'list_display': Operation(lambda args: _display_type(list, args), list),
    'dict_display': Operation(_dict_display_type, _dict_display),
    'tuple_display': Operation(_tuple_display_type, tuple),
    'range': Operation(_range_type, _range, builtin=range),
    'scalar_value': Operation(_value_type, _value),
    'enum_test': Operation(_enum_test_type, _enum_test),
    'membership': Operation(_membership_type, _membership),
}


def builtin_operation(target: object) -> str | None:
    """Resolve by identity, including aliases without accepting shadowing callables."""
    return next((name for name, spec in _OPERATIONS.items() if spec.builtin is target and target is not None), None)


_PROJECTIONS: dict[tuple[type, str], str] = {(kind, 'value'): 'scalar_value' for kind in _NODE_SCALARS}


def projection_operation(receiver: LeafType, attribute: str) -> str | None:
    """Resolve an allowlisted data-node property without arbitrary descriptors."""
    operations = {_PROJECTIONS.get((kind, attribute)) for kind in receiver.types or ()}
    return next(iter(operations)) if len(operations) == 1 else None


def operation_spec(name: str) -> Operation:
    """Look up a saved identifier without resolving or importing arbitrary code."""
    if (spec := _OPERATIONS.get(name)) is not None:
        return spec
    msg = f'unsupported expression operation {name!r}.'
    raise GraphTypeCheckError(msg)


def execute_operation(name: str, operands: tuple[object, ...]) -> object:
    """Apply a registered eager operation to already evaluated arguments."""
    try:
        return operation_spec(name).execute(operands)
    except (IndexError, KeyError, ValueError, OverflowError) as exception:
        msg = f'expression operation `{name}` failed: {exception}'
        raise GraphRuntimeError(msg) from exception
