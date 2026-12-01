###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""List indexing declarations shared by the inline collection suite.

Each graph selects typed list elements inline and passes them to an explicit
task argument. Graphs never return computed values directly: only task outputs
carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the indexed value as task provenance."""
    return value


@task
def total(x: int, y: int) -> int:
    """Combine two indexed integers, recording both as task provenance."""
    return x + y


@graph
def head_plus_last(values: list[int]) -> int:
    """Index both ends inline, including the negative position."""
    first = values[0]
    last = values[-1]
    return total(x=first, y=last)


@graph
def indexed_by_wire(values: list[int], pos: int) -> int:
    """Index through a runtime `int` wire."""
    picked = values[pos]
    return echo_int(value=picked)


@graph
def indexed_negative(values: list[int]) -> int:
    """Index the last element with a negative literal."""
    return echo_int(value=values[-1])


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_untyped(values: list) -> int:  # type: ignore[type-arg]
    """Indexing needs a declared member type."""
    return echo_int(value=values[0])


@graph
def reject_str_index(values: list[int], key: str) -> int:
    """Indexing a list needs an `int` index."""
    return echo_int(value=values[key])  # type: ignore[index]
