###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Inline arithmetic declarations shared by the expression behavior suite.

Each graph computes numbers inline and passes the result to an explicit task argument.
Graphs never return computed values directly: only task outputs carry provenance.
"""

import typing as t

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import Float, Int
from tests.engine.processes.graphs.programs.tasks import add


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the inline value as task provenance."""
    return value


@task
def echo_float(value: float) -> float:
    """Return one float, recording the inline value as task provenance."""
    return value


@graph
def scaled_sum(x: int, y: int) -> int:
    """End-to-end inline arithmetic passed to an explicit task argument."""
    total = x + y * 2
    return add(x=total, y=1)


@graph
def add_op(x: int, y: int) -> int:
    """Inline `+` passed to an explicit task."""
    return add(x=x + y, y=0)


@graph
def sub_op(x: int, y: int) -> int:
    """Inline `-` passed to an explicit task."""
    return add(x=x - y, y=0)


@graph
def mul_op(x: int, y: int) -> int:
    """Inline `*` passed to an explicit task."""
    return add(x=x * y, y=0)


@graph
def floordiv_op(x: int, y: int) -> int:
    """Inline `//` passed to an explicit task."""
    return add(x=x // y, y=0)


@graph
def mod_op(x: int, y: int) -> int:
    """Inline `%` passed to an explicit task."""
    return add(x=x % y, y=0)


@graph
def neg_op(x: int) -> int:
    """Inline unary `-` passed to an explicit task."""
    negated = -x
    return add(x=negated, y=0)


@graph
def pos_op(x: int) -> int:
    """Inline unary `+` passed to an explicit task."""
    return add(x=+x, y=0)


@graph
def nested_mixed(x: int, y: int, z: float) -> float:
    """Nested `(x + y) * z` promoting to `float` for an explicit task."""
    total = (x + y) * z
    return echo_float(value=total)


@graph
def orm_mixed(x: Int, y: Float) -> float:
    """Mixed `Int`/`Float` operands promoting to `float` for an explicit task."""
    total = x + y
    return echo_float(value=total)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_bool(flag: bool) -> int:
    """Booleans support only `+` with `int`; other operators stay in tasks."""
    return add(x=flag - 1, y=0)


@graph
def reject_str(name: str) -> int:
    """Strings do not support inline arithmetic."""
    return add(x=name + 1, y=0)


@graph
def reject_nullable(value: int | None) -> int:
    """Nullable inputs may be absent, so arithmetic cannot use them."""
    return add(x=value + 1, y=0)


@graph
def reject_unknown(value: t.Any) -> int:
    """Unknown types cannot select a numeric promotion."""
    return add(x=value + 1, y=0)


@graph
def reject_mixed_types(x: int, name: str) -> int:
    """Incompatible operand types cannot promote."""
    return add(x=x + name, y=0)


@graph
def reject_div(x: int) -> int:
    """True division promotes to `float`, which cannot feed an `int` port."""
    return add(x=x / 2, y=0)


@graph
def reject_pow(x: int) -> int:
    """Powers stay in tasks."""
    return add(x=x**2, y=0)


@graph
def reject_nested_call(x: int) -> int:
    """Calls hide a call site, so they cannot nest inside arithmetic."""
    return add(x=add(x=x, y=1) + 2, y=0)


@graph
def reject_direct(x: int) -> int:
    """Computed values are not stored nodes, so graphs cannot return them directly."""
    return x + 1


@graph
def reject_passthrough(x: int) -> int:
    """Computed values cannot return through an alias either."""
    y = x + 1
    return y


@task
def sum_list(values: list[int]) -> int:
    """Return the sum of a list, recording mapped inline values as task provenance."""
    return sum(values)


@graph
def mapped_sum(values: list[int]) -> int:
    """End-to-end inline map passed to an explicit task argument."""
    mapped = [value * 2 for value in values]
    return sum_list(values=mapped)


@graph
def chained_map(values: list[int]) -> int:
    """A map over an earlier map, preserving the element type inline."""
    first = [value + 1 for value in values]
    second = [item * 2 for item in first]
    return sum_list(values=second)


@graph
def shadowed_map(values: list[int], value: int, scale: int) -> int:
    """A loop variable shadowing an outer wire maps the list, capturing outer scale."""
    mapped = [value * scale for value in values]
    return sum_list(values=mapped)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_filter(values: list[int]) -> int:
    """Comprehension filters compare the bound element once; combine checks in a task instead."""
    mapped = [value * 2 for value in values if value > 0 and value < 10]
    return sum_list(values=mapped)


@graph
def reject_tuple_target(values: list[int]) -> int:
    """Only a simple name takes each element."""
    mapped = [pair + 1 for pair, other in values]
    return sum_list(values=mapped)


@graph
def reject_call_source(values: list[int]) -> int:
    """Calls hide a call site; put the collection on its own line first."""
    mapped = [value * 2 for value in list(values)]
    return sum_list(values=mapped)


@graph
def reject_nested(values: list[int]) -> int:
    """Only one `for` clause runs inline."""
    mapped = [value * 2 for value in values for value in values]
    return sum_list(values=mapped)


@graph
def reject_bare_list(values: list) -> int:
    """Comprehensions need a statically typed `list[T]` source."""
    mapped = [value * 2 for value in values]
    return sum_list(values=mapped)


@graph
def reject_subgraph_input(x: int) -> int:
    """An inline result cannot be turned into a graph input."""
    return add_op(x + 1, 2)


@graph
def reject_direct_map(values: list[int]) -> list[int]:
    """Computed values are not stored nodes, so graphs cannot return them directly."""
    return [value * 2 for value in values]
