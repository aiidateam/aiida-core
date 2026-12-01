###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Pure inline expressions evaluated by the graph scheduler.

Inline arithmetic and list comprehensions never create nodes: an expression evaluates to a
plain Python value that wires into an explicit task argument through the same serialization
path as literals. Precise computation recorded as scientific provenance belongs in a task,
since inline ``@task`` inputs are materialized as values only.
"""

from __future__ import annotations

import math
import typing as t
from collections.abc import Mapping
from dataclasses import dataclass

from typing_extensions import assert_never

from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError
from aiida.engine.processes.graphs.inputs import _at
from aiida.engine.processes.graphs.shapes import json_default

__all__ = (
    'Attribute',
    'BinaryOperation',
    'BuiltinCall',
    'Comparison',
    'DictComprehension',
    'Expression',
    'FormatField',
    'FormattedString',
    'Index',
    'IsMember',
    'IsNone',
    'ListComprehension',
    'Literal',
    'Reference',
    'Slice',
    'UnaryOperation',
    'dump_expression',
    'evaluate_expression',
    'literal',
    'load_expression',
    'ref',
)


@dataclass(frozen=True, kw_only=True)
class Literal:
    """A finite JSON value produced inline."""

    value: t.Any = None


@dataclass(frozen=True, kw_only=True)
class Reference:
    """A dotted path into the step inputs, read as an alias."""

    path: str


@dataclass(frozen=True, kw_only=True)
class Attribute:
    """A safe `.value` read unwrapping one scalar node to its plain value."""

    target: Expression
    attr: str


@dataclass(frozen=True, kw_only=True)
class Index:
    """A position into a typed collection: an `int` into `list[T]`, a `str` into `dict[str, T]`."""

    target: Expression
    index: Expression


@dataclass(frozen=True, kw_only=True)
class Slice:
    """A `lower:upper:step` view over a `list[T]` (keeping `T`) or a `str`."""

    target: Expression
    lower: Expression
    upper: Expression
    step: Expression


@dataclass(frozen=True, kw_only=True)
class UnaryOperation:
    """A unary `+`/`-` over one numeric operand, or `not` over one boolean."""

    op: t.Literal['pos', 'neg', 'not']
    operand: Expression


@dataclass(frozen=True, kw_only=True)
class BinaryOperation:
    """A binary `+`, `-`, `*`, `//`, `%`, or `/` over two numeric operands."""

    op: t.Literal['add', 'sub', 'mul', 'floordiv', 'mod', 'truediv']
    left: Expression
    right: Expression


@dataclass(frozen=True, kw_only=True)
class Comparison:
    """A numeric ordering or equality comparison computing a `bool`."""

    op: t.Literal['lt', 'le', 'gt', 'ge', 'eq', 'ne']
    left: Expression
    right: Expression


@dataclass(frozen=True, kw_only=True)
class IsNone:
    """A presence test `is None` or `is not None` computing a `bool`."""

    op: t.Literal['is_none', 'is_not_none']
    operand: Expression


@dataclass(frozen=True, kw_only=True)
class IsMember:
    """A declared error-member test `is` or `is not` computing a `bool`."""

    op: t.Literal['is_member', 'is_not_member']
    operand: Expression
    enum_id: str
    member: str


@dataclass(frozen=True, kw_only=True)
class ListComprehension:
    """A `[element for item in source]` map over a list, evaluated inline."""

    element: Expression
    source: Expression
    item: str
    kind: type[int] | type[float]
    source_kind: type[int] | type[float]
    filters: tuple[Expression, ...] = ()


@dataclass(frozen=True, kw_only=True)
class DictComprehension:
    """A `{key: value for key, item in source.items()}` rebuild over a mapping."""

    key: Expression
    value: Expression
    source: Expression
    key_item: str
    value_item: str
    kind: type[int] | type[float]
    source_kind: type[int] | type[float]
    filters: tuple[Expression, ...] = ()


@dataclass(frozen=True, kw_only=True)
class BuiltinCall:
    """A selected builtin or method call over inline values, evaluated without user dispatch.

    Only the listed `func` names run inline, each with a fixed arity and explicit
    operand contracts checked at build time; evaluation unwraps exact runtime types
    (`type(value) is str`, never `isinstance` on user classes) before applying the
    corresponding builtin. New builtins extend `func`, `args`, and the evaluators
    below instead of adding one dataclass per call.
    """

    func: t.Literal['lower', 'startswith', 'len', 'abs', 'sum', 'bytes']
    args: tuple[Expression, ...]


@dataclass(frozen=True, kw_only=True)
class FormatField:
    """One interpolated field of a scalar f-string: the value expression and its format spec."""

    value: Expression
    spec: str


@dataclass(frozen=True, kw_only=True)
class FormattedString:
    """A scalar f-string with an explicit allowlist of specs, evaluated without `__format__` dispatch.

    `template` holds the literal pieces around each field (`len(template) == len(fields) + 1`);
    each field carries its value expression and a spec validated at build time for its
    scalar kind (`int`, `float`, `str`, `bool`). Evaluation unwraps exact runtime types
    before applying the corresponding builtin formatting.
    """

    template: tuple[str, ...]
    fields: tuple[FormatField, ...]


Expression: t.TypeAlias = (
    'Literal | Reference | Attribute | Index | Slice | UnaryOperation | BinaryOperation | Comparison | '
    'IsNone | IsMember | ListComprehension | DictComprehension | BuiltinCall | FormattedString'
)
"""An inline expression: a literal, alias, arithmetic, comparison, predicate, map, builtin, or f-string."""


def literal(value: t.Any) -> Literal:
    """Return a literal expression holding a finite JSON value."""
    return Literal(value=json_default(value))


def ref(path: t.Any) -> Reference:
    """Return a reference expression reading one dotted path of the step inputs."""
    if not isinstance(path, str) or not path or any(not part for part in path.split('.')):
        msg = f'an expression reference names a dotted input path, not `{path!r}`.'
        raise GraphTypeCheckError(msg)
    return Reference(path=path)


def dump_expression(expression: Expression) -> dict[str, t.Any]:
    """Serialize an expression to plain JSON."""
    if isinstance(expression, Literal):
        return {'kind': 'literal', 'value': json_default(expression.value)}
    if isinstance(expression, Reference):
        return {'kind': 'ref', 'path': ref(expression.path).path}
    if isinstance(expression, Attribute):
        return {'kind': 'attribute', 'target': dump_expression(expression.target), 'attr': expression.attr}
    if isinstance(expression, Index):
        return {
            'kind': 'index',
            'target': dump_expression(expression.target),
            'index': dump_expression(expression.index),
        }
    if isinstance(expression, Slice):
        return {
            'kind': 'slice',
            'target': dump_expression(expression.target),
            'lower': dump_expression(expression.lower),
            'upper': dump_expression(expression.upper),
            'step': dump_expression(expression.step),
        }
    if isinstance(expression, UnaryOperation):
        return {'kind': 'unary', 'op': expression.op, 'operand': dump_expression(expression.operand)}

    if isinstance(expression, BinaryOperation):
        return {
            'kind': 'binary',
            'op': expression.op,
            'left': dump_expression(expression.left),
            'right': dump_expression(expression.right),
        }
    if isinstance(expression, Comparison):
        return {
            'kind': 'comparison',
            'op': expression.op,
            'left': dump_expression(expression.left),
            'right': dump_expression(expression.right),
        }
    if isinstance(expression, IsNone):
        return {'kind': 'is_none', 'op': expression.op, 'operand': dump_expression(expression.operand)}
    if isinstance(expression, IsMember):
        return {
            'kind': 'is_member',
            'op': expression.op,
            'operand': dump_expression(expression.operand),
            'enum_id': expression.enum_id,
            'member': expression.member,
        }
    if isinstance(expression, ListComprehension):
        return {
            'kind': 'comprehension',
            'element': dump_expression(expression.element),
            'source': dump_expression(expression.source),
            'item': expression.item,
            'element_type': expression.kind.__name__,
            'source_element_type': expression.source_kind.__name__,
            'filters': [dump_expression(item) for item in expression.filters],
        }
    if isinstance(expression, DictComprehension):
        return {
            'kind': 'dictcomprehension',
            'key': dump_expression(expression.key),
            'value': dump_expression(expression.value),
            'source': dump_expression(expression.source),
            'key_item': expression.key_item,
            'value_item': expression.value_item,
            'element_type': expression.kind.__name__,
            'source_element_type': expression.source_kind.__name__,
            'filters': [dump_expression(item) for item in expression.filters],
        }
    if isinstance(expression, BuiltinCall):
        return {'kind': 'builtin', 'func': expression.func, 'args': [dump_expression(arg) for arg in expression.args]}
    if isinstance(expression, FormattedString):
        return {
            'kind': 'fstring',
            'template': list(expression.template),
            'fields': [{'value': dump_expression(field.value), 'spec': field.spec} for field in expression.fields],
        }
    assert_never(expression)


def load_expression(data: Mapping[str, t.Any]) -> Expression:
    """Rebuild an expression from its serialized form, rejecting executable payloads."""
    kind = data.get('kind')
    if kind == 'literal':
        if 'value' not in data:
            msg = 'malformed literal expression declaration; missing key `value`.'
            raise GraphTypeCheckError(msg)
        return literal(data['value'])
    if kind == 'ref':
        return ref(data.get('path'))
    if kind == 'attribute':
        target, attr = data.get('target'), data.get('attr')
        if not isinstance(target, Mapping) or attr != 'value':
            msg = 'malformed attribute expression declaration.'
            raise GraphTypeCheckError(msg)
        return Attribute(target=load_expression(target), attr=attr)
    if kind == 'index':
        target, index = data.get('target'), data.get('index')
        if not isinstance(target, Mapping) or not isinstance(index, Mapping):
            msg = 'malformed index expression declaration.'
            raise GraphTypeCheckError(msg)
        return Index(target=load_expression(target), index=load_expression(index))
    if kind == 'slice':
        target, lower, upper, step = (data.get(name) for name in ('target', 'lower', 'upper', 'step'))
        if not all(isinstance(part, Mapping) for part in (target, lower, upper, step)):
            msg = 'malformed slice expression declaration.'
            raise GraphTypeCheckError(msg)
        assert isinstance(target, Mapping) and isinstance(lower, Mapping)
        assert isinstance(upper, Mapping) and isinstance(step, Mapping)
        return Slice(
            target=load_expression(target),
            lower=load_expression(lower),
            upper=load_expression(upper),
            step=load_expression(step),
        )
    if kind == 'unary':
        if data.get('op') not in ('pos', 'neg', 'not') or 'operand' not in data:
            msg = 'malformed unary expression declaration.'
            raise GraphTypeCheckError(msg)
        operand = data['operand']
        if not isinstance(operand, Mapping):
            msg = 'malformed unary expression declaration.'
            raise GraphTypeCheckError(msg)
        return UnaryOperation(op=data['op'], operand=load_expression(operand))
    if kind == 'binary':
        if data.get('op') not in ('add', 'sub', 'mul', 'floordiv', 'mod', 'truediv'):
            msg = 'malformed binary expression declaration.'
            raise GraphTypeCheckError(msg)
        if 'left' not in data or 'right' not in data:
            msg = 'malformed binary expression declaration.'
            raise GraphTypeCheckError(msg)
        left, right = data['left'], data['right']
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            msg = 'malformed binary expression declaration.'
            raise GraphTypeCheckError(msg)
        return BinaryOperation(op=data['op'], left=load_expression(left), right=load_expression(right))
    if kind == 'is_none':
        if data.get('op') not in ('is_none', 'is_not_none') or 'operand' not in data:
            msg = 'malformed presence expression declaration.'
            raise GraphTypeCheckError(msg)
        operand = data['operand']
        if not isinstance(operand, Mapping):
            msg = 'malformed presence expression declaration.'
            raise GraphTypeCheckError(msg)
        return IsNone(op=data['op'], operand=load_expression(operand))
    if kind == 'is_member':
        if data.get('op') not in ('is_member', 'is_not_member') or 'operand' not in data:
            msg = 'malformed member expression declaration.'
            raise GraphTypeCheckError(msg)
        operand = data['operand']
        enum_id, member = data.get('enum_id'), data.get('member')
        if not isinstance(operand, Mapping) or not isinstance(enum_id, str) or not enum_id:
            msg = 'malformed member expression declaration.'
            raise GraphTypeCheckError(msg)
        if not isinstance(member, str) or not member:
            msg = 'malformed member expression declaration.'
            raise GraphTypeCheckError(msg)
        return IsMember(op=data['op'], operand=load_expression(operand), enum_id=enum_id, member=member)
    if kind == 'comparison':
        if data.get('op') not in ('lt', 'le', 'gt', 'ge', 'eq', 'ne') or 'left' not in data or 'right' not in data:
            msg = 'malformed comparison expression declaration.'
            raise GraphTypeCheckError(msg)
        left, right = data['left'], data['right']
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            msg = 'malformed comparison expression declaration.'
            raise GraphTypeCheckError(msg)
        return Comparison(op=data['op'], left=load_expression(left), right=load_expression(right))
    if kind == 'comprehension':
        element, source, item = data.get('element'), data.get('source'), data.get('item')
        element_type, source_element_type = data.get('element_type'), data.get('source_element_type')
        raw_filters = data.get('filters', [])
        if (
            not isinstance(element, Mapping)
            or not isinstance(source, Mapping)
            or not isinstance(item, str)
            or not item
            or element_type not in ('int', 'float')
            or source_element_type not in ('int', 'float')
            or not isinstance(raw_filters, list)
            or any(not isinstance(part, Mapping) for part in raw_filters)
        ):
            msg = 'malformed comprehension expression declaration.'
            raise GraphTypeCheckError(msg)
        return ListComprehension(
            element=load_expression(element),
            source=load_expression(source),
            item=item,
            kind=int if element_type == 'int' else float,
            source_kind=int if source_element_type == 'int' else float,
            filters=tuple(load_expression(part) for part in raw_filters),
        )
    if kind == 'dictcomprehension':
        key, value, source = data.get('key'), data.get('value'), data.get('source')
        key_item, value_item = data.get('key_item'), data.get('value_item')
        element_type, source_element_type = data.get('element_type'), data.get('source_element_type')
        raw_filters = data.get('filters', [])
        if (
            not isinstance(key, Mapping)
            or not isinstance(value, Mapping)
            or not isinstance(source, Mapping)
            or not isinstance(key_item, str)
            or not key_item
            or not isinstance(value_item, str)
            or not value_item
            or key_item == value_item
            or element_type not in ('int', 'float')
            or source_element_type not in ('int', 'float')
            or not isinstance(raw_filters, list)
            or any(not isinstance(part, Mapping) for part in raw_filters)
        ):
            msg = 'malformed dict comprehension expression declaration.'
            raise GraphTypeCheckError(msg)
        return DictComprehension(
            key=load_expression(key),
            value=load_expression(value),
            source=load_expression(source),
            key_item=key_item,
            value_item=value_item,
            kind=int if element_type == 'int' else float,
            source_kind=int if source_element_type == 'int' else float,
            filters=tuple(load_expression(part) for part in raw_filters),
        )
    if kind == 'builtin':
        func, args = data.get('func'), data.get('args')
        if func not in ('lower', 'startswith', 'len', 'abs', 'sum', 'bytes') or not isinstance(args, list):
            msg = 'malformed builtin expression declaration.'
            raise GraphTypeCheckError(msg)
        if any(not isinstance(arg, Mapping) for arg in args):
            msg = 'malformed builtin expression declaration.'
            raise GraphTypeCheckError(msg)
        expected = {'lower': 1, 'startswith': 2, 'len': 1, 'abs': 1, 'bytes': 2}.get(func)
        if expected is None:
            if func != 'sum' or len(args) not in (1, 2):
                msg = 'malformed builtin expression declaration.'
                raise GraphTypeCheckError(msg)
        elif len(args) != expected:
            msg = 'malformed builtin expression declaration.'
            raise GraphTypeCheckError(msg)
        return BuiltinCall(func=func, args=tuple(load_expression(arg) for arg in args))
    if kind == 'fstring':
        template, fields = data.get('template'), data.get('fields')
        if (
            not isinstance(template, list)
            or not all(isinstance(piece, str) for piece in template)
            or not isinstance(fields, list)
        ):
            msg = 'malformed f-string expression declaration.'
            raise GraphTypeCheckError(msg)
        loaded: list[FormatField] = []
        for field in fields:
            if not isinstance(field, Mapping) or not isinstance(field.get('spec'), str):
                msg = 'malformed f-string expression declaration.'
                raise GraphTypeCheckError(msg)
            value = field.get('value')
            if not isinstance(value, Mapping):
                msg = 'malformed f-string expression declaration.'
                raise GraphTypeCheckError(msg)
            loaded.append(FormatField(value=load_expression(value), spec=field['spec']))
        if len(template) != len(loaded) + 1:
            msg = 'malformed f-string expression declaration.'
            raise GraphTypeCheckError(msg)
        return FormattedString(template=tuple(template), fields=tuple(loaded))
    msg = f'unsupported expression kind `{kind}`.'
    raise GraphTypeCheckError(msg)


def _unwrap_number(value: t.Any) -> int | float:
    """Return a stored numeric binding as a plain Python number."""
    from aiida.orm import Float, Int

    if isinstance(value, (Int, Float)):
        value = value.value
    if type(value) not in (int, float):
        msg = f'inline arithmetic needs `int` or `float`, not `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    if isinstance(value, float) and not math.isfinite(value):
        msg = 'inline arithmetic needs finite numbers; compute non-finite values in a task instead.'
        raise GraphRuntimeError(msg)
    return t.cast('int | float', value)


def _as_plain_str(value: t.Any) -> str | None:
    """Return a stored string binding as a plain Python `str`, or `None` when it is not one."""
    from aiida.orm import Str

    if isinstance(value, Str):
        value = value.value
    return value if type(value) is str else None


def _unwrap_add_operand(value: t.Any) -> tuple[int | float, bool]:
    """Return an `add` operand as a number, marking whether it was a boolean.

    Only addition mixes `bool` with `int`: `True` counts as `1`. Exact types keep
    user subclasses from intercepting the operation; `bool` with `float` stays rejected.
    """
    from aiida.orm import Bool, Float, Int

    if isinstance(value, (Int, Float)):
        value = value.value
    elif isinstance(value, Bool):
        value = value.value
    if type(value) is bool:
        return int(value), True
    if type(value) is int:
        return value, False
    if type(value) is float:
        if not math.isfinite(value):
            msg = 'inline arithmetic needs finite numbers; compute non-finite values in a task instead.'
            raise GraphRuntimeError(msg)
        return value, False
    msg = f'inline `+` needs `int`, `float`, or `bool`, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _check_finite(value: int | float) -> int | float:
    """Reject non-finite float results, keeping stored inputs to finite JSON values."""
    if isinstance(value, float) and not math.isfinite(value):
        msg = 'inline arithmetic produced a non-finite result; compute it in a task instead.'
        raise GraphRuntimeError(msg)
    return value


def _unwrap_bool(value: t.Any) -> bool:
    """Return a stored boolean binding as a plain Python `bool`."""
    from aiida.orm import Bool

    if isinstance(value, Bool):
        value = value.value
    if type(value) is not bool:
        msg = f'inline boolean operations need `bool`, not `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    return value


def _unwrap_comparison_operand(value: t.Any) -> int | float | bool:
    """Unwrap one comparison operand, keeping `bool` apart from numbers."""
    from aiida.orm import Bool, Float, Int

    if isinstance(value, (Int, Float)):
        value = value.value
    elif isinstance(value, Bool):
        value = value.value
    if type(value) is bool:
        return value
    if type(value) is int:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            msg = 'inline comparisons need finite numbers; compute non-finite values in a task instead.'
            raise GraphRuntimeError(msg)
        return value
    if value is None:
        msg = 'use `is None` or `is not None` to test for `None`, not `==` or `!=`.'
        raise GraphRuntimeError(msg)
    msg = f'inline comparisons need `int`, `float`, or `bool`, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _unwrap_list(value: t.Any) -> list[t.Any]:
    """Return a stored list binding as a plain Python list."""
    from aiida.orm.nodes.data.container import DataList
    from aiida.orm.nodes.data.list import List

    if isinstance(value, DataList):
        return list(value)
    if isinstance(value, List):
        return value.get_list()
    if type(value) is list:
        return value
    msg = f'inline comprehensions need a `list`, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _unwrap_index_key(value: t.Any) -> str:
    """Return a stored key binding as a plain `str`."""
    from aiida.orm import Str

    if isinstance(value, Str):
        value = value.value
    if type(value) is not str:
        msg = f'indexing a dict needs a `str` key, not `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    return value


def _index_mapping(target: t.Any, key: t.Any) -> t.Any:
    """Select one entry from a dict-like binding, with missing keys rejected."""
    from aiida.orm.nodes.data.container import DataDict
    from aiida.orm.nodes.data.dict import Dict as OrmDict

    if type(key) is not str:
        msg = f'indexing a dict needs a `str` key, not `{type(key).__name__}`.'
        raise GraphRuntimeError(msg)
    if isinstance(target, DataDict):
        try:
            return target[key]
        except KeyError:
            msg = f'indexing is missing key `{key}`.'
            raise GraphRuntimeError(msg) from None
    if isinstance(target, OrmDict):
        mapping = target.get_dict()
        try:
            return mapping[key]
        except KeyError:
            msg = f'indexing is missing key `{key}`.'
            raise GraphRuntimeError(msg) from None
    if type(target) is dict:
        try:
            return target[key]
        except KeyError:
            msg = f'indexing is missing key `{key}`.'
            raise GraphRuntimeError(msg) from None
    msg = f'indexing reads `list` and `dict` collections, not `{type(target).__name__}`.'
    raise GraphRuntimeError(msg)


def _slice_bound(value: t.Any) -> int | None:
    """Return one optional slice bound as a plain `int`, with `None` meaning omitted."""
    if value is None:
        return None
    from aiida.orm import Int

    if isinstance(value, Int):
        value = value.value
    if type(value) is bool or type(value) is not int:
        msg = f'slicing needs optional `int` bounds and step, not `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    return value


def _evaluate_slice(target: t.Any, lower: t.Any, upper: t.Any, step: t.Any) -> t.Any:
    """Slice one list-like binding or string, preserving members for lists."""
    from aiida.orm import Str
    from aiida.orm.nodes.data.container import DataList
    from aiida.orm.nodes.data.list import List

    lower, upper, step = _slice_bound(lower), _slice_bound(upper), _slice_bound(step)
    if type(target) is str:
        return target[lower:upper:step]
    if isinstance(target, Str):
        return target.value[lower:upper:step]
    if isinstance(target, DataList):
        return list(target)[lower:upper:step]
    if isinstance(target, List):
        return target.get_list()[lower:upper:step]
    if type(target) is list:
        return target[lower:upper:step]
    msg = f'slicing reads `list` and `str` collections, not `{type(target).__name__}`.'
    raise GraphRuntimeError(msg)


def _unwrap_scalar_value(value: t.Any) -> t.Any:
    """Unwrap one scalar node `.value` to its plain finite value."""
    from aiida.orm import Bool, Float, Int, Str

    if isinstance(value, (Int, Float)):
        value = value.value
    elif isinstance(value, Bool):
        value = value.value
    elif isinstance(value, Str):
        value = value.value
    if type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            msg = 'inline `.value` needs finite numbers; compute non-finite values in a task instead.'
            raise GraphRuntimeError(msg)
        return value
    msg = f'`.value` reads scalar nodes, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _unwrap_index_position(value: t.Any) -> int:
    """Return a stored index binding as a plain `int`, rejecting `bool` and `float`."""
    from aiida.orm import Int

    if isinstance(value, Int):
        value = value.value
    if type(value) is bool or type(value) is not int:
        msg = f'indexing a list needs an `int` index, not `{type(value).__name__}`.'
        raise GraphRuntimeError(msg)
    return value


def _index_list(target: t.Any, position: t.Any) -> t.Any:
    """Index one list-like binding by integer, with negatives and bounds checked."""
    from aiida.orm.nodes.data.container import DataList
    from aiida.orm.nodes.data.list import List

    if type(position) is bool or type(position) is not int:
        msg = f'indexing a list needs an `int` index, not `{type(position).__name__}`.'
        raise GraphRuntimeError(msg)
    if isinstance(target, DataList):
        members = list(target)
        try:
            return members[position]
        except IndexError:
            msg = f'indexing is out of range for index `{position}`.'
            raise GraphRuntimeError(msg) from None
    if isinstance(target, List):
        members = target.get_list()
        try:
            return members[position]
        except IndexError:
            msg = f'indexing is out of range for index `{position}`.'
            raise GraphRuntimeError(msg) from None
    if type(target) is list:
        try:
            return target[position]
        except IndexError:
            msg = f'indexing is out of range for index `{position}`.'
            raise GraphRuntimeError(msg) from None
    msg = f'indexing reads `list` collections, not `{type(target).__name__}`.'
    raise GraphRuntimeError(msg)


def evaluate_expression(expression: Expression, scope: Mapping[str, t.Any]) -> t.Any:
    """Evaluate an expression against already-bound step inputs."""
    import operator as _operator

    if isinstance(expression, Literal):
        return json_default(expression.value)
    if isinstance(expression, Reference):
        try:
            return _at(scope, expression.path)
        except KeyError:
            # An absent optional input simply binds nothing, so the reference reads as absent.
            return None
    if isinstance(expression, Index):
        target = evaluate_expression(expression.target, scope)
        raw_index = evaluate_expression(expression.index, scope)
        from aiida.orm import Int as _Int
        from aiida.orm import Str as _Str

        if isinstance(raw_index, _Int) or type(raw_index) is int:
            return _index_list(target, _unwrap_index_position(raw_index))
        if isinstance(raw_index, _Str) or type(raw_index) is str:
            return _index_mapping(target, _unwrap_index_key(raw_index))
        msg = f'indexing needs an `int` index or a `str` key, not `{type(raw_index).__name__}`.'
        raise GraphRuntimeError(msg)
    if isinstance(expression, Slice):
        return _evaluate_slice(
            evaluate_expression(expression.target, scope),
            evaluate_expression(expression.lower, scope),
            evaluate_expression(expression.upper, scope),
            evaluate_expression(expression.step, scope),
        )
    if isinstance(expression, Attribute):
        if expression.attr != 'value':
            msg = f'attribute reads expose `.value` only, not `{expression.attr}`.'
            raise GraphRuntimeError(msg)
        return _unwrap_scalar_value(evaluate_expression(expression.target, scope))
    if isinstance(expression, UnaryOperation):
        if expression.op == 'not':
            return not _unwrap_bool(evaluate_expression(expression.operand, scope))
        operand = _unwrap_number(evaluate_expression(expression.operand, scope))
        return _check_finite(-operand if expression.op == 'neg' else +operand)
    if isinstance(expression, IsMember):
        from aiida.common.loaders import get_object_loader
        from aiida.orm import EnumData, from_aiida_type

        value = evaluate_expression(expression.operand, scope)
        if value is None:
            matched = False
        else:
            expected = get_object_loader().load_object(expression.enum_id).__members__[expression.member]
            actual = from_aiida_type(value) if isinstance(value, EnumData) else value
            matched = actual is expected
        return matched if expression.op == 'is_member' else not matched
    if isinstance(expression, IsNone):
        value = evaluate_expression(expression.operand, scope)
        # An absent optional input reads as `None`, so presence tests see it as absent.
        # EnumData and other nodes are never `None`; only a real `None` counts as absent.
        is_none = value is None
        return is_none if expression.op == 'is_none' else not is_none
    if isinstance(expression, Comparison):
        left = _unwrap_comparison_operand(evaluate_expression(expression.left, scope))
        right = _unwrap_comparison_operand(evaluate_expression(expression.right, scope))
        if expression.op in ('eq', 'ne'):
            if (type(left) is bool) != (type(right) is bool):
                msg = 'inline `==` and `!=` compare numbers with numbers or `bool` with `bool`.'
                raise GraphRuntimeError(msg)
            return bool((left == right) if expression.op == 'eq' else (left != right))
        if type(left) is bool or type(right) is bool:
            msg = '`bool` values do not support inline ordering; put this calculation in a task instead.'
            raise GraphRuntimeError(msg)
        assert type(left) in (int, float) and type(right) in (int, float)
        comparator = {
            'lt': _operator.lt,
            'le': _operator.le,
            'gt': _operator.gt,
            'ge': _operator.ge,
        }[expression.op]
        return bool(comparator(left, right))
    if isinstance(expression, BinaryOperation):
        if expression.op == 'add':
            raw_left, raw_right = (
                evaluate_expression(expression.left, scope),
                evaluate_expression(expression.right, scope),
            )
            if _as_plain_str(raw_left) is not None and _as_plain_str(raw_right) is not None:
                return t.cast(str, _as_plain_str(raw_left)) + t.cast(str, _as_plain_str(raw_right))
            left, left_bool = _unwrap_add_operand(raw_left)
            right, right_bool = _unwrap_add_operand(raw_right)
            if (left_bool or right_bool) and (isinstance(left, float) or isinstance(right, float)):
                msg = 'inline `+` mixes `bool` only with `int`, not `float`.'
                raise GraphRuntimeError(msg)
            try:
                return _check_finite(left + right)
            except (ZeroDivisionError, OverflowError) as exception:
                msg = f'inline arithmetic failed: {exception}; put this calculation in a task instead.'
                raise GraphRuntimeError(msg) from exception
        left = _unwrap_number(evaluate_expression(expression.left, scope))
        right = _unwrap_number(evaluate_expression(expression.right, scope))
        try:
            if expression.op == 'sub':
                return _check_finite(left - right)
            if expression.op == 'mul':
                return _check_finite(left * right)
            if expression.op == 'floordiv':
                return _check_finite(left // right)
            if expression.op == 'truediv':
                return _check_finite(left / right)
            return _check_finite(left % right)
        except (ZeroDivisionError, OverflowError) as exception:
            msg = f'inline arithmetic failed: {exception}; put this calculation in a task instead.'
            raise GraphRuntimeError(msg) from exception
    if isinstance(expression, ListComprehension):
        items = _unwrap_list(evaluate_expression(expression.source, scope))
        local = dict(scope)
        result = []
        for index, item in enumerate(items):
            from aiida.orm import Float as _CompFloat
            from aiida.orm import Int as _CompInt

            plain = item.value if isinstance(item, (_CompInt, _CompFloat)) else item
            if type(plain) is not expression.source_kind or (isinstance(plain, float) and not math.isfinite(plain)):
                kind = expression.source_kind.__name__
                msg = f'inline comprehension item {index} must be a finite `{kind}`.'
                raise GraphRuntimeError(msg)
            local[expression.item] = item
            kept = True
            for condition in expression.filters:
                verdict = evaluate_expression(condition, local)
                from aiida.orm import Bool as _FilterBool

                if isinstance(verdict, _FilterBool):
                    verdict = verdict.value
                if type(verdict) is not bool:
                    msg = 'comprehension filters keep true/false values.'
                    raise GraphRuntimeError(msg)
                if not verdict:
                    kept = False
                    break
            if kept:
                result.append(evaluate_expression(expression.element, local))
        return result
    if isinstance(expression, DictComprehension):
        raw = evaluate_expression(expression.source, scope)
        from aiida.orm.nodes.data.container import DataDict
        from aiida.orm.nodes.data.dict import Dict as OrmDict

        if isinstance(raw, DataDict):
            mapping = {key: raw[key] for key in raw}
        elif isinstance(raw, OrmDict):
            mapping = dict(raw.get_dict())
        elif type(raw) is dict:
            mapping = dict(raw)
        else:
            msg = f'inline dict comprehensions need a `dict`, not `{type(raw).__name__}`.'
            raise GraphRuntimeError(msg)
        local = dict(scope)
        result: dict[str, t.Any] = {}
        for map_key, map_value in mapping.items():
            if type(map_key) is not str:
                msg = 'inline dict comprehension keys must be `str`.'
                raise GraphRuntimeError(msg)
            from aiida.orm import Float as _MapFloat
            from aiida.orm import Int as _MapInt

            plain_value = map_value.value if isinstance(map_value, (_MapInt, _MapFloat)) else map_value
            if type(plain_value) is not expression.source_kind or (
                isinstance(plain_value, float) and not math.isfinite(plain_value)
            ):
                kind = expression.source_kind.__name__
                msg = f'inline comprehension item `{map_key}` must be a finite `{kind}`.'
                raise GraphRuntimeError(msg)
            local[expression.key_item] = map_key
            local[expression.value_item] = map_value
            kept = True
            for condition in expression.filters:
                verdict = evaluate_expression(condition, local)
                from aiida.orm import Bool as _FilterBool

                if isinstance(verdict, _FilterBool):
                    verdict = verdict.value
                if type(verdict) is not bool:
                    msg = 'comprehension filters keep true/false values.'
                    raise GraphRuntimeError(msg)
                if not verdict:
                    kept = False
                    break
            if not kept:
                continue
            evaluated_key = evaluate_expression(expression.key, local)
            if type(evaluated_key) is not str:
                msg = 'dict comprehensions key on strings.'
                raise GraphRuntimeError(msg)
            result[evaluated_key] = evaluate_expression(expression.value, local)
        return result
    if isinstance(expression, BuiltinCall):
        return _evaluate_builtin(expression, scope)
    if isinstance(expression, FormattedString):
        return _evaluate_formatted(expression, scope)
    assert_never(expression)


def _check_int_spec(spec: str) -> None:
    """Reject an integer format spec outside the explicit allowlist."""
    import re as _re

    if spec == '' or _re.fullmatch(r'0?\d*d', spec):
        return
    msg = f'unsupported integer format specifier `{spec}`; use ``, `d`, or a width like `04d` instead.'
    raise GraphRuntimeError(msg)


def _check_float_spec(spec: str) -> None:
    """Reject a float format spec outside the explicit allowlist."""
    import re as _re

    if spec in ('', 'f', 'e') or _re.fullmatch(r'\.\d+[fe]', spec):
        return
    msg = f'unsupported float format specifier `{spec}`; use ``, `f`, or a precision like `.2f` instead.'
    raise GraphRuntimeError(msg)


def _check_str_spec(spec: str) -> None:
    """Reject a string format spec outside the explicit allowlist."""
    if spec in ('', 's'):
        return
    msg = f'unsupported string format specifier `{spec}`; use `` or `s` instead.'
    raise GraphRuntimeError(msg)


def _check_bool_spec(spec: str) -> None:
    """Reject a boolean format spec outside the explicit allowlist."""
    if spec in ('', 's'):
        return
    msg = f'unsupported boolean format specifier `{spec}`; use `` or `s` instead.'
    raise GraphRuntimeError(msg)


_BYTES_ENCODINGS: t.Final = frozenset({'utf-8', 'utf8', 'ascii'})
"""Allowlisted encodings for the inline `bytes()` constructor."""


def _unwrap_abs_int(value: t.Any) -> int:
    """Return a stored integer binding for `abs`, rejecting `bool` and `float`."""
    from aiida.orm import Int

    if isinstance(value, Int):
        value = value.value
    if type(value) is bool:
        msg = '`abs()` reads `int`, not `bool`; put this calculation in a task instead.'
        raise GraphRuntimeError(msg)
    if type(value) is not int:
        msg = f'`abs()` reads `int`, not `{type(value).__name__}`; put this calculation in a task instead.'
        raise GraphRuntimeError(msg)
    return abs(value)


def _unwrap_len_list(value: t.Any) -> list[t.Any]:
    """Return a stored list binding for `len`, without checking element types."""
    from aiida.orm.nodes.data.container import DataList
    from aiida.orm.nodes.data.list import List

    if isinstance(value, DataList):
        return list(value)
    if isinstance(value, List):
        return value.get_list()
    if type(value) is list:
        return value
    msg = f'`len()` reads `str` or `list`, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _format_scalar(value: t.Any, spec: str) -> str:
    """Format one exact scalar with an allowlisted spec, without user `__format__` dispatch."""
    from aiida.orm import Bool, Float, Int, Str

    if isinstance(value, (Int, Float)):
        value = value.value
    elif isinstance(value, Bool):
        value = value.value
    elif isinstance(value, Str):
        value = value.value
    if type(value) is bool:
        _check_bool_spec(spec)
        return str.format('{:s}' if spec == 's' else '{}', value)
    if type(value) is int:
        _check_int_spec(spec)
        return format(value, spec)
    if type(value) is float:
        if not math.isfinite(value):
            msg = 'inline f-strings need finite numbers; compute non-finite values in a task instead.'
            raise GraphRuntimeError(msg)
        _check_float_spec(spec)
        return format(value, spec)
    if type(value) is str:
        _check_str_spec(spec)
        return value
    msg = f'inline f-strings format `int`, `float`, `str`, or `bool`, not `{type(value).__name__}`.'
    raise GraphRuntimeError(msg)


def _evaluate_formatted(expression: FormattedString, scope: Mapping[str, t.Any]) -> str:
    """Evaluate one scalar f-string by concatenating literal pieces and formatted fields."""
    pieces: list[str] = [expression.template[0]]
    for field, following in zip(expression.fields, expression.template[1:], strict=True):
        pieces.append(_format_scalar(evaluate_expression(field.value, scope), field.spec))
        pieces.append(following)
    return ''.join(pieces)


def _evaluate_builtin(expression: BuiltinCall, scope: Mapping[str, t.Any]) -> t.Any:
    """Evaluate one allowlisted builtin without dispatching on user classes."""
    if expression.func == 'lower':
        (operand,) = expression.args
        value = evaluate_expression(operand, scope)
        plain = _as_plain_str(value)
        if plain is None:
            name = type(value).__name__
            msg = f'`str.lower()` reads `str`, not `{name}`; put this calculation in a task instead.'
            raise GraphRuntimeError(msg)
        return str.lower(plain)
    if expression.func == 'startswith':
        obj_arg, prefix_arg = expression.args
        obj, prefix = evaluate_expression(obj_arg, scope), evaluate_expression(prefix_arg, scope)
        plain_obj, plain_prefix = _as_plain_str(obj), _as_plain_str(prefix)
        if plain_obj is None or plain_prefix is None:
            bad = obj if plain_obj is None else prefix
            name = type(bad).__name__
            msg = f'`str.startswith()` reads `str`, not `{name}`; put this calculation in a task instead.'
            raise GraphRuntimeError(msg)
        return str.startswith(plain_obj, plain_prefix)
    if expression.func == 'len':
        (operand,) = expression.args
        value = evaluate_expression(operand, scope)
        plain = _as_plain_str(value)
        if plain is not None:
            return len(plain)
        from aiida.orm.nodes.data.container import DataDict as _LenDataDict
        from aiida.orm.nodes.data.dict import Dict as _LenOrmDict

        if isinstance(value, _LenDataDict):
            return len(value)
        if isinstance(value, _LenOrmDict):
            return len(value.get_dict())
        if type(value) is dict:
            return len(value)
        items = _unwrap_len_list(value)
        return len(items)
    if expression.func == 'abs':
        (operand,) = expression.args
        return _unwrap_abs_int(evaluate_expression(operand, scope))
    if expression.func == 'bytes':
        raw_text, raw_encoding = (evaluate_expression(arg, scope) for arg in expression.args)
        plain_text, plain_encoding = _as_plain_str(raw_text), _as_plain_str(raw_encoding)
        if plain_text is None or plain_encoding is None:
            bad = raw_text if plain_text is None else raw_encoding
            name = type(bad).__name__
            msg = f'`bytes()` reads `str`, not `{name}`; put this calculation in a task instead.'
            raise GraphRuntimeError(msg)
        if plain_encoding not in _BYTES_ENCODINGS:
            msg = f'unsupported encoding `{plain_encoding}`; use one of {sorted(_BYTES_ENCODINGS)} instead.'
            raise GraphRuntimeError(msg)
        return plain_text.encode(plain_encoding)
    if expression.func == 'sum':
        raw_values = evaluate_expression(expression.args[0], scope)
        try:
            values = _unwrap_len_list(raw_values)
        except GraphRuntimeError:
            msg = f'`sum()` reads `list`, not `{type(raw_values).__name__}`.'
            raise GraphRuntimeError(msg) from None
        start = 0
        if len(expression.args) == 2:
            start = evaluate_expression(expression.args[1], scope)
            from aiida.orm import Float as _Float
            from aiida.orm import Int as _Int

            if isinstance(start, (_Int, _Float)):
                start = start.value
            if type(start) is bool or type(start) not in (int, float):
                msg = f'`sum()` start reads `int` or `float`, not `{type(start).__name__}`.'
                raise GraphRuntimeError(msg)
            if isinstance(start, float) and not math.isfinite(start):
                msg = 'inline `sum()` needs finite numbers; compute non-finite values in a task instead.'
                raise GraphRuntimeError(msg)
        from aiida.orm import Float as _SumFloat
        from aiida.orm import Int as _SumInt

        total: int | float = start
        for index, raw_element in enumerate(values):
            element = raw_element.value if isinstance(raw_element, (_SumInt, _SumFloat)) else raw_element
            if type(element) is bool or type(element) not in (int, float):
                msg = f'inline `sum()` item {index} must be a finite `int` or `float`.'
                raise GraphRuntimeError(msg)
            if isinstance(element, float) and not math.isfinite(element):
                msg = f'inline `sum()` item {index} must be a finite `int` or `float`.'
                raise GraphRuntimeError(msg)
            total = _check_finite(total + element)
        return total
    assert_never(expression.func)
