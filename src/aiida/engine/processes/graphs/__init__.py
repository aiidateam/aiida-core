###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Declare block-compiled graphs and execute their static task dependencies."""

from aiida.engine.processes.graphs.lowering import Forward, GraphHandle, dataflow
from aiida.engine.processes.graphs.python_blocks import graph
from aiida.engine.processes.graphs.results import Err, Ok, RestartErrors, Result
from aiida.engine.processes.graphs.tasks import task

__all__ = (
    'Err',
    'Forward',
    'GraphHandle',
    'Ok',
    'RestartErrors',
    'Result',
    'dataflow',
    'graph',
    'task',
)
