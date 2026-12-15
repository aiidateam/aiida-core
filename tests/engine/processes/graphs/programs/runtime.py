###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Block-compiled graphs exercising launchers, call-site modes, and runtime configuration."""

from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.python_blocks import child, increment


@task
def fail_always(value: int) -> int:
    """Raise unconditionally, so the task node excepts."""
    raise ValueError('deliberately failed')


# Graph bodies carry no docstring: the block compiler would run it as a Python block.
@graph
def failed(value: int) -> int:
    prepared: int = value + 1
    result = fail_always(value=prepared)
    return result


@graph
def calls_child(value: int) -> int:
    first = child(value=value)
    result = increment(value=first)
    return result
