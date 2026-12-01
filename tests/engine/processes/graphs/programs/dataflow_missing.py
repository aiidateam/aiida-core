###########################################################################
# Copyright (c), The AIIDA team. All rights reserved.                     #
# This file is part of the AIIDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""A region marker used without importing the intrinsic."""

from aiida.engine.processes.graphs.lowering import graph
from tests.engine.processes.graphs.programs.tasks import add


@graph
def needs_import(x: int) -> int:
    """Open a region without the import; the build points at it."""
    with dataflow():  # noqa: F821 - the missing import is rejected
        out = add(x=x, y=1)
    return out
