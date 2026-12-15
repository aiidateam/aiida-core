###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Hidden launch policy precedes backend-specific submission checks."""

import pytest

from aiida.common.exceptions import GraphRuntimeError
from aiida.engine import submit
from aiida.engine._process_creation import python_block_scope
from aiida.engine.processes.graphs.process import GraphProcess


@pytest.mark.presto
def test_hidden_submit_rejects_before_profile_or_daemon_lookup():
    with python_block_scope('guard-regression'):
        with pytest.raises(GraphRuntimeError, match=r'hidden engine launch.*guard-regression'):
            submit(GraphProcess)
