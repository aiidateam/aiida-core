###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Unit tests for the :mod:`aiida.engine.daemon.worker` module."""

import re

import pytest

from aiida.common.links import LinkType
from aiida.engine.daemon.worker import shutdown_worker
from aiida.orm import Log
from aiida.workflows.arithmetic.multiply_add import MultiplyAddWorkChain


@pytest.mark.requires_broker
def test_shutdown_worker(manager):
    """Test the ``shutdown_worker`` method."""
    runner = manager.get_runner()
    runner.loop.create_task(shutdown_worker(runner))
    runner.loop.run_forever()
    assert runner.is_closed()


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
def test_logging_configuration(aiida_code_installed, submit_and_await):
    """Integration test to verify that the daemon has the logging properly configured including the ``DbLogHandler``.

    This is a regression test to make sure that the ``DbLogHandler`` is properly configured for daemon workers, which
    ensures that log messages are written to the log table in the database for the corresponding node.
    """
    code = aiida_code_installed('add')
    node = submit_and_await(MultiplyAddWorkChain, x=1, y=2, z=3, code=code)
    logs = Log.collection.get_logs_for(node)
    assert len(logs) == 1
    assert 'Submitted the `ArithmeticAddCalculation`' in next(log.message for log in logs)


def _call_sites(node) -> dict[str, tuple[str, bool, object]]:
    """Return the node type, success, and `result` output of each child, keyed by call link label."""
    return {
        link.link_label: (type(link.node).__name__, link.node.is_finished_ok, link.node.outputs.result.value)
        for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()
    }


def _launches(node) -> list[tuple[str, str]]:
    """Return how a graph node reported launching each call site, in log order."""
    verbs = {'broker-dispatched step': 'submitted', 'completed inline task': 'in-process'}
    pattern = r'(broker-dispatched step|completed inline task) `([^`]+)` as \d+(?: to a daemon worker)?$'
    launches = []
    for log in sorted(Log.collection.get_logs_for(node), key=lambda log: log.pk):
        if match := re.search(pattern, log.message):
            launches.append((verbs[match.group(1)], match.group(2)))
    return launches


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
def test_daemon_graph_with_plain_tasks_completes(submit_and_await) -> None:
    """A submitted graph dispatches its called graph to a worker, which runs the plain `@task` in-process."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs.runtime import calls_child

    node = submit_and_await(GraphProcess, **calls_child.get_launch_inputs(value=3))
    assert node.is_finished_ok
    assert node.outputs.result.value == 8
    assert _launches(node) == [('submitted', 'child_0'), ('in-process', 'increment_1')]
    assert _call_sites(node) == {'child_0': ('GraphNode', True, 7), 'increment_1': ('TaskNode', True, 8)}
    (child,) = [child for child in node.called if isinstance(child, type(node))]
    assert _launches(child) == [('in-process', 'increment_1')]


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
def test_daemon_graph_runs_loop_iterations_in_process(submit_and_await) -> None:
    """The daemon runs the function task of every loop iteration in the graph process, without child graphs."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs.python_blocks import crossing_loop

    node = submit_and_await(GraphProcess, **crossing_loop.get_launch_inputs(value=2))
    assert node.is_finished_ok
    assert node.outputs.result.value == 5
    iterations = [f'loop_1_iteration_{index}__increment_0' for index in range(3)]
    assert _launches(node) == [('in-process', label) for label in iterations]
    assert _call_sites(node) == {label: ('TaskNode', True, 3 + index) for index, label in enumerate(iterations)}
