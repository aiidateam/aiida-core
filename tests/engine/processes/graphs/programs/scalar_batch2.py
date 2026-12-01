###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar batch 2 declarations: mixed `bool + int`, strings, builtins, and `bytes`.

Each graph computes one inline value and passes it to an explicit task argument.
Graphs never return computed values directly: only task outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs.scalar_batch2_tasks import echo_float


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the inline value as task provenance."""
    return value


@graph
def bool_add_left(flag: bool, x: int) -> int:
    """Inline `bool + int` in either order, counting `True` as `1`."""
    return echo_int(value=flag + x)


@graph
def bool_add_right(x: int, flag: bool) -> int:
    """Inline `int + bool` with the flag on the right."""
    total = x + flag
    return echo_int(value=total)


@graph
def bool_add_both(first: bool, second: bool) -> int:
    """Inline `bool + bool` counting each `True` as `1`."""
    return echo_int(value=first + second)


@graph
def bool_add_literal(flag: bool) -> int:
    """Inline `True + x` with a boolean literal."""
    return echo_int(value=True + flag)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_bool_float(flag: bool, x: float) -> float:
    """`bool` mixes only with `int`, not `float`."""
    return echo_float(value=flag + x)  # type: ignore[operator]


@graph
def reject_bool_sub(flag: bool, x: int) -> int:
    """Only addition mixes `bool` with numbers."""
    return echo_int(value=flag - x)  # type: ignore[operator]
