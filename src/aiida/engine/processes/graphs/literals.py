###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar literals used in lowered graph source and branch predicates."""

import base64
import math
import typing as t
from collections.abc import Mapping
from dataclasses import dataclass

from aiida.common.exceptions import GraphTypeCheckError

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


def dump_literal(literal: Literal) -> dict[str, object]:
    """Serialize a literal as plain JSON data."""
    if isinstance(literal.value, bytes):
        return {'kind': 'bytes', 'base64': base64.b64encode(literal.value).decode('ascii')}
    return {'kind': 'literal', 'value': literal.value}


def load_literal(data: object) -> Literal:
    """Load the scalar literal of a branch predicate."""
    if isinstance(data, Mapping) and data.get('kind') == 'literal' and 'value' in data:
        return Literal(value=data['value'])
    msg = 'a branch predicate must be an endpoint or a literal.'
    raise GraphTypeCheckError(msg)
