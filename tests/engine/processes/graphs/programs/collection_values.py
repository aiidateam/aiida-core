###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Safe `.value` reads in collections shared by the inline suite.

`.value` unwraps one scalar node to its plain value; nothing else reads
through. Each read lowers to one expression step and only the consuming task
dispatches.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import Int
from aiida.orm.nodes.data.container import DataDict, DataList


@task
def sum_list(values: list[int]) -> int:
    """Sum unwrapped integers, recording the reads as task provenance."""
    assert type(values) is list
    assert all(type(item) is int for item in values)
    return sum(values)


@task
def sum_mapping(values: dict[str, int]) -> int:
    """Sum unwrapped mapping values, recording the reads as task provenance."""
    assert type(values) is dict
    return sum(values.values())


@task
def echo_int(value: int) -> int:
    """Return one unwrapped integer, recording the read as task provenance."""
    assert type(value) is int
    return value


@graph
def bumped_owned(values: DataList[Int]) -> int:
    """Unwrap owned members inline, collecting plain integers for the consumer."""
    bumped = [item.value + 1 for item in values]
    return sum_list(values=bumped)


@graph
def doubled_owned_mapping(values: DataDict[Int]) -> int:
    """Unwrap owned mapping values inline, keeping every key."""
    doubled = {key: value.value * 2 for key, value in values.items()}
    return sum_mapping(values=doubled)


@graph
def first_owned_value(values: DataList[Int]) -> int:
    """Select the first owned member inline, then read its value."""
    first = values[0].value
    return echo_int(value=first)


@graph
def wire_value(value: Int) -> int:
    """Unwrap one scalar wire inline."""
    unwrapped = value.value
    return echo_int(value=unwrapped)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_private(values: DataList[Int]) -> int:
    """Attribute reads expose `.value` only, not underscore names."""
    names = [item._hidden for item in values]  # type: ignore[attr-defined]
    return sum_list(values=names)


@graph
def reject_method(values: list[int]) -> int:
    """Methods never run inline; compute call results in a task instead."""
    widths = [item.bit_length() for item in values]  # type: ignore[attr-defined]
    return sum_list(values=widths)
