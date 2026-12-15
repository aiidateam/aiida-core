###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Graphs over the shared tasks, kept apart so the deliberately ill-typed tasks stay unchecked."""

from aiida.engine import graph
from aiida.orm import DataList
from aiida.orm.nodes.data.list import List
from tests.engine.processes.graphs.programs.tasks import add, append_to_copy, return_first_list, to_float


@graph
def append_to_returned_list(values: DataList) -> List:
    returned = return_first_list(values=values)
    result = append_to_copy(values=returned, value=2)
    return result


@graph
def generic_breaks(a: int) -> int:
    """Wire an int into a generic task that returns a float."""
    result = to_float(a=a)
    return result


@graph
def generic_breaks_downstream(a: int) -> int:
    """Feed the broken generic output into another task, which must never start."""
    converted = to_float(a=a)
    result = add(x=converted, y=1)
    return result
