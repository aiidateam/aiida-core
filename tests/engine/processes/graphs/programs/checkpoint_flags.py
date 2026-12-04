###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Checkpoint-flag declarations shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def flagged_add(x: int, y: int) -> int:
    """A synchronous task persisting progress at its boundary by default."""
    return x + y


@task(checkpoint=False)
def unflagged_add(x: int, y: int) -> int:
    """A synchronous task opting out of its persistence boundary."""
    return x + y


@graph
def flagged_chain(x: int, y: int) -> int:
    """Chain two default tasks; each call site gains a boundary."""
    first = flagged_add(x=x, y=y)
    return flagged_add(x=first, y=y)


@graph
def unflagged_chain(x: int, y: int) -> int:
    """Chain two opted-out tasks; no boundary is emitted."""
    first = unflagged_add(x=x, y=y)
    return unflagged_add(x=first, y=y)


@graph(checkpoint=False)
def unflagged_inner(x: int, y: int) -> int:
    """A nested graph opting out of its call-site boundary."""
    return flagged_add(x=x, y=y)


@graph
def nested_unflagged(x: int, y: int) -> int:
    """Call an opted-out graph; no boundary follows the subgraph."""
    inner = unflagged_inner(x=x, y=y)
    return flagged_add(x=inner, y=y)


# rejected at lowering: bare `checkpoint()` is not a task or graph call.
@graph
def bare_intrinsic(x: int) -> int:
    """A bare `checkpoint()` line is rejected, as before the intrinsic."""
    checkpoint()  # noqa: F821 - the bare name is rejected
    return flagged_add(x=x, y=1)
