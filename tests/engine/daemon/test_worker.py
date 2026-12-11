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


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
def test_daemon_graph_with_plain_tasks_completes(submit_and_await) -> None:
    """A submitted graph runs plain `@task` functions on daemon workers."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs import calls

    node = submit_and_await(GraphProcess, **calls.nested_multiply_add.get_launch_inputs(x=2, y=3, z=4))
    assert node.is_finished_ok
    assert node.outputs.result.value == 11
    (child,) = [child for child in node.called if isinstance(child, type(node))]
    assert child.is_finished_ok
    assert child.outputs.result.value == 10


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
def test_daemon_dataflow_submits_independent_graphs(submit_and_await) -> None:
    """The daemon executes both child graphs selected by a dataflow stage."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from aiida.orm import GraphNode
    from tests.engine.processes.graphs.programs.dataflow import parallel

    node = submit_and_await(GraphProcess, **parallel.get_launch_inputs(value=3))
    assert node.is_finished_ok
    assert node.outputs.result.value == 12
    children = [child for child in node.called if isinstance(child, GraphNode)]
    assert len(children) == 2
    assert all(child.is_finished_ok for child in children)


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
def test_daemon_dataflow_submits_function_tasks(submit_and_await) -> None:
    """The daemon submits function tasks of a dataflow stage and runs the trailing task in the graph process."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs.dataflow import parallel_tasks

    node = submit_and_await(GraphProcess, **parallel_tasks.get_launch_inputs(value=3))
    assert node.is_finished_ok
    assert node.outputs.result.value == 9
    assert _launches(node) == [('submitted', 'add'), ('submitted', 'add_2'), ('in-process', 'add_3')]
    assert _call_sites(node) == {
        'add': ('TaskNode', True, 4),
        'add_2': ('TaskNode', True, 5),
        'add_3': ('TaskNode', True, 9),
    }


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
@pytest.mark.parametrize(
    ('flag', 'arm', 'expected'),
    [pytest.param(True, 4, 10, id='if'), pytest.param(False, 5, 11, id='else')],
)
def test_daemon_dataflow_submits_branch_arm(submit_and_await, flag, arm, expected) -> None:
    """The daemon submits the selected arm's task and its sibling in a dataflow stage alike."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs.dataflow import branch_in_block

    node = submit_and_await(GraphProcess, **branch_in_block.get_launch_inputs(value=3, flag=flag))
    assert node.is_finished_ok
    assert node.outputs.result.value == expected
    label = f'branch_1__{"if" if flag else "else"}__add'
    assert _launches(node) == [('submitted', 'add'), ('submitted', label), ('in-process', 'add_2')]
    assert _call_sites(node) == {
        label: ('TaskNode', True, arm),
        'add': ('TaskNode', True, 6),
        'add_2': ('TaskNode', True, expected),
    }


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
def test_daemon_dataflow_submits_loop_iterations(submit_and_await) -> None:
    """The daemon submits the function tasks of the dataflow stage in every loop iteration, without child graphs."""
    from aiida.engine.processes.graphs.process import GraphProcess
    from tests.engine.processes.graphs.programs.dataflow import loop

    node = submit_and_await(GraphProcess, **loop.get_launch_inputs(value=3, running=True))
    assert node.is_finished_ok
    assert node.outputs.result.value == 0
    iterations = [f'loop_1_iteration_{index}' for index in range(3)]
    assert _launches(node) == [
        ('submitted', f'{iteration}__{name}') for iteration in iterations for name in ('add', 'is_positive')
    ]
    assert _call_sites(node) == {
        **{f'{iteration}__add': ('TaskNode', True, 2 - index) for index, iteration in enumerate(iterations)},
        **{f'{iteration}__is_positive': ('TaskNode', True, index < 2) for index, iteration in enumerate(iterations)},
    }
