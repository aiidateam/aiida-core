###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Block-compiled loop and branch programs exercising checkpoint storage."""

from aiida.engine import graph, task


@task
def decrement(value: int) -> int:
    """Subtract one."""
    return value - 1


@task
def is_positive(value: int) -> bool:
    """Decide whether a value is positive."""
    return value > 0


@task
def add(x: int, y: int) -> int:
    """Add two integers."""
    return x + y


# Graph bodies carry no docstring: the block compiler would run it as a Python block.
@graph
def countdown(value: int, condition: bool) -> int:
    while condition:
        value = decrement(value=value)
        condition = is_positive(value=value)
    return value


@graph
def countdown_then_add(value: int, condition: bool) -> int:
    while condition:
        value = decrement(value=value)
        condition = is_positive(value=value)
    result = add(x=value, y=1)
    return result


@graph
def predicated(value: int) -> int:
    running = is_positive(value=value)
    while running:
        value = decrement(value=value)
        running = is_positive(value=value)
    return value


@graph
def plain_state(remaining: int, running: bool) -> int:
    while running:
        remaining = remaining - 1
        running = is_positive(value=remaining)
    result = add(x=remaining, y=0)
    return result


@graph
def plain_state_reread(remaining: int, running: bool) -> int:
    while running:
        remaining = remaining - 2
        running = is_positive(value=remaining)
    total = add(x=remaining, y=10)
    result = add(x=total, y=remaining)
    return result


@graph
def external_choice(value: int, condition: bool) -> int:
    if condition:
        selected = add(x=value, y=1)
    else:
        selected = add(x=value, y=2)
    return selected


@graph
def two_statement_arms(value: int, refine: bool) -> int:
    if refine:
        coarse = add(x=value, y=1)
        total = add(x=coarse, y=10)
    else:
        total = add(x=value, y=2)
    return total
