###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Expressions declarations shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add, generic_add


@graph
def arithmetic_expression(value: int = 4) -> int:
    """Compute a task argument with an expression."""
    return add(x=value + 1, y=2)


@graph
def mixed_expression(value: int) -> int:
    """Compose nested Python operations with declared task calls in both directions."""
    computed = 1 + 3 * add(x=value, y=2)
    return add(x=computed - 2, y=add(x=1, y=2))


@graph
def repeated_expression_input(value: int) -> int:
    """Read the same graph input on either side of a nested task call."""
    return add(x=value + add(x=value, y=1) * value, y=0)


@graph
def generic_expression(value: int) -> int:
    """Solve the generic return type from an argument containing a placement."""
    return generic_add(a=1 + add(x=value, y=2), b=2)


@graph
def plain_output(value: int) -> int:
    """Reject a graph output that would require a new provenance node."""
    return value + 1


@graph
def invalid_operand(value: str) -> int:
    """Reject unsupported operands during lowering, not after dispatch."""
    return add(x=value + 1, y=2)


# rejected at lowering: formatting has no expression operation yet.
@graph
def fstring_argument(value: int) -> int:
    """Format a string in a graph expression."""
    return add(x=value, y=f'{value}')


# rejected at lowering: literals must be finite JSON.
@graph
def nonfinite_literal(value: int) -> int:
    """Numeric literals in graph expressions must be finite; compute non-finite values in tasks instead."""
    return add(x=1e999, y=value)


@graph
def expression_result_attribute(value: int) -> int:
    return add(x=(value + 1).result, y=0)
