###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Automatic ZeroMQ redelivery through real daemon worker replacement."""

import time
from collections.abc import Callable

import pytest

from aiida.engine import submit
from aiida.engine.processes.control import pause_processes
from aiida.manage import get_manager
from tests.utils.processes import WaitProcess


def _wait_for(condition: Callable[[], bool], timeout: float = 15) -> None:
    deadline: float = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail('worker did not recover the saved process automatically')
        time.sleep(0.05)


@pytest.mark.presto
@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('probe_delay', [0, 1])
def test_paused_process_recipient_after_restart(started_daemon_client, probe_delay):
    node = submit(WaitProcess)
    _wait_for(lambda: node.process_state.value == 'waiting')
    pause_processes([node], timeout=20)
    _wait_for(lambda: node.paused and node.checkpoint is not None)
    started_daemon_client.restart_daemon(wait=True)
    time.sleep(probe_delay)
    controller = get_manager().get_process_controller()
    _wait_for(lambda: controller.get_status(node.pk).exception(timeout=5) is None)
    assert node.paused
    assert controller.kill_process(node.pk).result(timeout=10)
    _wait_for(lambda: node.is_terminated)
    assert node.is_killed
    print(f'AUTOMATIC BASELINE pk={node.pk} delay={probe_delay} paused recipient recovered, then killed')
