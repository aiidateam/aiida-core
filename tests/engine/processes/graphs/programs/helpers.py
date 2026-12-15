###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Block-compiled graphs calling `@task(helper=True)` functions as plain Python."""

import typing as t

from aiida.engine import graph, task

CALLS: list[str] = []

Number = t.TypeVar('Number', int, float)


@task(helper=True)
def double(value: int) -> int:
    """Return twice the value."""
    CALLS.append(f'double:{value}')
    return 2 * value


@task(helper=True)
def halve(value: int) -> int:
    """Return half the value, rounded down."""
    return value // 2


@task(helper=True)
def is_even(value: int) -> bool:
    """Return whether the value is even."""
    return value % 2 == 0


@task(helper=True)
def identity(value: Number) -> Number:
    """Return the value unchanged, keeping its plain type."""
    return value


@task
def add(x: int, y: int) -> int:
    """Return the sum of both values."""
    return x + y


@task
def double_task(value: int) -> int:
    """Return twice the value, as a function task."""
    return 2 * value


# Graph bodies carry no docstring: the block compiler would run it as a Python block.
@graph
def doubled(value: int) -> int:
    first: int = double(value=value)
    second: int = double(first)
    result = add(x=second, y=1)
    return result


@graph
def doubled_by_tasks(value: int) -> int:
    first = double_task(value=value)
    second = double_task(value=first)
    result = add(x=second, y=1)
    return result


@graph
def helper_in_argument(value: int) -> int:
    result = add(x=double(value=value), y=identity(1))
    return result


@graph
def doubled_after_task(value: int) -> int:
    first = add(x=value, y=1)
    second: int = double(value=first)
    result = add(x=second, y=1)
    return result


@graph
def halving(value: int) -> int:
    while value > 0:
        value = add(x=halve(value=value), y=0)
    return value


@graph
def branch_on_helper(value: int) -> int:
    if is_even(value=value):
        result = add(x=value, y=1)
    else:
        result = add(x=value, y=10)
    return result


@graph
def returns_helper_result(value: int) -> int:
    first = add(x=value, y=1)
    result: int = double(value=first)
    return result
