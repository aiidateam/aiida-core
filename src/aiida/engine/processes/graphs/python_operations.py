###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typing rules for supported Python operations in graphs; execution was retired.

The ``MappingItems`` snapshot and its helper remain as checkpointable stored state,
and operation/member registries keep their signatures for stored-graph validation.
"""

from __future__ import annotations

import typing as t
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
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
    """The typing rules for a stable operation identifier; execution was retired."""

    infer: Callable[[tuple[ValueType, ...]], LeafType]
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


def _dict_display_type(values: tuple[ValueType, ...]) -> LeafType:
    if len(values) % 2 or not all(_accepts(key, _TEXT) for key in values[::2]):
        msg = 'dict displays require string keys.'
        raise GraphTypeCheckError(msg)
    return _display_type(dict, values[1::2])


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


IterationItemType: t.TypeAlias = LeafType | tuple[LeafType, LeafType]


def iteration_item_type(value: ValueType) -> IterationItemType:
    """Distinguish a single item to bind directly from a pair to unpack."""
    if _accepts(value, _DICTS):
        _element(value, _DICTS)
        return LeafType(types=(str,))
    if _accepts(value, (MappingItems,)):
        return (LeafType(types=(str,)), _element(value, (MappingItems,)))
    return _element(value, _LISTS + (range,))


_NODE_SCALARS: dict[type, type] = {Int: int, Float: float, Str: str, Bool: bool}


def _value_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 1)
    kinds = _kinds(values[0])
    if not all(kind in _NODE_SCALARS for kind in kinds):
        msg = '`.value` access requires scalar AiiDA nodes.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=tuple(dict.fromkeys(_NODE_SCALARS[kind] for kind in kinds)))


def _enum_test_type(values: tuple[ValueType, ...]) -> LeafType:
    _arity(values, 3)
    if not all(kind in (EnumData, type(None)) or issubclass(kind, Enum) for kind in _kinds(values[0])):
        msg = 'enum comparison requires a declared enum operand.'
        raise GraphTypeCheckError(msg)
    if not all(_accepts(item, _TEXT) for item in values[1:]):
        msg = 'enum comparison requires an enum identifier and member name.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(bool,))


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


_OPERATIONS = {
    'len': Operation(_len_type, builtin=len),
    'abs': Operation(_abs_type, builtin=abs),
    'sum': Operation(_sum_type, builtin=sum),
    'bytes': Operation(_bytes_type, builtin=bytes),
    'index': Operation(_index_type),
    'slice': Operation(_slice_type),
    'list_display': Operation(lambda args: _display_type(list, args)),
    'dict_display': Operation(_dict_display_type),
    'range': Operation(_range_type, builtin=range),
    'scalar_value': Operation(_value_type),
    'enum_test': Operation(_enum_test_type),
    'membership': Operation(_membership_type),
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
