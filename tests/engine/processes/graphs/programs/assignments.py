###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Assignments declarations shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add, arithmetic_pair, subtract


@graph
def tuple_assignment(x: int, y: int) -> int:
    """Bind two names at once from multiple outputs, order-sensitively."""
    total, product = arithmetic_pair(x=x, y=y)
    return subtract(x=product, y=total)


@graph
def chained_assignment(value: int) -> int:
    """Assign two names in one statement to one call result."""
    first = second = add(x=value, y=1)
    return add(x=first, y=second)


# rejected at lowering: each name binds one result.
@graph
def reassigned_name(value: int) -> int:
    """Rebind a name; single-assignment keeps the graph well-defined, not just readable."""
    result = add(x=value, y=1)
    result = add(x=result, y=2)
    return result


# rejected at lowering: every name must bind before use.
@graph
def unbound(value: int) -> int:
    """Reference an unbound name; every name must bind first."""
    return add(x=value, y=missing)  # noqa: F821 - unbound names must fail at lowering


# rejected at lowering: bind a new name instead of mutating an existing value.
@graph
def attribute_assignment(value: int) -> int:
    """Try to mutate a bound value in place."""
    chosen = add(x=value, y=1)
    chosen.count = add(x=chosen, y=2)
    return chosen


# rejected at lowering: each name binds one result.
@graph
def augmented_assignment(value: int) -> int:
    """Update a name in place; single-assignment keeps the graph well-defined."""
    total = add(x=value, y=1)
    total += 1
    return total


# rejected at lowering: locals carry no contracts.
@graph
def annotated_assignment(value: int) -> int:
    """Annotate a local; locals carry no contracts in templates."""
    total: int = add(x=value, y=1)
    return total


# rejected at lowering: graph inputs are recorded once at launch and cannot be reassigned.
@graph
def input_reassignment(value: int) -> int:
    """Rebind a graph input; inputs are fixed at launch."""
    value = add(x=value, y=1)
    return value


@graph
def literal_binding(value: int) -> int:
    """Bind a finite scalar literal, then wire it into a task."""
    step = 1
    return add(x=value, y=step)


@graph
def nullable_literal(value: int) -> int:
    """Bind `None`, then branch on its presence."""
    nothing = None
    if nothing is None:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def literal_string(value: int) -> int:
    """Bind a string literal, then consume it inline."""
    greeting = 'hi'
    count = len(greeting)
    return add(x=value, y=count)


# rejected at lowering: literals are saved with the graph, which only holds finite values.
@graph
def nonfinite_literal_binding(value: int) -> int:
    """Bind a non-finite literal; inline numbers must be finite."""
    step = 1e999
    return add(x=value, y=step)


# rejected at lowering: graphs return existing nodes rather than creating data.
@graph
def literal_direct_return() -> int:
    """Return a bound literal; route computed values through a task instead."""
    step = 42
    return step
