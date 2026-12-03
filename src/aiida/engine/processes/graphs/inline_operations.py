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

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.engine.processes.graphs.shapes import LeafType, ValueType
from aiida.orm.nodes.data.container import DataDict, DataList
from aiida.orm.nodes.data.dict import Dict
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
    if type(value) in (Int, Float, Str):
        return t.cast(Int | Float | Str, value).value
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


_OPERATIONS = {
    'len': Operation(_len_type, _length, builtin=len),
    'abs': Operation(_abs_type, lambda args: abs(_int(args[0])), builtin=abs),
    'sum': Operation(_sum_type, _sum, builtin=sum),
    'bytes': Operation(_bytes_type, _encode, builtin=bytes),
    'index': Operation(_index_type, _index, aliases='receiver'),
    'slice': Operation(_slice_type, _slice, aliases='receiver'),
    'list_display': Operation(lambda args: _display_type(list, args), list, aliases='all'),
    'dict_display': Operation(_dict_display_type, _dict_display, aliases='all'),
}


def builtin_operation(target: object) -> str | None:
    """Resolve by identity, including aliases without accepting shadowing callables."""
    return next((name for name, spec in _OPERATIONS.items() if spec.builtin is target and target is not None), None)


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
