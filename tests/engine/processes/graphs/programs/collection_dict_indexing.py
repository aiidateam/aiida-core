###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Dict indexing declarations shared by the inline collection suite.

Each graph selects a typed mapping entry inline and passes it to an explicit
task argument. Graphs never return computed values directly: only task outputs
carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the indexed value as task provenance."""
    return value


@graph
def keyed_literal(values: dict[str, int]) -> int:
    """Select one entry inline through a literal key."""
    picked = values['a']
    return echo_int(value=picked)


@graph
def keyed_by_wire(values: dict[str, int], key: str) -> int:
    """Select one entry inline through a runtime `str` wire."""
    picked = values[key]
    return echo_int(value=picked)


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_untyped(values: dict) -> int:
    """Indexing needs a declared value type."""
    return echo_int(value=values['a'])  # type: ignore[index]


@graph
def reject_int_key(values: dict[str, int], pos: int) -> int:
    """Indexing a dict needs a `str` key."""
    return echo_int(value=values[pos])  # type: ignore[index]
