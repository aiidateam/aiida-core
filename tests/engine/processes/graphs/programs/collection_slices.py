###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Slice declarations shared by the inline collection suite.

Each graph slices a typed list (keeping its member contract) or a string
inline and passes the result to an explicit task argument. Graphs never return
computed values directly: only task outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def sum_list(values: list[int]) -> int:
    """Sum a sliced list, recording the slice as task provenance."""
    assert type(values) is list
    return sum(values)


@task
def echo_str(value: str) -> str:
    """Return a sliced string, recording the slice as task provenance."""
    assert type(value) is str
    return value


@graph
def head_slice(values: list[int]) -> int:
    """Slice the first two elements inline."""
    head = values[0:2]
    return sum_list(values=head)


@graph
def str_slice(name: str) -> str:
    """Slice a string inline with explicit bounds."""
    part = name[0:5]
    return echo_str(value=part)


@graph
def str_step(name: str) -> str:
    """Slice a string inline with a step."""
    part = name[::2]
    return echo_str(value=part)


@graph
def bounded_by_wires(values: list[int], lower: int, upper: int) -> int:
    """Slice a list inline with `int` wire bounds."""
    window = values[lower:upper]
    return sum_list(values=window)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_untyped(values: list) -> int:  # type: ignore[type-arg]
    """Slicing a list needs a declared member type."""
    head = values[0:2]
    return sum_list(values=head)


@graph
def reject_float_bound(values: list[int], bound: float) -> int:
    """Slicing needs optional `int` bounds and step."""
    head = values[0:bound]  # type: ignore[index]
    return sum_list(values=head)
