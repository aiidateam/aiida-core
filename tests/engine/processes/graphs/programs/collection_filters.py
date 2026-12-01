###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Filtered comprehension declarations shared by the inline collection suite.

Each graph keeps only the entries passing its guard inline and passes the
result to an explicit task argument. Graphs never return computed values
directly: only task outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def sum_list(values: list[int]) -> int:
    """Sum a filtered list, recording the filter as task provenance."""
    assert type(values) is list
    return sum(values)


@task
def sum_mapping(values: dict[str, int]) -> int:
    """Sum a filtered mapping, recording the filter as task provenance."""
    assert type(values) is dict
    return sum(values.values())


@graph
def positive_scaled(values: list[int], scale: int) -> int:
    """Scale positive inputs inline, dropping the rest through the filter."""
    scaled = [value * scale for value in values if value > 0]
    return sum_list(values=scaled)


@graph
def nonpositive_kept(values: list[int]) -> int:
    """Keep non-positive inputs inline with a `<=` guard."""
    kept = [value for value in values if value <= 0]
    return sum_list(values=kept)


@graph
def positive_doubled(values: dict[str, int]) -> int:
    """Double positive mapping values inline, dropping the rest."""
    doubled = {key: value * 2 for key, value in values.items() if value > 0}
    return sum_mapping(values=doubled)
