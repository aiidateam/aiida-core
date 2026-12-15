###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Real worker execution and graceful daemon restart of recorded Python blocks."""

import os
import signal
import time
from collections.abc import Callable

import pytest

from aiida.common.links import LinkType
from aiida.engine import submit
from aiida.engine.processes.control import pause_processes, play_processes
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.manage import get_manager
from aiida.orm import GraphNode
from tests.engine.processes.graphs.programs import python_blocks as programs

pytestmark = pytest.mark.presto


def _until(condition: Callable[[], bool], timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail('timed out waiting for isolated daemon process')
        time.sleep(0.05)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_recorded_python_blocks_on_real_workers(submit_and_await, tmp_path):
    path = tmp_path / 'effects.txt'
    node = submit_and_await(GraphProcess, **programs.worker_loop.get_launch_inputs(value=1, limit=5, path=str(path)))
    assert node.is_finished_ok
    assert node.outputs.result.value == 5
    events = [line.split(':') for line in path.read_text().splitlines()]
    assert [int(value) for kind, value, _ in events if kind == 'root'] == [2, 3, 4, 5]
    assert [int(value) for kind, value, _ in events if kind == 'child'] == [2, 4]
    assert all(int(pid) != os.getpid() for _, _, pid in events)
    children = node.base.links.get_outgoing(node_class=GraphNode, link_type=LinkType.CALL).all_nodes()
    assert len(children) == 2
    assert all(child.is_finished_ok for child in children)
    print(f'WORKER result=5 test_pid={os.getpid()} events={events}')


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('graph,expected', [(programs.worker_loop, 21), (programs.mutable_worker, 232)])
@pytest.mark.parametrize('restart', ['graceful', 'crash'])
def test_nested_graph_restores_automatically_on_restarted_workers(
    started_daemon_client, tmp_path, graph, expected, restart
):
    path = tmp_path / 'effects.txt'
    node = submit(graph, value=1, limit=21, path=str(path))
    _until(lambda: path.exists() and len(path.read_text().splitlines()) >= 3)
    pause_processes([node], timeout=20)
    _until(lambda: node.paused and node.checkpoint is not None)
    _until(lambda: all(child.is_terminated for child in node.called))
    saved_children = {child.pk for child in node.called}
    saved_events = path.read_text().splitlines()
    assert saved_children
    old_pid = started_daemon_client.get_daemon_pid()
    if restart == 'crash':
        # The effect file identifies only this fixture-owned profile's worker.
        worker_pid = int(saved_events[-1].split(':')[2])
        assert str(worker_pid) in started_daemon_client.get_worker_info()['info']
        os.kill(worker_pid, signal.SIGKILL)
    else:
        started_daemon_client.restart_daemon(wait=True)
    assert node.paused
    controller = get_manager().get_process_controller()

    def reachable():
        try:
            error = controller.get_status(node.pk).exception(timeout=5)
        except TimeoutError:
            # A crash leaves the old RPC route until ZeroMQ detects disconnect.
            return False
        if error is None:
            return True
        if str(error) == f'Recipient not found: {node.pk}':
            return False
        raise error

    _until(reachable)
    play_processes([node], timeout=20)
    _until(lambda: node.is_terminated)
    assert node.is_finished_ok
    assert node.outputs.result.value == expected
    assert saved_children <= {child.pk for child in node.called}
    events = path.read_text().splitlines()
    assert events[: len(saved_events)] == saved_events
    parsed = [line.split(':') for line in events]
    assert [int(value) for kind, value, _ in parsed if kind == 'root'] == list(range(2, 22))
    assert [int(value) for kind, value, _ in parsed if kind == 'child'] == list(range(2, 21, 2))
    assert all(int(pid) != os.getpid() for _, _, pid in parsed)
    assert parsed[-1][2] != parsed[0][2]
    print(
        f'AUTOMATIC {restart} result={expected} daemon={old_pid}->{started_daemon_client.get_daemon_pid()} '
        f'saved={saved_children} events={len(events)} workers={parsed[0][2]}->{parsed[-1][2]}'
    )


@pytest.mark.usefixtures('aiida_profile_clean')
def test_mutable_python_block_state_on_real_workers(submit_and_await, tmp_path):
    path = tmp_path / 'effects.txt'
    node = submit_and_await(GraphProcess, **programs.mutable_worker.get_launch_inputs(value=1, limit=5, path=str(path)))
    assert node.is_finished_ok
    assert node.outputs.result.value == 16
    events = [line.split(':') for line in path.read_text().splitlines()]
    assert [int(value) for kind, value, _ in events if kind == 'root'] == [2, 3, 4, 5]
    assert all(int(pid) != os.getpid() for _, _, pid in events)
