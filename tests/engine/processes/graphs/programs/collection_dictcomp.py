###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Dict comprehension declarations shared by the inline collection suite.

Each graph rebuilds a typed mapping inline through `mapping.items()` and
passes it to an explicit task argument. Graphs never return computed values
directly: only task outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def sum_mapping(values: dict[str, int]) -> int:
    """Sum a rebuilt mapping, recording the rebuild as task provenance."""
    assert type(values) is dict
    return sum(values.values())


@graph
def doubled_mapping(values: dict[str, int]) -> int:
    """Double each value inline, keeping every key."""
    doubled = {key: value * 2 for key, value in values.items()}
    return sum_mapping(values=doubled)


@graph
def scaled_mapping(values: dict[str, int], factor: int) -> int:
    """Scale each value inline, capturing the outer factor."""
    scaled = {key: value * factor for key, value in values.items()}
    return sum_mapping(values=scaled)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_plain_iter(values: dict[str, int]) -> int:
    """Dict comprehensions iterate `mapping.items()`."""
    doubled = {key: key * 2 for key in values}  # type: ignore[misc]
    return sum_mapping(values=doubled)


@graph
def reject_untyped(values: dict) -> int:
    """Dict comprehensions need a statically typed `dict[str, T]` source."""
    doubled = {key: value * 2 for key, value in values.items()}
    return sum_mapping(values=doubled)
