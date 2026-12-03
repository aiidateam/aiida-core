###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source programs for typed collection expressions."""

import builtins

from aiida.engine import graph
from tests.engine.processes.graphs.programs.tasks import add

absolute = abs


@graph
def aggregate(values: list[int], mapping: dict[str, int], text: str) -> int:
    """Compose slicing, indexing and registered builtins."""
    return add(x=sum(values[1:]) + absolute(mapping['x']), y=builtins.len(text[::2]))


@graph
def displays(value: int) -> int:
    """Infer display types once and use them in later expressions."""
    mapping = {'x': value + 1}
    values = [mapping['x'], 3]
    return add(x=sum(values), y=len(mapping))


@graph
def encoded(text: str, encoding: str) -> int:
    """Pass the bytes result directly to a registered integer member."""
    return add(x=int.from_bytes(bytes(text, encoding)), y=0)


@graph
def reverse(values: list[int]) -> int:
    """Keep a native collection live past one consumer dispatch."""
    reverse_order = values[::-1]
    prefix = add(x=reverse_order[0], y=0)
    return add(x=prefix, y=reverse_order[1])


@graph
def untyped(values: list) -> int:
    """An unparameterized collection does not declare member types."""
    return add(x=values[0], y=0)


@graph
def wrong_index(values: list[int], key: str) -> int:
    """Check list indices before execution."""
    return add(x=values[key], y=0)


@graph
def bad_builtin(value: str) -> int:
    """The abs overload only admits integers."""
    return add(x=abs(value), y=0)


@graph
def shadowed_len(values: list[int], len: int) -> int:
    """A wire binding shadows the builtin."""
    return add(x=len(values), y=0)
