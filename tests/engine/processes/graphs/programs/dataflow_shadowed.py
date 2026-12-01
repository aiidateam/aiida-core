###########################################################################
# Copyright (c), The AIIDA team. All rights reserved.                     #
# This file is part of the AIIDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""A module global shadowing the region marker."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add


def dataflow():
    """A module global that cannot stand in for the intrinsic region marker."""


@graph
def shadowed_global(x: int) -> int:
    """Open a region through a shadowed name; the build rejects it."""
    with dataflow():
        out = add(x=x, y=1)
    return out
