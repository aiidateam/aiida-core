###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Value expressions independent of graph source syntax and scheduling."""

from __future__ import annotations

import base64
import binascii
import inspect
import math
import operator
import re
import sys
import typing as t
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property

from typing_extensions import assert_never

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.engine.processes.graphs.inputs import _at
from aiida.engine.processes.graphs.port_declarations import (
    LeafType,
    NamespaceType,
    ValueType,
    declaration_for_annotation,
    value_type_at,
    value_type_of,
)
from aiida.engine.processes.graphs.python_operations import (
    execute_operation,
    iteration_item_type,
    iteration_rows,
    mapping_items_type,
    operation_spec,
    snapshot_mapping_items,
)
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.data import Data
from aiida.orm.nodes.data.dict import Dict
from aiida.orm.nodes.data.float import Float
from aiida.orm.nodes.data.int import Int
from aiida.orm.nodes.data.str import Str

Scalar: t.TypeAlias = bool | int | float | str | bytes | None


@dataclass(frozen=True, kw_only=True)
class Literal:
    """A plain scalar value, without a serializer or executable payload."""

    value: Scalar

    def __post_init__(self) -> None:
        if self.value is None or type(self.value) in (bool, int, str, bytes):
            return
        if type(self.value) is float and math.isfinite(self.value):
            return
        msg = f'a graph expression literal must be a finite plain scalar, not {self.value!r}.'
        raise GraphTypeCheckError(msg)


@dataclass(frozen=True, kw_only=True)
class Reference:
    """A dotted path into the expression's bound inputs, read as an alias."""

    path: str

    def __post_init__(self) -> None:
        if any(not part for part in self.path.split('.')):
            msg = f'an expression reference names a dotted input path, not {self.path!r}.'
            raise GraphTypeCheckError(msg)


class BinaryOperator(str, Enum):
    """Stable names for the binary operations understood by the evaluator."""

    ADD = 'add'
    SUBTRACT = 'subtract'
    MULTIPLY = 'multiply'
    FLOOR_DIVIDE = 'floor_divide'
    MODULO = 'modulo'
    TRUE_DIVIDE = 'true_divide'
    POWER = 'power'
    BIT_AND = 'bit_and'
    BIT_OR = 'bit_or'
    BIT_XOR = 'bit_xor'
    LSHIFT = 'lshift'
    RSHIFT = 'rshift'


class UnaryOperator(str, Enum):
    """Stable names for the unary operations understood by the evaluator."""

    POS = 'pos'
    NEG = 'neg'


class ComparisonOperator(str, Enum):
    """Stable names for the comparisons understood by the evaluator."""

    LT = 'lt'
    LTE = 'lte'
    GT = 'gt'
    GTE = 'gte'
    EQ = 'eq'
    NE = 'ne'
    IS = 'is'
    IS_NOT = 'is_not'


class BooleanOperator(str, Enum):
    """Stable names for the short-circuit boolean operations."""

    AND = 'and'
    OR = 'or'


@dataclass(frozen=True, kw_only=True)
class BinaryOperation:
    """Apply an operator to two Python expressions without scheduling either operand."""

    operation: BinaryOperator
    left: ValueExpr
    right: ValueExpr


@dataclass(frozen=True, kw_only=True)
class UnaryOperation:
    """Apply a unary sign to one Python expression without scheduling its operand."""

    operation: UnaryOperator
    operand: ValueExpr


@dataclass(frozen=True, kw_only=True)
class Comparison:
    """Compare two Python expressions eagerly without scheduling either operand."""

    operation: ComparisonOperator
    left: ValueExpr
    right: ValueExpr


@dataclass(frozen=True, kw_only=True)
class ComparisonChain:
    """Evaluate each operand once, stopping on the first false comparison."""

    operations: tuple[ComparisonOperator, ...]
    operands: tuple[ValueExpr, ...]

    def __post_init__(self) -> None:
        if len(self.operations) < 2 or len(self.operands) != len(self.operations) + 1:
            msg = 'invalid comparison chain.'
            raise GraphTypeCheckError(msg)


@dataclass(frozen=True, kw_only=True)
class NotOperation:
    """Negate a strict boolean operand, evaluating it exactly once."""

    operand: ValueExpr


@dataclass(frozen=True, kw_only=True)
class BooleanOperation:
    """Combine two strict booleans, evaluating the right side only when needed."""

    operation: BooleanOperator
    left: ValueExpr
    right: ValueExpr


@dataclass(frozen=True, kw_only=True)
class Conditional:
    """Select one of two pure branches on a strict boolean condition.

    Only the taken branch evaluates, so errors in the untaken expression are not raised.
    """

    condition: ValueExpr
    body: ValueExpr
    orelse: ValueExpr


class MemberReceiverType(str, Enum):
    """Builtin receiver types recognized by the member registry."""

    INT = 'int'
    STR = 'str'
    LIST = 'list'
    DICT = 'dict'


INT_PROPERTIES: t.Final = frozenset({'denominator', 'imag', 'numerator', 'real'})


@dataclass(frozen=True, kw_only=True)
class Comprehension:
    """A pure map/filter over a single typed iterable with lexical slots."""

    source: ValueExpr
    slots: tuple[str, ...]
    filters: tuple[ValueExpr, ...]
    value: ValueExpr
    key: ValueExpr | None = None

    def __post_init__(self) -> None:
        if len(set(self.slots)) != len(self.slots) or not all(slot.isidentifier() for slot in self.slots):
            msg = 'invalid lexical slots in comprehension.'
            raise GraphTypeCheckError(msg)


@dataclass(frozen=True, kw_only=True)
class Application:
    """An eager operation keyed by a registered identifier."""

    name: str
    operands: tuple[ValueExpr, ...]


@dataclass(frozen=True, kw_only=True)
class FormatValue:
    """Format one scalar without arbitrary format dispatch."""

    operand: ValueExpr
    spec: str

    @property
    def value_type(self) -> LeafType:
        """Formatting always yields native text."""
        return LeafType(types=(str,))


@dataclass(frozen=True, kw_only=True)
class MemberCall:
    """Call a registered builtin member during expression evaluation."""

    receiver_type: MemberReceiverType
    member: str
    receiver: ValueExpr | None
    arguments: Mapping[str, ValueExpr] = field(default_factory=dict)

    @property
    def aliases_receiver(self) -> bool:
        """Return whether the result can contain aliases to the receiver's members."""
        return _member_spec(self.receiver_type, self.member).aliases_receiver


@dataclass(frozen=True, kw_only=True)
class MemberAccess:
    """Read an integer property during expression evaluation."""

    member: str
    receiver: ValueExpr

    def __post_init__(self) -> None:
        if self.member not in INT_PROPERTIES:
            msg = 'unsupported integer property.'
            raise GraphTypeCheckError(msg)

    @property
    def value_type(self) -> LeafType:
        """Return the result type shared by the supported integer properties."""
        return LeafType(types=(int,))


@dataclass(frozen=True, kw_only=True)
class AttributeAccess:
    """Read a declared ORM data property during expression evaluation."""

    receiver: ValueExpr
    attribute: str


ValueExpr: t.TypeAlias = (
    Literal
    | Reference
    | BinaryOperation
    | UnaryOperation
    | Comparison
    | ComparisonChain
    | NotOperation
    | BooleanOperation
    | Conditional
    | Comprehension
    | Application
    | FormatValue
    | MemberCall
    | MemberAccess
    | AttributeAccess
)


@dataclass(frozen=True, kw_only=True)
class _MemberSpec:
    implementation: Callable[..., object]
    result_type: type | LeafType | Callable[[ValueType], LeafType]
    parameter_types: Mapping[str, type | LeafType] = field(default_factory=dict)
    on_type: bool = False
    aliases_receiver: bool = False
    explicit_signature: inspect.Signature | None = None
    minimum_python: tuple[int, int] | None = None

    @cached_property
    def signature(self) -> inspect.Signature:
        if self.explicit_signature is not None:
            return self.explicit_signature
        if not self.parameter_types:
            # Builtins such as int.conjugate do not expose an inspectable signature.
            return inspect.Signature((inspect.Parameter('self', inspect.Parameter.POSITIONAL_ONLY),))
        return inspect.signature(self.implementation)


def _int_to_bytes(
    value: int, /, length: int = 1, byteorder: t.Literal['little', 'big'] = 'big', *, signed: bool = False
) -> bytes:
    # Python 3.10 requires length and byteorder; graph expressions use the same defaults on every version.
    return value.to_bytes(length, byteorder, signed=signed)


def _int_from_bytes(
    bytes: bytes | list[int] | range, byteorder: t.Literal['little', 'big'] = 'big', *, signed: bool = False
) -> int:
    return int.from_bytes(bytes, byteorder, signed=signed)


def _str_encode(value: str, /, encoding: str = 'utf-8', errors: str = 'strict') -> object:
    if errors != 'strict':
        msg = '`str.encode()` only supports strict error handling in graph expressions.'
        raise GraphRuntimeError(msg)
    return execute_operation('bytes', (value, encoding))


_INT_MEMBERS = {
    'as_integer_ratio': _MemberSpec(implementation=int.as_integer_ratio, result_type=tuple),
    'bit_count': _MemberSpec(implementation=int.bit_count, result_type=int),
    'bit_length': _MemberSpec(implementation=int.bit_length, result_type=int),
    'conjugate': _MemberSpec(implementation=int.conjugate, result_type=int),
    'from_bytes': _MemberSpec(
        implementation=_int_from_bytes,
        result_type=int,
        parameter_types={
            'bytes': LeafType(types=(bytes, list, range), element=LeafType(types=(int,))),
            'byteorder': str,
            'signed': bool,
        },
        on_type=True,
    ),
    'to_bytes': _MemberSpec(
        implementation=_int_to_bytes,
        result_type=bytes,
        parameter_types={'length': int, 'byteorder': str, 'signed': bool},
    ),
    # Resolve the method only after the version check, on a validated native int.
    'is_integer': _MemberSpec(
        implementation=operator.methodcaller('is_integer'), result_type=bool, minimum_python=(3, 12)
    ),
}
_NULLABLE_INT = LeafType(types=(int, type(None)))
_NULLABLE_STR = LeafType(types=(str, type(None)))
_STR_TYPE = LeafType(types=(str,))
_STR_LIST = LeafType(types=(list,), element=_STR_TYPE)
_STR_TUPLE = LeafType(types=(tuple,), element=_STR_TYPE)
_STR_OR_TUPLE = LeafType(types=(str, tuple), element=_STR_TYPE)


def _positional_string_member(
    implementation: Callable[..., object],
    result_type: type | LeafType,
    parameters: Mapping[str, type | LeafType],
    *,
    defaults: Mapping[str, object],
) -> _MemberSpec:
    """Supply signatures for positional-only string methods, including uninspectable builtins."""
    positional = inspect.Parameter.POSITIONAL_ONLY
    return _MemberSpec(
        implementation=implementation,
        result_type=result_type,
        parameter_types=parameters,
        explicit_signature=inspect.Signature(
            [inspect.Parameter('self', positional)]
            + [
                inspect.Parameter(name, positional, default=defaults.get(name, inspect.Parameter.empty))
                for name in parameters
            ]
        ),
    )


_STR_MEMBERS: dict[str, _MemberSpec] = {
    **{
        name: _MemberSpec(implementation=getattr(str, name), result_type=str)
        for name in ('capitalize', 'casefold', 'lower', 'swapcase', 'title', 'upper')
    },
    **{
        name: _MemberSpec(implementation=getattr(str, name), result_type=bool)
        for name in (
            'isalnum',
            'isalpha',
            'isascii',
            'isdecimal',
            'isdigit',
            'isidentifier',
            'islower',
            'isnumeric',
            'isprintable',
            'isspace',
            'istitle',
            'isupper',
        )
    },
    **{
        name: _positional_string_member(
            getattr(str, name),
            result,
            {first: kind, 'start': _NULLABLE_INT, 'end': _NULLABLE_INT},
            defaults={'start': None, 'end': None},
        )
        for name, result, first, kind in (
            ('count', int, 'sub', str),
            ('find', int, 'sub', str),
            ('index', int, 'sub', str),
            ('rfind', int, 'sub', str),
            ('rindex', int, 'sub', str),
            ('startswith', bool, 'prefix', _STR_OR_TUPLE),
            ('endswith', bool, 'suffix', _STR_OR_TUPLE),
        )
    },
    **{
        name: _MemberSpec(
            implementation=getattr(str, name), result_type=str, parameter_types={'width': int, 'fillchar': str}
        )
        for name in ('center', 'ljust', 'rjust')
    },
    **{
        name: _MemberSpec(implementation=getattr(str, name), result_type=str, parameter_types={'chars': _NULLABLE_STR})
        for name in ('lstrip', 'rstrip', 'strip')
    },
    **{
        name: _MemberSpec(
            implementation=getattr(str, name),
            result_type=_STR_LIST,
            parameter_types={'sep': _NULLABLE_STR, 'maxsplit': int},
        )
        for name in ('split', 'rsplit')
    },
    'encode': _MemberSpec(
        implementation=_str_encode, result_type=bytes, parameter_types={'encoding': str, 'errors': str}
    ),
    'expandtabs': _MemberSpec(implementation=str.expandtabs, result_type=str, parameter_types={'tabsize': int}),
    'join': _MemberSpec(
        implementation=str.join,
        result_type=str,
        parameter_types={'iterable': LeafType(types=(str, list, tuple, dict), element=_STR_TYPE)},
    ),
    'partition': _MemberSpec(implementation=str.partition, result_type=_STR_TUPLE, parameter_types={'sep': str}),
    'removeprefix': _MemberSpec(implementation=str.removeprefix, result_type=str, parameter_types={'prefix': str}),
    'removesuffix': _MemberSpec(implementation=str.removesuffix, result_type=str, parameter_types={'suffix': str}),
    'replace': _MemberSpec(
        implementation=str.replace, result_type=str, parameter_types={'old': str, 'new': str, 'count': int}
    ),
    'rpartition': _MemberSpec(implementation=str.rpartition, result_type=_STR_TUPLE, parameter_types={'sep': str}),
    'splitlines': _MemberSpec(implementation=str.splitlines, result_type=_STR_LIST, parameter_types={'keepends': bool}),
    'zfill': _MemberSpec(implementation=str.zfill, result_type=str, parameter_types={'width': int}),
}
_MEMBERS: dict[tuple[MemberReceiverType, str], _MemberSpec] = {
    **{(MemberReceiverType.INT, name): spec for name, spec in _INT_MEMBERS.items()},
    **{(MemberReceiverType.STR, name): spec for name, spec in _STR_MEMBERS.items()},
    (MemberReceiverType.DICT, 'items'): _MemberSpec(
        implementation=snapshot_mapping_items, result_type=mapping_items_type, aliases_receiver=True
    ),
}
_NATIVE_TYPES = {
    MemberReceiverType.INT: int,
    MemberReceiverType.STR: str,
    MemberReceiverType.LIST: list,
    MemberReceiverType.DICT: dict,
}
_NODE_TYPES = {int: Int, float: Float, str: Str, bool: Bool}
_SCALAR_TYPES: dict[type, type] = {node: native for native, node in _NODE_TYPES.items()}
_MEMBER_NATIVE_TYPES: dict[type, type] = {**_SCALAR_TYPES, Dict: dict}
_T = t.TypeVar('_T')


def member_receiver_type(value_type: ValueType) -> MemberReceiverType:
    """Select a builtin interface from a receiver's declared type."""
    if isinstance(value_type, LeafType) and value_type.types:
        for receiver, kinds in (
            (MemberReceiverType.INT, (int, Int)),
            (MemberReceiverType.STR, (str, Str)),
            (MemberReceiverType.LIST, (list,)),
            (MemberReceiverType.DICT, (dict, Dict)),
        ):
            if all(kind in kinds for kind in value_type.types):
                return receiver
    msg = 'member calls in graph expressions require a receiver with a supported builtin type.'
    raise GraphTypeCheckError(msg)


def _data_property_getter(kind: type[Data], attribute: str) -> Callable[[Data], object]:
    """Find a public property without executing its descriptor."""
    member = inspect.getattr_static(kind, attribute, None)
    if not attribute.startswith('_') and isinstance(member, property) and member.fget is not None:
        return member.fget
    msg = f'`{kind.__name__}.{attribute}` is not a public property.'
    raise GraphTypeCheckError(msg)


def data_attribute_type(receiver: ValueType, attribute: str) -> LeafType:
    """Infer an ORM property read from the return annotation of its declared getter."""
    if (
        not isinstance(receiver, LeafType)
        or not receiver.types
        or not all(issubclass(kind, Data) for kind in receiver.types)
    ):
        msg = 'property access requires a non-nullable ORM Data receiver.'
        raise GraphTypeCheckError(msg)

    result: LeafType | None = None
    for kind in receiver.types:
        getter = _data_property_getter(kind, attribute)
        try:
            hints = t.get_type_hints(getter, include_extras=True)
        except (AttributeError, NameError, SyntaxError, TypeError) as exception:
            msg = f'cannot resolve the return annotation for `{kind.__name__}.{attribute}`: {exception}'
            raise GraphTypeCheckError(msg) from exception
        if 'return' not in hints:
            msg = f'`{kind.__name__}.{attribute}` requires a return annotation for use in a graph.'
            raise GraphTypeCheckError(msg)
        value_type = value_type_of(declaration_for_annotation(hints['return'], include_defaults=False))
        if not isinstance(value_type, LeafType) or not value_type.types:
            msg = f'`{kind.__name__}.{attribute}` must declare a graph value type.'
            raise GraphTypeCheckError(msg)
        if result is not None and result != value_type:
            msg = f'property `{attribute}` must have the same result type on every receiver alternative.'
            raise GraphTypeCheckError(msg)
        result = value_type
    assert result is not None
    return result


def _member_spec(receiver_type: MemberReceiverType, member: str) -> _MemberSpec:
    name = f'{receiver_type.value}.{member}'
    if (spec := _MEMBERS.get((receiver_type, member))) is None:
        msg = f'member `{name}` is not supported.'
        raise GraphTypeCheckError(msg)
    if spec.minimum_python is not None and sys.version_info[:2] < spec.minimum_python:
        major, minor = spec.minimum_python
        msg = f'member `{name}` requires Python {major}.{minor} or later.'
        raise GraphTypeCheckError(msg)
    return spec


def infer_member_result(receiver_type: MemberReceiverType, member: str, receiver: ValueType | None) -> LeafType:
    """Infer a member call's result before constructing the expression."""
    result_type = _member_spec(receiver_type, member).result_type
    if isinstance(result_type, type):
        return LeafType(types=(result_type,))
    if isinstance(result_type, LeafType):
        return result_type
    if receiver is None:
        msg = f'member `{receiver_type.value}.{member}` requires a receiver.'
        raise GraphTypeCheckError(msg)
    return result_type(receiver)


def bind_member_arguments(
    receiver_type: MemberReceiverType, member: str, args: Sequence[_T], kwargs: Mapping[str, _T], *, has_receiver: bool
) -> dict[str, _T]:
    """Bind positional and keyword syntax to the builtin's parameter names."""
    spec = _member_spec(receiver_type, member)
    if not has_receiver and not spec.on_type:
        if receiver_type is MemberReceiverType.INT:
            msg = f'member `int.{member}` requires an integer instance.'
        else:
            msg = f'member `{receiver_type.value}.{member}` requires a {receiver_type.value} instance.'
        raise GraphTypeCheckError(msg)
    signature = spec.signature
    prefix = (None,) if not spec.on_type else ()
    try:
        bound = signature.bind(*prefix, *args, **kwargs)
    except TypeError as exception:
        msg = f'invalid arguments for member `{member}`: {exception}.'
        raise GraphTypeCheckError(msg) from exception
    # Signature.bind returns parameter order, not the order Python evaluates arguments.
    names = tuple(signature.parameters)[len(prefix) : len(prefix) + len(args)]
    return {name: bound.arguments[name] for name in (*names, *kwargs)}


def check_member_argument_types(
    receiver_type: MemberReceiverType, member: str, arguments: Mapping[str, ValueType]
) -> None:
    """Check bound argument types against the member's declared parameter types."""
    spec = _member_spec(receiver_type, member)
    for name, value_type in arguments.items():
        parameter = spec.parameter_types[name]
        if not _accepts_member_type(value_type, _member_parameter_type(parameter)):
            if isinstance(parameter, type):
                requirement = f'non-nullable `{parameter.__name__}`'
            else:
                requirement = _describe_member_type(parameter)
            msg = f'member `{receiver_type.value}.{member}` argument `{name}` requires {requirement}.'
            raise GraphTypeCheckError(msg)


def _member_parameter_type(parameter: type | LeafType) -> LeafType:
    return LeafType(types=(parameter,)) if isinstance(parameter, type) else parameter


def _accepts_member_type(value: ValueType, expected: LeafType) -> bool:
    if not isinstance(value, LeafType) or not value.types or not expected.types:
        return False
    for kind in value.types:
        native = _MEMBER_NATIVE_TYPES.get(kind, kind)
        if native not in expected.types:
            return False
        if native in (list, tuple) and isinstance(expected.element, LeafType):
            if value.element is None or not _accepts_member_type(value.element, expected.element):
                return False
    return True


def _describe_member_type(expected: LeafType) -> str:
    names = []
    for kind in expected.types or ():
        name = 'None' if kind is type(None) else kind.__name__
        if kind in (list, tuple) and isinstance(expected.element, LeafType):
            element = _describe_member_type(expected.element).replace('`', '')
            name = f'{name}[{element}]' if kind is list else f'{name}[{element}, ...]'
        names.append(f'`{name}`')
    return ' or '.join(names)


def _check_stored_member_arguments(expression: MemberCall) -> None:
    """Re-bind a stored call without letting keyword syntax smuggle in positional-only parameters.

    Stored calls keep arguments by name, while source binding enforces each signature's
    positional-only contract. Splitting by parameter kind accepts the stored names for
    validation but still rejects missing or unexpected arguments through the same binder.
    """
    spec = _member_spec(expression.receiver_type, expression.member)
    parameters = list(spec.signature.parameters.values())
    if not spec.on_type:
        parameters = parameters[1:]
    positional: list[ValueExpr] = []
    keyword: dict[str, ValueExpr] = {}
    skipped_positional = False
    for parameter in parameters:
        if parameter.name not in expression.arguments:
            skipped_positional |= parameter.kind is inspect.Parameter.POSITIONAL_ONLY
        elif parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            if skipped_positional:
                msg = f'invalid arguments for member `{expression.member}`: missing positional argument.'
                raise GraphTypeCheckError(msg)
            positional.append(expression.arguments[parameter.name])
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            msg = f'invalid arguments for member `{expression.member}`: unexpected arguments.'
            raise GraphTypeCheckError(msg)
        else:
            keyword[parameter.name] = expression.arguments[parameter.name]
    expected = {parameter.name for parameter in parameters}
    if set(expression.arguments) - expected:
        msg = f'invalid arguments for member `{expression.member}`: unexpected arguments.'
        raise GraphTypeCheckError(msg)
    bind_member_arguments(
        expression.receiver_type,
        expression.member,
        positional,
        keyword,
        has_receiver=expression.receiver is not None,
    )


_MAX_INT_POWER: t.Final = 1024
"""Largest accepted exponent for ``int ** int``; larger powers would allocate unbounded memory."""

_MAX_SHIFT: t.Final = 1024
"""Largest accepted shift amount for ``<<`` and ``>>``; larger shifts would allocate unbounded memory."""


def _leaf_names(value_type: ValueType) -> tuple[type, ...] | None:
    """Return the declared leaf alternatives, or `None` for an unconstrained leaf."""
    if not isinstance(value_type, LeafType) or not value_type.types:
        return None
    return value_type.types


def _native_alternatives(value_type: ValueType) -> tuple[type, ...]:
    """Map declared kinds to their native scalars for operator checks."""
    kinds = _leaf_names(value_type)
    if kinds is None:
        msg = 'operators require declared operand types.'
        raise GraphTypeCheckError(msg)
    mapped: list[type] = []
    for kind in kinds:
        if kind in (int, Int):
            mapped.append(int)
        elif kind in (float, Float):
            mapped.append(float)
        elif kind in (bool, Bool):
            mapped.append(bool)
        elif kind in (str, Str):
            mapped.append(str)
        elif kind is type(None):
            mapped.append(type(None))
        else:
            msg = 'operators require non-nullable int, float, bool, str, or None operands.'
            raise GraphTypeCheckError(msg)
    return tuple(dict.fromkeys(mapped))


_NUMERIC = frozenset({int, float})
_INTEGER_OPERATORS = frozenset(
    {
        BinaryOperator.POWER,
        BinaryOperator.BIT_AND,
        BinaryOperator.BIT_OR,
        BinaryOperator.BIT_XOR,
        BinaryOperator.LSHIFT,
        BinaryOperator.RSHIFT,
    }
)


def infer_arithmetic_type(operation: BinaryOperator, left: ValueType, right: ValueType) -> LeafType:
    """Every possible combination of declared operand types must be supported."""
    results: dict[type, None] = {}
    for lhs in _native_alternatives(left):
        for rhs in _native_alternatives(right):
            if operation in _INTEGER_OPERATORS:
                if lhs is not int or rhs is not int:
                    msg = 'bitwise, shift, and power operators require non-nullable int operands.'
                    raise GraphTypeCheckError(msg)
                results[int] = None
            elif operation is BinaryOperator.ADD and lhs is rhs is str:
                results[str] = None
            elif operation is BinaryOperator.ADD and {lhs, rhs} == {bool, int}:
                results[int] = None
            elif lhs in _NUMERIC and rhs in _NUMERIC:
                results[float if operation is BinaryOperator.TRUE_DIVIDE or float in (lhs, rhs) else int] = None
            elif operation is BinaryOperator.ADD and lhs is rhs is bool:
                msg = 'arithmetic in graph expressions does not support bool with bool.'
                raise GraphTypeCheckError(msg)
            elif operation is BinaryOperator.ADD and bool in (lhs, rhs):
                msg = 'arithmetic in graph expressions only supports bool with int.'
                raise GraphTypeCheckError(msg)
            else:
                msg = 'arithmetic in graph expressions requires non-nullable int or float operands.'
                raise GraphTypeCheckError(msg)
    return LeafType(types=tuple(results))


def infer_unary_type(operation: UnaryOperator, operand: ValueType) -> LeafType:
    """Check a unary sign operand and derive its result type."""
    kinds = _native_alternatives(operand)
    if not set(kinds) <= {int, float} or bool in kinds:
        msg = 'unary operators require a non-nullable int or float operand.'
        raise GraphTypeCheckError(msg)
    if float not in kinds:
        return LeafType(types=(int,))
    if int not in kinds:
        return LeafType(types=(float,))
    return LeafType(types=(int, float))


def infer_comparison_type(operation: ComparisonOperator, left: ValueType, right: ValueType) -> LeafType:
    """Check comparison operand categories and derive the boolean result type."""
    if operation in (ComparisonOperator.IS, ComparisonOperator.IS_NOT):
        if isinstance(left, LeafType) and isinstance(right, LeafType) and (type(None),) in (left.types, right.types):
            return LeafType(types=(bool,))
        msg = '`is` comparisons in graph expressions only support `None`.'
        raise GraphTypeCheckError(msg)
    left_kinds, right_kinds = _native_alternatives(left), _native_alternatives(right)
    if operation in (ComparisonOperator.LT, ComparisonOperator.LTE, ComparisonOperator.GT, ComparisonOperator.GTE):
        for kinds in (left_kinds, right_kinds):
            if not set(kinds) <= {int, float} or bool in kinds:
                msg = 'ordering comparisons require non-nullable int or float operands.'
                raise GraphTypeCheckError(msg)
        return LeafType(types=(bool,))
    if operation in (ComparisonOperator.EQ, ComparisonOperator.NE):
        left_numeric = set(left_kinds) <= {int, float} and bool not in left_kinds
        right_numeric = set(right_kinds) <= {int, float} and bool not in right_kinds
        if left_numeric and right_numeric:
            return LeafType(types=(bool,))
        if set(left_kinds) == {bool} and set(right_kinds) == {bool}:
            return LeafType(types=(bool,))
        if set(left_kinds) == {str} and set(right_kinds) == {str}:
            return LeafType(types=(bool,))
        msg = 'equality requires two numeric, two bool, or two string operands.'
        raise GraphTypeCheckError(msg)
    assert_never(operation)


def _strict_bool_native(value_type: ValueType) -> None:
    """Require a non-nullable boolean leaf, accepting `bool` and `Bool` alike."""
    kinds = _native_alternatives(value_type)
    if tuple(kinds) != (bool,):
        msg = 'boolean operations require non-nullable bool operands.'
        raise GraphTypeCheckError(msg)


def infer_not_type(operand: ValueType) -> LeafType:
    """Check a `not` operand and derive its boolean result type."""
    _strict_bool_native(operand)
    return LeafType(types=(bool,))


def infer_boolean_type(operation: BooleanOperator, left: ValueType, right: ValueType) -> LeafType:
    """Check both sides of `and`/`or` and derive the native boolean result type."""
    _strict_bool_native(left)
    _strict_bool_native(right)
    return LeafType(types=(bool,))


def infer_conditional_type(condition: ValueType, body: ValueType, orelse: ValueType) -> LeafType:
    """Unify both arms to a single non-nullable native scalar type."""
    _strict_bool_native(condition)
    if isinstance(body, LeafType) and isinstance(orelse, LeafType) and body.types and orelse.types:
        kinds = {_SCALAR_TYPES.get(kind, kind) for kind in (*body.types, *orelse.types)}
        if len(kinds) == 1 and kinds <= {int, float, bool, str, bytes}:
            return LeafType(types=tuple(kinds))
    msg = 'conditional branches must share a common non-nullable scalar type.'
    raise GraphTypeCheckError(msg)


def check_format_type(spec: str, operand: ValueType) -> None:
    """Validate an explicit, bounded format spec against all operand types."""
    if spec == '':
        allowed = {bool, int, float, str}
    elif spec == 's':
        allowed = {str}
    elif spec == 'd':
        allowed = {int}
    elif re.fullmatch(r'\.(?:[0-9]|1[0-2])f', spec):
        allowed = {int, float}
    else:
        msg = f'unsupported f-string format spec {spec!r}.'
        raise GraphTypeCheckError(msg)
    if not set(_native_alternatives(operand)) <= allowed:
        msg = f'f-string format spec {spec!r} does not accept this operand type.'
        raise GraphTypeCheckError(msg)


def comprehension_result(value: ValueType, key: ValueType | None) -> LeafType:
    """Return the collection type for a checked comprehension body."""
    if not isinstance(value, LeafType) or not value.types:
        msg = 'comprehensions require a declared element type.'
        raise GraphTypeCheckError(msg)
    if key is not None and (
        not isinstance(key, LeafType) or not key.types or any(kind not in (str, Str) for kind in key.types)
    ):
        msg = 'dict comprehensions require string keys.'
        raise GraphTypeCheckError(msg)
    return LeafType(types=(list if key is None else dict,), element=value)


def infer_expression(expression: ValueExpr, scope: NamespaceType) -> LeafType:
    """Infer the type of the present value produced by a successful evaluation."""
    if isinstance(expression, Literal):
        return LeafType(types=(type(expression.value),))
    if isinstance(expression, Reference):
        value_type = value_type_at(scope, expression.path)
        if value_type is None:
            msg = f'expression reference `{expression.path}` does not name a declared input.'
            raise GraphTypeCheckError(msg)
        if not isinstance(value_type, LeafType):
            msg = f'expression reference `{expression.path}` must select a value, not a namespace.'
            raise GraphTypeCheckError(msg)
        return value_type
    if isinstance(expression, BinaryOperation):
        return infer_arithmetic_type(
            expression.operation,
            infer_expression(expression.left, scope),
            infer_expression(expression.right, scope),
        )
    if isinstance(expression, UnaryOperation):
        return infer_unary_type(expression.operation, infer_expression(expression.operand, scope))
    if isinstance(expression, Comparison):
        return infer_comparison_type(
            expression.operation,
            infer_expression(expression.left, scope),
            infer_expression(expression.right, scope),
        )
    if isinstance(expression, ComparisonChain):
        types = tuple(infer_expression(operand, scope) for operand in expression.operands)
        for index, operation in enumerate(expression.operations):
            infer_comparison_type(operation, types[index], types[index + 1])
        return LeafType(types=(bool,))
    if isinstance(expression, NotOperation):
        return infer_not_type(infer_expression(expression.operand, scope))
    if isinstance(expression, BooleanOperation):
        return infer_boolean_type(
            expression.operation,
            infer_expression(expression.left, scope),
            infer_expression(expression.right, scope),
        )
    if isinstance(expression, Conditional):
        return infer_conditional_type(
            infer_expression(expression.condition, scope),
            infer_expression(expression.body, scope),
            infer_expression(expression.orelse, scope),
        )
    if isinstance(expression, MemberCall):
        receiver = None if expression.receiver is None else infer_expression(expression.receiver, scope)
        if receiver is not None:
            actual = member_receiver_type(receiver)
            if actual is not expression.receiver_type:
                msg = (
                    f'member `{expression.receiver_type.value}.{expression.member}` '
                    f'requires a {expression.receiver_type.value} receiver, '
                    f'not `{actual.value}`.'
                )
                raise GraphTypeCheckError(msg)
        _check_stored_member_arguments(expression)
        arguments = {name: infer_expression(argument, scope) for name, argument in expression.arguments.items()}
        check_member_argument_types(expression.receiver_type, expression.member, arguments)
        return infer_member_result(expression.receiver_type, expression.member, receiver)
    if isinstance(expression, Comprehension):
        item = iteration_item_type(infer_expression(expression.source, scope))
        members = item if isinstance(item, tuple) else (item,)
        if len(members) != len(expression.slots) or set(expression.slots) & dict(scope.fields).keys():
            msg = 'comprehension slots do not match the iteration source.'
            raise GraphTypeCheckError(msg)
        local = NamespaceType(fields=(*scope.fields, *zip(expression.slots, members, strict=True)))
        for test in expression.filters:
            infer_not_type(infer_expression(test, local))
        return comprehension_result(
            infer_expression(expression.value, local),
            None if expression.key is None else infer_expression(expression.key, local),
        )
    if isinstance(expression, Application):
        return operation_spec(expression.name).infer(
            tuple(infer_expression(item, scope) for item in expression.operands)
        )
    if isinstance(expression, FormatValue):
        check_format_type(expression.spec, infer_expression(expression.operand, scope))
        return expression.value_type
    if isinstance(expression, MemberAccess):
        if member_receiver_type(infer_expression(expression.receiver, scope)) is not MemberReceiverType.INT:
            msg = 'integer properties in graph expressions require an int receiver.'
            raise GraphTypeCheckError(msg)
        return expression.value_type
    if isinstance(expression, AttributeAccess):
        return data_attribute_type(infer_expression(expression.receiver, scope), expression.attribute)
    assert_never(expression)


def dump_expression(expression: ValueExpr) -> dict[str, object]:
    """Serialize an expression as plain JSON data."""
    if isinstance(expression, Literal):
        if isinstance(expression.value, bytes):
            return {'kind': 'bytes', 'base64': base64.b64encode(expression.value).decode('ascii')}
        return {'kind': 'literal', 'value': expression.value}
    if isinstance(expression, Reference):
        return {'kind': 'ref', 'path': expression.path}
    if isinstance(expression, BinaryOperation):
        return {
            'kind': 'binary',
            'operation': expression.operation.value,
            'left': dump_expression(expression.left),
            'right': dump_expression(expression.right),
        }
    if isinstance(expression, UnaryOperation):
        return {
            'kind': 'unary',
            'operation': expression.operation.value,
            'operand': dump_expression(expression.operand),
        }
    if isinstance(expression, Comparison):
        return {
            'kind': 'comparison',
            'operation': expression.operation.value,
            'left': dump_expression(expression.left),
            'right': dump_expression(expression.right),
        }
    if isinstance(expression, ComparisonChain):
        return {
            'kind': 'comparison_chain',
            'operations': [operation.value for operation in expression.operations],
            'operands': [dump_expression(operand) for operand in expression.operands],
        }
    if isinstance(expression, NotOperation):
        return {'kind': 'not', 'operand': dump_expression(expression.operand)}
    if isinstance(expression, BooleanOperation):
        return {
            'kind': 'boolean',
            'operation': expression.operation.value,
            'left': dump_expression(expression.left),
            'right': dump_expression(expression.right),
        }
    if isinstance(expression, Conditional):
        return {
            'kind': 'conditional',
            'condition': dump_expression(expression.condition),
            'body': dump_expression(expression.body),
            'orelse': dump_expression(expression.orelse),
        }
    if isinstance(expression, MemberCall):
        return {
            'kind': 'member_call',
            'receiver_type': expression.receiver_type.value,
            'member': expression.member,
            'receiver': None if expression.receiver is None else dump_expression(expression.receiver),
            'arguments': [[name, dump_expression(value)] for name, value in expression.arguments.items()],
        }
    if isinstance(expression, Comprehension):
        return {
            'kind': 'comprehension',
            'source': dump_expression(expression.source),
            'slots': list(expression.slots),
            'filters': [dump_expression(item) for item in expression.filters],
            'value': dump_expression(expression.value),
            'key': None if expression.key is None else dump_expression(expression.key),
        }
    if isinstance(expression, Application):
        return {
            'kind': 'application',
            'name': expression.name,
            'operands': [dump_expression(item) for item in expression.operands],
        }
    if isinstance(expression, FormatValue):
        return {'kind': 'format', 'operand': dump_expression(expression.operand), 'spec': expression.spec}
    if isinstance(expression, MemberAccess):
        return {
            'kind': 'int_property',
            'member': expression.member,
            'receiver': dump_expression(expression.receiver),
        }
    if isinstance(expression, AttributeAccess):
        return {
            'kind': 'attribute',
            'attribute': expression.attribute,
            'receiver': dump_expression(expression.receiver),
        }
    assert_never(expression)


def load_expression(data: object) -> ValueExpr:
    """Rebuild a known expression, without resolving any runtime callables."""
    if isinstance(data, Mapping):
        if data.get('kind') == 'literal' and 'value' in data:
            return Literal(value=data['value'])
        if data.get('kind') == 'ref' and isinstance(path := data.get('path'), str):
            return Reference(path=path)
        if data.get('kind') == 'binary' and 'left' in data and 'right' in data:
            try:
                operation = BinaryOperator(data.get('operation'))
            except ValueError as exception:
                msg = 'unsupported binary operator.'
                raise GraphTypeCheckError(msg) from exception
            return BinaryOperation(
                operation=operation, left=load_expression(data['left']), right=load_expression(data['right'])
            )
        if data.get('kind') == 'unary' and 'operand' in data:
            try:
                unary = UnaryOperator(data.get('operation'))
            except ValueError as exception:
                msg = 'unsupported unary operator.'
                raise GraphTypeCheckError(msg) from exception
            return UnaryOperation(operation=unary, operand=load_expression(data['operand']))
        if data.get('kind') == 'comparison' and 'left' in data and 'right' in data:
            try:
                comparison = ComparisonOperator(data.get('operation'))
            except ValueError as exception:
                msg = 'unsupported comparison operator.'
                raise GraphTypeCheckError(msg) from exception
            return Comparison(
                operation=comparison, left=load_expression(data['left']), right=load_expression(data['right'])
            )
        if (
            data.get('kind') == 'comparison_chain'
            and isinstance(operations := data.get('operations'), list)
            and isinstance(operands := data.get('operands'), list)
        ):
            try:
                chain = tuple(ComparisonOperator(operation) for operation in operations)
            except ValueError as exception:
                msg = 'unsupported comparison operator.'
                raise GraphTypeCheckError(msg) from exception
            return ComparisonChain(operations=chain, operands=tuple(load_expression(operand) for operand in operands))
        if data.get('kind') == 'not' and 'operand' in data:
            return NotOperation(operand=load_expression(data['operand']))
        if data.get('kind') == 'boolean' and 'left' in data and 'right' in data:
            try:
                boolean = BooleanOperator(data.get('operation'))
            except ValueError as exception:
                msg = 'unsupported boolean operator.'
                raise GraphTypeCheckError(msg) from exception
            return BooleanOperation(
                operation=boolean, left=load_expression(data['left']), right=load_expression(data['right'])
            )
        if data.get('kind') == 'conditional' and 'condition' in data:
            if 'body' not in data or 'orelse' not in data:
                msg = f'malformed or unsupported graph expression: {data!r}.'
                raise GraphTypeCheckError(msg)
            return Conditional(
                condition=load_expression(data['condition']),
                body=load_expression(data['body']),
                orelse=load_expression(data['orelse']),
            )
        if data.get('kind') == 'member_call' and 'receiver' in data:
            try:
                receiver_type = MemberReceiverType(data.get('receiver_type'))
            except ValueError as exception:
                msg = 'unsupported member receiver type.'
                raise GraphTypeCheckError(msg) from exception
            name, arguments = data.get('member'), data.get('arguments')
            if (
                isinstance(name, str)
                and isinstance(arguments, list)
                and all(isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) for item in arguments)
                and len({item[0] for item in arguments}) == len(arguments)
            ):
                _member_spec(receiver_type, name)
                receiver = data['receiver']
                return MemberCall(
                    receiver_type=receiver_type,
                    member=name,
                    receiver=None if receiver is None else load_expression(receiver),
                    arguments={key: load_expression(value) for key, value in arguments},
                )
        if (
            data.get('kind') == 'comprehension'
            and isinstance(slots := data.get('slots'), list)
            and all(isinstance(slot, str) for slot in slots)
            and isinstance(filters := data.get('filters'), list)
            and {'source', 'value', 'key'} <= data.keys()
        ):
            key = data['key']
            return Comprehension(
                source=load_expression(data['source']),
                slots=tuple(slots),
                filters=tuple(load_expression(item) for item in filters),
                value=load_expression(data['value']),
                key=None if key is None else load_expression(key),
            )
        if (
            data.get('kind') == 'application'
            and isinstance(application := data.get('name'), str)
            and isinstance(arguments := data.get('operands'), list)
        ):
            operation_spec(application)
            return Application(name=application, operands=tuple(load_expression(item) for item in arguments))
        if data.get('kind') == 'format' and isinstance(spec := data.get('spec'), str) and 'operand' in data:
            return FormatValue(operand=load_expression(data['operand']), spec=spec)
        if (
            data.get('kind') == 'attribute'
            and 'receiver' in data
            and isinstance(attribute := data.get('attribute'), str)
        ):
            return AttributeAccess(receiver=load_expression(data['receiver']), attribute=attribute)
        if data.get('kind') == 'int_property' and 'receiver' in data:
            member_property = data.get('member')
            if not isinstance(member_property, str):
                msg = 'unsupported integer property.'
                raise GraphTypeCheckError(msg)
            return MemberAccess(member=member_property, receiver=load_expression(data['receiver']))
        if data.get('kind') == 'bytes' and isinstance(encoded := data.get('base64'), str):
            try:
                return Literal(value=base64.b64decode(encoded, validate=True))
            except (ValueError, binascii.Error) as exception:
                msg = 'malformed bytes literal; expected base64.'
                raise GraphTypeCheckError(msg) from exception
    msg = f'malformed or unsupported graph expression: {data!r}.'
    raise GraphTypeCheckError(msg)


def evaluate_expression(expression: ValueExpr, scope: Mapping[str, object]) -> object:
    """Evaluate an expression against already-bound step inputs."""
    if isinstance(expression, Literal):
        return expression.value
    if isinstance(expression, Reference):
        try:
            return _at(scope, expression.path)
        except KeyError as exception:
            msg = f'expression input `{expression.path}` was not supplied.'
            raise GraphRuntimeError(msg) from exception
    if isinstance(expression, BinaryOperation):
        return _evaluate_binary(
            expression.operation,
            evaluate_expression(expression.left, scope),
            evaluate_expression(expression.right, scope),
        )
    if isinstance(expression, UnaryOperation):
        return _evaluate_unary(expression.operation, evaluate_expression(expression.operand, scope))
    if isinstance(expression, Comparison):
        return _evaluate_comparison(
            expression.operation,
            evaluate_expression(expression.left, scope),
            evaluate_expression(expression.right, scope),
        )
    if isinstance(expression, ComparisonChain):
        previous = evaluate_expression(expression.operands[0], scope)
        for operation, operand in zip(expression.operations, expression.operands[1:]):
            following = evaluate_expression(operand, scope)
            if not _evaluate_comparison(operation, previous, following):
                return False
            previous = following
        return True
    if isinstance(expression, NotOperation):
        return not _strict_bool_value(evaluate_expression(expression.operand, scope))
    if isinstance(expression, BooleanOperation):
        left = _strict_bool_value(evaluate_expression(expression.left, scope))
        if expression.operation is BooleanOperator.AND and not left:
            return False
        if expression.operation is BooleanOperator.OR and left:
            return True
        return _strict_bool_value(evaluate_expression(expression.right, scope))
    if isinstance(expression, Conditional):
        taken = _strict_bool_value(evaluate_expression(expression.condition, scope))
        value = evaluate_expression(expression.body if taken else expression.orelse, scope)
        kind = _SCALAR_TYPES.get(type(value), type(value))
        if kind in (int, float):
            return _number(value)
        if kind in (str, bool, bytes):
            return _member_value(value, kind)
        msg = 'conditional requires a non-nullable scalar value.'
        raise GraphRuntimeError(msg)
    if isinstance(expression, MemberCall):
        spec = _member_spec(expression.receiver_type, expression.member)
        prefix: tuple[object, ...] = ()
        if expression.receiver is not None:
            receiver = _member_value(
                evaluate_expression(expression.receiver, scope), _NATIVE_TYPES[expression.receiver_type]
            )
            if not spec.on_type:
                prefix = (receiver,)
        arguments = {
            name: _member_argument(
                evaluate_expression(value, scope), _member_parameter_type(spec.parameter_types[name])
            )
            for name, value in expression.arguments.items()
        }
        parameters = list(spec.signature.parameters.values())
        if not spec.on_type:
            parameters = parameters[1:]
        positional: list[object] = []
        keyword: dict[str, object] = {}
        for parameter in parameters:
            if parameter.name not in arguments:
                continue
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
                positional.append(arguments[parameter.name])
            else:
                keyword[parameter.name] = arguments[parameter.name]
        try:
            return spec.implementation(*prefix, *positional, **keyword)
        except (OverflowError, TypeError, ValueError) as exception:
            msg = f'member `{expression.receiver_type.value}.{expression.member}` failed: {exception}'
            raise GraphRuntimeError(msg) from exception
    if isinstance(expression, Comprehension):
        return _evaluate_comprehension(expression, scope)
    if isinstance(expression, Application):
        return execute_operation(
            expression.name, tuple(evaluate_expression(item, scope) for item in expression.operands)
        )
    if isinstance(expression, FormatValue):
        value = evaluate_expression(expression.operand, scope)
        kind = _SCALAR_TYPES.get(type(value), type(value))
        if kind in (int, float):
            value = _number(value)
        elif kind in (bool, str):
            value = _member_value(value, kind)
        else:
            msg = 'f-string formatting requires a scalar value.'
            raise GraphRuntimeError(msg)
        try:
            check_format_type(expression.spec, LeafType(types=(kind,)))
            return format(value, expression.spec)
        except (GraphTypeCheckError, ValueError, OverflowError) as exception:
            msg = f'f-string formatting failed: {exception}'
            raise GraphRuntimeError(msg) from exception
    if isinstance(expression, MemberAccess):
        receiver = _member_value(evaluate_expression(expression.receiver, scope), int)
        return getattr(receiver, expression.member)
    if isinstance(expression, AttributeAccess):
        receiver = evaluate_expression(expression.receiver, scope)
        if not isinstance(receiver, Data):
            msg = f'property access expected an ORM Data receiver, got `{type(receiver).__name__}`.'
            raise GraphRuntimeError(msg)
        try:
            getter = _data_property_getter(type(receiver), expression.attribute)
            return getter(receiver)
        except (AttributeError, GraphTypeCheckError, ValueError) as exception:
            msg = f'property `{type(receiver).__name__}.{expression.attribute}` failed: {exception}'
            raise GraphRuntimeError(msg) from exception
    assert_never(expression)


def _evaluate_comprehension(expression: Comprehension, scope: Mapping[str, object]) -> list[object] | dict[str, object]:
    source = evaluate_expression(expression.source, scope)
    result_list: list[object] = []
    result_dict: dict[str, object] = {}
    local = dict(scope)
    for row in iteration_rows(source):
        local.update(zip(expression.slots, row, strict=True))
        if not all(_strict_bool_value(evaluate_expression(item, local)) for item in expression.filters):
            continue
        if expression.key is None:
            result_list.append(evaluate_expression(expression.value, local))
        else:
            key = t.cast(str, _member_value(evaluate_expression(expression.key, local), str))
            result_dict[key] = evaluate_expression(expression.value, local)
    return result_list if expression.key is None else result_dict


def _strict_bool_value(value: object) -> bool:
    """Unwrap only boolean nodes without truthiness coercion."""
    if type(value) is Bool:
        return value.value
    if type(value) is bool:
        return value
    msg = 'boolean operations require bool values.'
    raise GraphRuntimeError(msg)


def _member_argument(value: object, expected: LeafType) -> object:
    actual = type(value)
    native = _MEMBER_NATIVE_TYPES.get(actual, actual)
    if native not in (expected.types or ()):
        msg = f'member call expected {_describe_member_type(expected)}, got `{actual.__name__}`.'
        raise GraphRuntimeError(msg)
    if native is dict:
        mapping = _member_value(value, dict)
        if not isinstance(mapping, dict) or any(type(key) is not str for key in mapping):
            msg = 'member calls require dictionaries with plain string keys.'
            raise GraphRuntimeError(msg)
        return mapping
    if isinstance(expected.element, LeafType):
        if type(value) is list:
            return [_member_argument(item, expected.element) for item in value]
        if type(value) is tuple:
            return tuple(_member_argument(item, expected.element) for item in value)
    return _member_value(value, native)


def _member_value(value: object, expected: type) -> object:
    """Unwrap only declared node equivalents and never dispatch on arbitrary objects."""
    if type(value) is _NODE_TYPES.get(expected):
        value = t.cast(Int | Float | Str | Bool, value).value
    elif expected is dict and type(value) is Dict:
        value = value.get_dict()
    if type(value) is not expected:
        msg = f'member call expected `{expected.__name__}`, got `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    return value


def _number(value: object) -> int | float:
    """Normalize only known numeric nodes; never dispatch to user-defined numeric methods."""
    if type(value) in (Int, Float):
        value = t.cast(Int | Float, value).value
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    msg = 'arithmetic in graph expressions requires finite int or float values.'
    raise GraphRuntimeError(msg)


def _integer(value: object) -> int:
    """Normalize only known integer nodes, rejecting booleans which subclass `int`."""
    if type(value) is Int:
        value = value.value
    if type(value) is int:
        return value
    msg = 'integer operators require int values.'
    raise GraphRuntimeError(msg)


def _evaluate_binary(operation: BinaryOperator, left: object, right: object) -> object:
    """Evaluate one binary operator without dispatching on arbitrary objects."""
    if operation in _INTEGER_OPERATORS:
        return _binary_integers(operation, _integer(left), _integer(right))
    if operation is BinaryOperator.ADD:
        if type(left) in (str, Str) or type(right) in (str, Str):
            return _text(left) + _text(right)
        left_value = left.value if type(left) is Bool else left
        right_value = right.value if type(right) is Bool else right
        if type(left_value) is bool and type(right_value) is not bool:
            return int(left_value) + _integer(right)
        if type(right_value) is bool and type(left_value) is not bool:
            return _integer(left) + int(right_value)
    return _checked_float_result(_binary_numbers(operation, _number(left), _number(right)))


def _text(value: object) -> str:
    """Normalize only known string nodes for concatenation."""
    if type(value) is Str:
        return value.value
    if type(value) is str:
        return value
    msg = 'string concatenation requires str values.'
    raise GraphRuntimeError(msg)


def _binary_numbers(operation: BinaryOperator, left: int | float, right: int | float) -> int | float:
    """Apply a numeric operator, mapping zero division and overflow to runtime errors."""
    try:
        if operation is BinaryOperator.ADD:
            return operator.add(left, right)
        if operation is BinaryOperator.SUBTRACT:
            return operator.sub(left, right)
        if operation is BinaryOperator.MULTIPLY:
            return operator.mul(left, right)
        if operation is BinaryOperator.FLOOR_DIVIDE:
            return operator.floordiv(left, right)
        if operation is BinaryOperator.MODULO:
            return operator.mod(left, right)
        if operation is BinaryOperator.TRUE_DIVIDE:
            return operator.truediv(left, right)
    except ZeroDivisionError as exception:
        msg = 'divide by zero in a graph expression.'
        raise GraphRuntimeError(msg) from exception
    except OverflowError as exception:
        msg = 'arithmetic result is outside the supported numeric range.'
        raise GraphRuntimeError(msg) from exception
    raise AssertionError(operation)


def _checked_float_result(value: int | float) -> int | float:
    """Reject nonfinite float results without coercing integer results."""
    if type(value) is float and not math.isfinite(value):
        msg = 'arithmetic result is nonfinite; requires finite int or float values.'
        raise GraphRuntimeError(msg)
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    msg = 'arithmetic in graph expressions requires finite int or float values.'
    raise GraphRuntimeError(msg)


def _binary_integers(operation: BinaryOperator, left: int, right: int) -> int:
    """Apply an integer-only operator with documented bounds on exponent and shift."""
    try:
        if operation is BinaryOperator.POWER:
            if right < 0:
                msg = 'power with a negative exponent is not supported.'
                raise GraphRuntimeError(msg)
            if right > _MAX_INT_POWER:
                msg = f'power exponent exceeds the supported bound {_MAX_INT_POWER}.'
                raise GraphRuntimeError(msg)
            return pow(left, right)
        if operation is BinaryOperator.BIT_AND:
            return operator.and_(left, right)
        if operation is BinaryOperator.BIT_OR:
            return operator.or_(left, right)
        if operation is BinaryOperator.BIT_XOR:
            return operator.xor(left, right)
        if operation in (BinaryOperator.LSHIFT, BinaryOperator.RSHIFT):
            if right < 0:
                msg = 'shift with a negative amount is not supported.'
                raise GraphRuntimeError(msg)
            if right > _MAX_SHIFT:
                msg = f'shift amount exceeds the supported bound {_MAX_SHIFT}.'
                raise GraphRuntimeError(msg)
            return operator.lshift(left, right) if operation is BinaryOperator.LSHIFT else operator.rshift(left, right)
    except (OverflowError, ValueError) as exception:
        msg = f'integer operation failed: {exception}'
        raise GraphRuntimeError(msg) from exception
    raise AssertionError(operation)


def _evaluate_unary(operation: UnaryOperator, operand: object) -> int | float:
    """Evaluate a unary sign without dispatching on arbitrary objects."""
    value = _number(operand)
    result = +value if operation is UnaryOperator.POS else -value
    if type(result) is float and not math.isfinite(result):
        msg = 'arithmetic result is nonfinite; requires finite int or float values.'
        raise GraphRuntimeError(msg)
    return result


def _evaluate_comparison(operation: ComparisonOperator, left: object, right: object) -> bool:
    """Evaluate a comparison without dispatching on arbitrary objects."""
    if operation in (ComparisonOperator.IS, ComparisonOperator.IS_NOT):
        # `x is None` holds exactly when the evaluated side is the `None` singleton.
        if left is None or right is None:
            matched = left is right
            return matched if operation is ComparisonOperator.IS else not matched
        msg = '`is` comparisons in graph expressions only support `None`.'
        raise GraphRuntimeError(msg)
    if operation in (ComparisonOperator.LT, ComparisonOperator.LTE, ComparisonOperator.GT, ComparisonOperator.GTE):
        left_number = _number(left)
        right_number = _number(right)
        comparisons = {
            ComparisonOperator.LT: operator.lt,
            ComparisonOperator.LTE: operator.le,
            ComparisonOperator.GT: operator.gt,
            ComparisonOperator.GTE: operator.ge,
        }
        return bool(comparisons[operation](left_number, right_number))
    if operation in (ComparisonOperator.EQ, ComparisonOperator.NE):
        matched = _equality(left, right)
        return matched if operation is ComparisonOperator.EQ else not matched
    assert_never(operation)


def _equality(left: object, right: object) -> bool:
    """Compare numerics, booleans, or strings strictly within one category."""
    if type(left) in (int, float, Int, Float) and type(right) in (int, float, Int, Float):
        return _number(left) == _number(right)
    if type(left) in (bool, Bool) and type(right) in (bool, Bool):
        return _member_value(left, bool) is _member_value(right, bool)
    if type(left) in (str, Str) and type(right) in (str, Str):
        return _text(left) == _text(right)
    msg = 'equality requires two numeric, two bool, or two string values.'
    raise GraphRuntimeError(msg)
