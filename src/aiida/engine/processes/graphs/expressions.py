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
import sys
import typing as t
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property

from typing_extensions import assert_never

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.engine.processes.graphs.inputs import _at
from aiida.engine.processes.graphs.shapes import LeafType, NamespaceType, ValueType, value_type_at
from aiida.orm.nodes.data.bool import Bool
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


@dataclass(frozen=True, kw_only=True)
class BinaryOperation:
    """Apply an operator to two Python expressions without scheduling either operand."""

    operation: BinaryOperator
    left: ValueExpr
    right: ValueExpr


class InlineType(str, Enum):
    """Builtin types whose members can be called inline."""

    INT = 'int'
    STR = 'str'


INT_PROPERTIES: t.Final = frozenset({'denominator', 'imag', 'numerator', 'real'})


@dataclass(frozen=True, kw_only=True)
class MemberCall:
    """Call a registered builtin member during expression evaluation."""

    receiver_type: InlineType
    member: str
    receiver: ValueExpr | None
    arguments: Mapping[str, ValueExpr] = field(default_factory=dict)

    @property
    def value_type(self) -> LeafType:
        """Return the result type declared by the member registry."""
        return LeafType(types=(_member_spec(self.receiver_type, self.member).result_type,))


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


ValueExpr: t.TypeAlias = Literal | Reference | BinaryOperation | MemberCall | MemberAccess


@dataclass(frozen=True, kw_only=True)
class _MemberSpec:
    implementation: Callable[..., object]
    result_type: type
    parameter_types: Mapping[str, type] = field(default_factory=dict)
    on_type: bool = False
    explicit_signature: inspect.Signature | None = None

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


def _int_from_bytes(bytes: bytes, byteorder: t.Literal['little', 'big'] = 'big', *, signed: bool = False) -> int:
    return int.from_bytes(bytes, byteorder, signed=signed)


_INT_MEMBERS = {
    'as_integer_ratio': _MemberSpec(implementation=int.as_integer_ratio, result_type=tuple),
    'bit_count': _MemberSpec(implementation=int.bit_count, result_type=int),
    'bit_length': _MemberSpec(implementation=int.bit_length, result_type=int),
    'conjugate': _MemberSpec(implementation=int.conjugate, result_type=int),
    'from_bytes': _MemberSpec(
        implementation=_int_from_bytes,
        result_type=int,
        parameter_types={'bytes': bytes, 'byteorder': str, 'signed': bool},
        on_type=True,
    ),
    'to_bytes': _MemberSpec(
        implementation=_int_to_bytes,
        result_type=bytes,
        parameter_types={'length': int, 'byteorder': str, 'signed': bool},
    ),
}
if sys.version_info >= (3, 12):
    _INT_MEMBERS['is_integer'] = _MemberSpec(implementation=int.is_integer, result_type=bool)
_STR_MEMBERS: dict[str, _MemberSpec] = {
    'lower': _MemberSpec(
        implementation=str.lower,
        result_type=str,
        # `str.lower` is inspectable, but keep the signature explicit like the other string members.
        explicit_signature=inspect.Signature((inspect.Parameter('self', inspect.Parameter.POSITIONAL_ONLY),)),
    ),
    'startswith': _MemberSpec(
        implementation=str.startswith,
        result_type=bool,
        parameter_types={'prefix': str},
        # `str.startswith` exposes no inspectable signature and also accepts `start`/`end`;
        # the inline contract is exactly one positional `prefix` with no keywords.
        explicit_signature=inspect.Signature(
            (
                inspect.Parameter('self', inspect.Parameter.POSITIONAL_ONLY),
                inspect.Parameter('prefix', inspect.Parameter.POSITIONAL_ONLY),
            )
        ),
    ),
}
_MEMBERS: dict[tuple[InlineType, str], _MemberSpec] = {
    **{(InlineType.INT, name): spec for name, spec in _INT_MEMBERS.items()},
    **{(InlineType.STR, name): spec for name, spec in _STR_MEMBERS.items()},
}
_NATIVE_TYPES = {InlineType.INT: int, InlineType.STR: str}
_NODE_TYPES = {int: Int, str: Str, bool: Bool}
_T = t.TypeVar('_T')


def member_receiver_type(value_type: ValueType) -> InlineType:
    """Select a builtin interface from a receiver's declared type."""
    if isinstance(value_type, LeafType) and value_type.types and all(kind in (int, Int) for kind in value_type.types):
        return InlineType.INT
    if isinstance(value_type, LeafType) and value_type.types and all(kind in (str, Str) for kind in value_type.types):
        return InlineType.STR
    msg = 'member calls in graph expressions require a receiver with a supported builtin type (currently int, str).'
    raise GraphTypeCheckError(msg)


def _member_spec(receiver_type: InlineType, member: str) -> _MemberSpec:
    if (spec := _MEMBERS.get((receiver_type, member))) is not None:
        if receiver_type is InlineType.INT and member == 'is_integer' and not hasattr(int, 'is_integer'):
            msg = 'member `int.is_integer` requires Python 3.12 or later.'
            raise GraphTypeCheckError(msg)
        return spec
    if receiver_type is InlineType.INT and member == 'is_integer':
        msg = 'member `int.is_integer` requires Python 3.12 or later.'
    else:
        msg = f'member `{receiver_type.value}.{member}` is not supported.'
    raise GraphTypeCheckError(msg)


def bind_member_arguments(
    receiver_type: InlineType, member: str, args: Sequence[_T], kwargs: Mapping[str, _T], *, has_receiver: bool
) -> dict[str, _T]:
    """Bind positional and keyword syntax to the builtin's parameter names."""
    spec = _member_spec(receiver_type, member)
    if not has_receiver and not spec.on_type:
        if receiver_type is InlineType.INT:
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
    if prefix:
        del bound.arguments[next(iter(signature.parameters))]
    return t.cast('dict[str, _T]', bound.arguments)


def check_member_argument_types(receiver_type: InlineType, member: str, arguments: Mapping[str, ValueType]) -> None:
    """Check bound argument types against the member's declared parameter types."""
    spec = _member_spec(receiver_type, member)
    for name, value_type in arguments.items():
        expected = spec.parameter_types[name]
        if (
            not isinstance(value_type, LeafType)
            or not value_type.types
            or any(kind not in (expected, _NODE_TYPES.get(expected, expected)) for kind in value_type.types)
        ):
            msg = (
                f'member `{receiver_type.value}.{member}` argument `{name}` '
                f'requires non-nullable `{expected.__name__}`.'
            )
            raise GraphTypeCheckError(msg)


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
    positional: list = []
    keyword: dict[str, ValueExpr] = {}
    for parameter in parameters:
        if parameter.name in expression.arguments:
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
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


def _numeric_types(value_type: ValueType) -> tuple[type, ...]:
    if (
        not isinstance(value_type, LeafType)
        or not value_type.types
        or any(kind not in (int, float, Int, Float) for kind in value_type.types)
    ):
        msg = 'arithmetic in graph expressions requires non-nullable int or float operands.'
        raise GraphTypeCheckError(msg)
    return tuple(float if kind in (float, Float) else int for kind in value_type.types)


def infer_binary_type(left: ValueType, right: ValueType) -> LeafType:
    """Check numeric operand types and derive the type of their result."""
    left_types, right_types = _numeric_types(left), _numeric_types(right)
    if float not in left_types and float not in right_types:
        return LeafType(types=(int,))
    return LeafType(types=(int, float) if int in left_types and int in right_types else (float,))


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
        return infer_binary_type(infer_expression(expression.left, scope), infer_expression(expression.right, scope))
    if isinstance(expression, MemberCall):
        if expression.receiver is not None:
            actual = member_receiver_type(infer_expression(expression.receiver, scope))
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
        return expression.value_type
    if isinstance(expression, MemberAccess):
        if member_receiver_type(infer_expression(expression.receiver, scope)) is not InlineType.INT:
            msg = 'integer properties in graph expressions require an int receiver.'
            raise GraphTypeCheckError(msg)
        return expression.value_type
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
    if isinstance(expression, MemberCall):
        return {
            'kind': 'member_call',
            'receiver_type': expression.receiver_type.value,
            'member': expression.member,
            'receiver': None if expression.receiver is None else dump_expression(expression.receiver),
            'arguments': {name: dump_expression(value) for name, value in expression.arguments.items()},
        }
    if isinstance(expression, MemberAccess):
        return {
            'kind': 'int_property',
            'member': expression.member,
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
        if data.get('kind') == 'member_call' and 'receiver' in data:
            try:
                receiver_type = InlineType(data.get('receiver_type'))
            except ValueError as exception:
                msg = 'unsupported member receiver type.'
                raise GraphTypeCheckError(msg) from exception
            name, arguments = data.get('member'), data.get('arguments')
            if (
                isinstance(name, str)
                and isinstance(arguments, Mapping)
                and all(isinstance(key, str) for key in arguments)
            ):
                _member_spec(receiver_type, name)
                receiver = data['receiver']
                return MemberCall(
                    receiver_type=receiver_type,
                    member=name,
                    receiver=None if receiver is None else load_expression(receiver),
                    arguments={key: load_expression(value) for key, value in arguments.items()},
                )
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
        left = _number(evaluate_expression(expression.left, scope))
        right = _number(evaluate_expression(expression.right, scope))
        operations = {
            BinaryOperator.ADD: operator.add,
            BinaryOperator.SUBTRACT: operator.sub,
            BinaryOperator.MULTIPLY: operator.mul,
        }
        try:
            return _number(operations[expression.operation](left, right))
        except OverflowError as exception:
            msg = 'arithmetic result is outside the supported numeric range.'
            raise GraphRuntimeError(msg) from exception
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
            name: _member_value(evaluate_expression(value, scope), spec.parameter_types[name])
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
        except (OverflowError, ValueError) as exception:
            msg = f'member `{expression.receiver_type.value}.{expression.member}` failed: {exception}'
            raise GraphRuntimeError(msg) from exception
    if isinstance(expression, MemberAccess):
        receiver = _member_value(evaluate_expression(expression.receiver, scope), int)
        return getattr(receiver, expression.member)
    assert_never(expression)


def _member_value(value: object, expected: type) -> object:
    """Unwrap only declared node equivalents and never dispatch on arbitrary objects."""
    if type(value) is _NODE_TYPES.get(expected):
        value = t.cast(Int | Str | Bool, value).value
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
