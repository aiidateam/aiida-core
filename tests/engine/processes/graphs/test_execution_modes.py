###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution mode of each graph call site.

`GraphProcess._execute_in_process` runs a function task to completion inside the calling graph's
`_do_step`; every other call site runs as a separate process. The graph's `completed inline task`
report marks an in-process call site.
"""

import pytest

from aiida.engine.launch import run_get_node
from aiida.orm import Log
from tests.engine.processes.graphs.programs import calls


@pytest.mark.usefixtures('aiida_profile_clean')
def test_inline_failure_report() -> None:
    """A raising inline task keeps its failure reports and never reports success."""
    outputs, node = run_get_node(calls.failed, x=2)
    assert outputs == {}
    assert node.exit_status == 400
    assert len(node.called) == 1
    assert node.called[0].is_excepted
    reports: list[str] = [log.message.split(']: ', 1)[1] for log in Log.collection.get_logs_for(node)]
    assert reports == [
        'task `fail_always` raised ValueError: deliberately failed',
    ]
