###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Pure inline expressions evaluated by the graph scheduler."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping
from dataclasses import dataclass

from typing_extensions import assert_never

from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.processes.graphs.inputs import _at
from aiida.engine.processes.graphs.shapes import json_default

__all__ = (
    'Expression',
    'Literal',
    'Reference',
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


Expression: t.TypeAlias = 'Literal | Reference'
"""A serializable inline expression: a literal value or an input alias."""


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
    msg = f'unsupported expression kind `{kind}`.'
    raise GraphTypeCheckError(msg)


def evaluate_expression(expression: Expression, scope: Mapping[str, t.Any]) -> t.Any:
    """Evaluate an expression against already-bound step inputs."""
    if isinstance(expression, Literal):
        return json_default(expression.value)
    if isinstance(expression, Reference):
        try:
            return _at(scope, expression.path)
        except KeyError:
            # An absent optional input simply binds nothing, so the reference reads as absent.
            return None
    assert_never(expression)
