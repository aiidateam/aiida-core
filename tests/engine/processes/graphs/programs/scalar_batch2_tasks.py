###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Task helpers for scalar batch 2 declarations."""

from aiida.engine.processes.graphs.lowering import task


@task
def echo_float(value: float) -> float:
    """Return one float, recording the inline value as task provenance."""
    return value
