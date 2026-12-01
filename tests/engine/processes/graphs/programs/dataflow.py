###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Explicit parallel regions shared by the graph behavior suites."""

from aiida.engine import dataflow
from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add, is_positive, prepare


@graph
def staged(x: int, y: int) -> int:
    """Run two independent placements together between ordered stages."""
    first = prepare(value=x)
    with dataflow():
        left = add(x=x, y=1)
        right = add(x=x, y=2)
        total = add(x=left, y=right)
    return add(x=total, y=y, after=first)


@graph
def nested_region(x: int) -> int:
    """Nest one explicit region inside another; the inner span is subsumed."""
    with dataflow():
        left = add(x=x, y=1)
        with dataflow():
            right = add(x=x, y=2)
        total = add(x=left, y=right)
    return total


@graph
def branch_in_region(x: int, y: int, flag: bool) -> int:
    """Branch inside an explicit region; arms route through the same template."""
    with dataflow():
        left = add(x=x, y=1)
        if flag:
            out = add(x=left, y=y)
        else:
            out = add(x=left, y=2)
    return out


@graph
def block_in_loop(x: int, y: int) -> int:
    """Lower an explicit region on every loop pass."""
    total = x
    while is_positive(value=total):
        with dataflow():
            total = add(x=total, y=y)
    return total


@graph
def jump_in_region(x: int, y: int, limit: int) -> int:
    """Exit a loop from inside an explicit region."""
    total = x
    stepped = x
    while is_positive(value=total):
        with dataflow():
            stepped = add(x=total, y=y)
            if stepped > limit:
                break
            total = stepped
    return total


# rejected at lowering: regions declare steps, not results.
@graph
def return_in_block(x: int) -> int:
    """Return from inside a region; move the return outside instead."""
    with dataflow():
        left = add(x=x, y=1)
        return left
    return left


# rejected at lowering: a nested check cannot return through the region.
@graph
def nested_return_in_block(x: int, flag: bool) -> int:
    """Return from a branch inside a region; move the return outside instead."""
    with dataflow():
        left = add(x=x, y=1)
        if flag:
            return left
    return left


# rejected at lowering: regions bind nothing.
@graph
def region_as_target(x: int) -> int:
    """Bind a region with `as`; drop the `as` name instead."""
    with dataflow() as region:  # noqa: F841 - the `as` target is rejected
        left = add(x=x, y=1)
    return left


# rejected at lowering: regions take no arguments.
@graph
def region_with_arguments(x: int) -> int:
    """Pass arguments to a region; drop them instead."""
    with dataflow(x):
        left = add(x=x, y=1)
    return left


# rejected at lowering: only the intrinsic region marker lowers.
@graph
def foreign_block(x: int) -> int:
    """Open another context manager; only `with dataflow():` lowers."""
    with open('numbers.txt'):
        left = add(x=x, y=1)
    return left


# rejected at lowering: `dataflow` names the intrinsic, not a placement.
@graph
def shadowing_wire(x: int) -> int:
    """Assign to `dataflow`; pick another name instead."""
    dataflow = add(x=x, y=1)
    with dataflow():
        left = add(x=x, y=2)
    return left


# rejected at lowering: `dataflow` names the intrinsic, not an input.
@graph
def input_named_dataflow(dataflow: int, y: int) -> int:
    """Take a graph input named `dataflow`; rename the input instead."""
    return add(x=dataflow, y=y)


# rejected at lowering: a branch arm holds one statement, not a region.
@graph
def block_as_arm(x: int, y: int, flag: bool) -> int:
    """Open a region as a branch arm; use the region in straight-line code instead."""
    if flag:
        with dataflow():
            out = add(x=x, y=1)
    else:
        out = add(x=x, y=2)
    return out
