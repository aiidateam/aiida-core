###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Owned container declarations shared by the inline collection suite.

`DataList`/`DataDict` inputs carry owned members; inline forms read them
through the same static contracts as plain collections, unwrapping members
only where the operation needs plain values.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import Int
from aiida.orm.nodes.data.container import DataDict, DataList


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the container read as task provenance."""
    assert type(value) is int
    return value


@task
def sum_list(values: list[int]) -> int:
    """Sum plain integers, recording the container map as task provenance."""
    return sum(values)


@graph
def sized_owned(values: DataList[Int]) -> int:
    """Read `len()` of an owned list inline."""
    count = len(values)
    return echo_int(value=count)


@graph
def summed_owned(values: DataList[Int]) -> int:
    """Aggregate an owned list inline, unwrapping members for the sum."""
    return echo_int(value=sum(values))


@graph
def scaled_owned(values: DataList[Int], scale: int) -> int:
    """Map an owned list inline, unwrapping members for the consumer."""
    scaled = [item.value * scale for item in values]
    return sum_list(values=scaled)


@graph
def sized_mapping(values: DataDict[Int]) -> int:
    """Read `len()` of an owned mapping inline via its keys."""
    count = len(values)
    return echo_int(value=count)
