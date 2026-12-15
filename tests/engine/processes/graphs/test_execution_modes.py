###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution mode of each call site of a block-compiled graph, per launcher.

Relative to the graph that calls it, a call site runs in one of three modes:

* `in-process`: `GraphProcess._execute_in_process` runs it to completion inside the calling graph's `_do_step`.
* `same-loop`: `Runner.submit` schedules it as a separate asyncio task on the calling graph's event loop.
* `broker`: `Runner.submit` checkpoints it and sends it through the broker to a daemon worker.

Python blocks run inside the calling graph's `_do_step` and leave neither a node nor a report.
`run()` keeps every dispatched call site of the graph tree on the event loop of the interpreter;
`submit()` sends them to daemon workers. Expected mode per call site kind and launcher:

* `@task` function: `in-process` under both launchers, also in branch arms, loop bodies, and called graphs.
* `@graph`: `same-loop` under `run()`, `broker` under `submit()`.

The graph's `completed inline task` report marks an in-process call site, and a spy on
`Runner.submit` records the path each dispatched step took.

Each runner polls for terminated processes far less often than a test runs, so every scenario
also pins that the finish notification of a called process resumes the waiting graph: a state
broadcast, or the local finish callback of a runner without a communicator.
"""

import asyncio
import contextlib
import re
import typing as t
from collections.abc import Callable, Iterator
from unittest.mock import Mock

import pytest

from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.launch import run_get_node
from aiida.engine.processes.events import get_or_create_event_loop
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.launcher import ProcessLauncher
from aiida.engine.processes.persistence import CheckpointContext
from aiida.engine.runners import Runner
from aiida.manage.manager import Manager
from aiida.orm import GraphNode, Log, ProcessNode
from tests.engine.processes.graphs.programs import python_blocks, runtime

pytestmark = pytest.mark.usefixtures('skip_source_check')

# Graph program of each scenario, as launch inputs, and its result.
_SCENARIOS: dict[str, tuple[Callable[[], dict[str, t.Any]], int]] = {
    'tasks': (lambda: python_blocks.several_blocks.get_launch_inputs(value=4), 43),
    'arm': (lambda: python_blocks.two_arms.get_launch_inputs(value=2), 5),
    'loop': (lambda: python_blocks.crossing_loop.get_launch_inputs(value=3), 5),
    'graph': (lambda: runtime.calls_child.get_launch_inputs(value=3), 8),
    'graph-in-loop': (lambda: python_blocks.parent.get_launch_inputs(value=1), 7),
}


def _modes(mode: str) -> list[t.Any]:
    """Return the scenarios with the expected mode of each call site, `mode` for dispatched call sites."""
    return [
        pytest.param('tasks', {'increment_1': 'in-process', 'increment_3': 'in-process'}, id='tasks'),
        pytest.param('arm', {'branch_1__if__increment_1': 'in-process'}, id='arm'),
        pytest.param(
            'loop',
            {'loop_1_iteration_0__increment_0': 'in-process', 'loop_1_iteration_1__increment_0': 'in-process'},
            id='loop',
        ),
        pytest.param('graph', {'child_0': mode, 'increment_1': 'in-process'}, id='graph'),
        pytest.param(
            'graph-in-loop',
            {
                'loop_2_iteration_0__branch_1__if__child_0': mode,
                'loop_2_iteration_1__branch_1__if__child_0': mode,
            },
            id='graph-in-loop',
        ),
    ]


# Every runner here polls far less often than a test runs; only a finish notification resumes a waiting graph.
_POLL_INTERVAL = 3600.0
# Seconds a scenario may take before the test gives up on its finish notifications.
_DEADLINE = 60.0

_REPORT = re.compile(
    r'(?P<verb>completed inline task|scheduled step|broker-dispatched step) `(?P<call_site>[^`]+)` as (?P<pk>\d+)'
    r"(?: on this runner's event loop| to a daemon worker)?$"
)


def _call_site_launches(node: ProcessNode) -> dict[str, tuple[str, int]]:
    """Return how a finished graph launched each call site, `in-process` or `dispatched`, and the called pk."""
    launches = {}
    for log in Log.collection.get_logs_for(node):
        if match := _REPORT.search(log.message):
            launch = 'in-process' if match['verb'] == 'completed inline task' else 'dispatched'
            launches[match['call_site']] = (launch, int(match['pk']))
    return launches


def _call_site_modes(node: ProcessNode, routes: dict[int, list[str]]) -> dict[str, str]:
    """Return the mode of each call site of a finished graph: `in-process`, or its dispatch route."""
    return {
        call_site: launch if launch == 'in-process' else ' + '.join(routes.get(pk, ['unrecorded']))
        for call_site, (launch, pk) in _call_site_launches(node).items()
    }


def _recording(function: Callable[..., t.Any], taken: list[str], route: str) -> Callable[..., t.Any]:
    """Return `function` wrapped to append `route` to `taken` on every call."""

    def record(*args: t.Any, **kwargs: t.Any) -> t.Any:
        taken.append(route)
        return function(*args, **kwargs)

    return record


@pytest.fixture
def submit_routes(monkeypatch: pytest.MonkeyPatch) -> dict[int, list[str]]:
    """Record, by pk, the path `Runner.submit` took for every process it submitted.

    For the duration of each call, the spy wraps the runner loop's `create_task` (`same-loop`) and the
    controller's `continue_process` (`broker`) and forwards every call, so the process still runs.
    """
    routes: dict[int, list[str]] = {}
    submit = Runner.submit

    def spy(self: Runner, *args: t.Any, **kwargs: t.Any) -> ProcessNode:
        taken: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.loop, 'create_task', _recording(self.loop.create_task, taken, 'same-loop'))
            if self.controller is not None:
                continue_process = _recording(self.controller.continue_process, taken, 'broker')
                patch.setattr(self.controller, 'continue_process', continue_process)
            node = submit(self, *args, **kwargs)
        assert isinstance(node, ProcessNode)
        assert node.pk is not None
        routes[node.pk] = taken
        return node

    monkeypatch.setattr(Runner, 'submit', spy)
    return routes


@pytest.fixture
def hourly_polling(manager: Manager, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every runner that the manager creates poll for terminated processes once an hour."""
    create_runner = manager.create_runner

    def create_hourly_runner(**kwargs: t.Any) -> Runner:
        options: dict[str, t.Any] = {'poll_interval': _POLL_INTERVAL, **kwargs}
        return create_runner(**options)

    monkeypatch.setattr(manager, 'create_runner', create_hourly_runner)


def _consume_process_tasks(manager: Manager, runner: Runner) -> str:
    """Subscribe a `ProcessLauncher` on the loop of `runner` to the process tasks on the broker.

    :return: the subscriber identifier, which detaches the launcher from the shared communicator.
    """
    assert runner.communicator is not None
    launcher = ProcessLauncher(
        loop=runner.loop,
        persister=manager.get_persister(),
        load_context=CheckpointContext(runner=runner),
        loader=get_object_loader(),
    )
    return runner.communicator.add_task_subscriber(launcher)


@pytest.fixture(
    params=[
        pytest.param('run', id='local-callback'),
        pytest.param('runner', id='broadcast', marks=pytest.mark.requires_broker),
    ]
)
def interpreter_run(
    request: pytest.FixtureRequest, manager: Manager, hourly_polling: None
) -> Callable[..., tuple[dict[str, t.Any], ProcessNode]]:
    """Return a `run_get_node` that keeps every dispatched call site on the event loop of the interpreter.

    `run_get_node` runs on a runner without a communicator, so a called process reports its finish
    through the local finish callback of the runner. A runner with the profile communicator
    schedules its dispatched call sites alike, and receives the state broadcast.
    """
    if request.param == 'run':
        return run_get_node
    return manager.create_runner().run_get_node


@contextlib.contextmanager
def _daemon_runner(manager: Manager) -> Iterator[Runner]:
    """Return a daemon runner in the test process that consumes the process tasks it sends to the broker.

    This mirrors `Manager.create_daemon_runner` on its own event loop.
    """
    runner = manager.create_runner(broker_submit=True, loop=asyncio.new_event_loop(), poll_interval=_POLL_INTERVAL)
    identifier = _consume_process_tasks(manager, runner)
    try:
        yield runner
    finally:
        assert runner.communicator is not None
        runner.communicator.remove_task_subscriber(identifier)
        runner.close()


@pytest.fixture
def daemon_runner(manager: Manager) -> Iterator[Runner]:
    """Return a daemon runner in the test process on its own event loop."""
    with _daemon_runner(manager) as runner:
        yield runner


def _run_until(runner: Runner, condition: Callable[[], bool]) -> None:
    """Run the event loop of `runner` until `condition` holds, failing after `_DEADLINE` seconds."""

    async def reached() -> None:
        while not condition():
            await asyncio.sleep(0.05)

    runner.run_until_complete(asyncio.ensure_future(asyncio.wait_for(reached(), timeout=_DEADLINE), loop=runner.loop))


_Result = t.TypeVar('_Result')


def _before_deadline(launch: Callable[[], _Result]) -> _Result:
    """Return the result of `launch`, stopping the event loop of the interpreter after `_DEADLINE` seconds.

    A graph that no finish notification resumes stalls; stopping the loop then fails `run_get_node`.
    """
    loop = get_or_create_event_loop()
    deadline = loop.call_later(_DEADLINE, loop.stop)
    try:
        return launch()
    finally:
        deadline.cancel()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('scenario', 'modes'), _modes('same-loop'))
def test_run_call_site_modes(
    interpreter_run: Callable[..., tuple[dict[str, t.Any], ProcessNode]],
    submit_routes: dict[int, list[str]],
    scenario: str,
    modes: dict[str, str],
) -> None:
    """Under `run()`, function tasks run in-process; called graphs on the same loop."""
    launch_inputs, result = _SCENARIOS[scenario]
    outputs, node = _before_deadline(lambda: interpreter_run(GraphProcess, **launch_inputs()))
    assert node.is_finished_ok
    assert outputs['result'].value == result
    assert _call_site_modes(node, submit_routes) == modes


def _run_or_submit(request: pytest.FixtureRequest, launcher: str, inputs: dict[str, t.Any]) -> ProcessNode:
    """Return the node of a graph launched with `run()`, or submitted to a daemon runner in the test process."""
    if launcher == 'run':
        _, node = _before_deadline(lambda: run_get_node(GraphProcess, **inputs))
        return node
    runner: Runner = request.getfixturevalue('daemon_runner')
    node = runner.submit(GraphProcess, **inputs)
    assert isinstance(node, ProcessNode)
    _run_until(runner, lambda: node.is_terminated)
    return node


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client', 'hourly_polling')
@pytest.mark.parametrize(
    ('launcher', 'mode'),
    [pytest.param('run', 'same-loop', id='run'), pytest.param('submit', 'broker', id='submit')],
)
def test_called_graph_runs_its_tasks_in_process(
    request: pytest.FixtureRequest, submit_routes: dict[int, list[str]], launcher: str, mode: str
) -> None:
    """A called `@graph` runs the function tasks of its own body in-process, whatever the launcher."""
    node = _run_or_submit(request, launcher, runtime.calls_child.get_launch_inputs(value=3))
    assert node.is_finished_ok
    assert node.outputs.result.value == 8
    assert _call_site_modes(node, submit_routes) == {'child_0': mode, 'increment_1': 'in-process'}
    called = {
        link.link_label: _call_site_modes(link.node, submit_routes)
        for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        if isinstance(link.node, GraphNode)
    }
    assert called == {'child_0': {'increment_1': 'in-process'}}


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client')
def test_run_needs_no_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under `run()`, a graph with dispatched call sites needs neither the daemon nor a broker connection."""
    connections: list[str] = []
    monkeypatch.setattr(Manager, 'get_communicator', lambda self: connections.append('communicator'))
    outputs, node = run_get_node(runtime.calls_child, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert connections == []


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client')
@pytest.mark.parametrize(('scenario', 'modes'), _modes('broker'))
def test_daemon_runner_call_site_modes(
    daemon_runner: Runner, submit_routes: dict[int, list[str]], scenario: str, modes: dict[str, str]
) -> None:
    """Under `submit()`, function tasks run in-process; called graphs go broker → worker.

    The daemon runner runs in the test process, so the spy observes every broker hop; the real
    daemon stays stopped so this runner's launcher consumes every process task it sends.
    """
    launch_inputs, result = _SCENARIOS[scenario]
    node = daemon_runner.submit(GraphProcess, **launch_inputs())
    assert isinstance(node, ProcessNode)
    _run_until(daemon_runner, lambda: node.is_terminated)
    assert node.is_finished_ok
    assert node.outputs.result.value == result
    assert _call_site_modes(node, submit_routes) == modes


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
@pytest.mark.parametrize(('scenario', 'modes'), _modes('broker'))
def test_submit_call_site_modes(submit_and_await, scenario: str, modes: dict[str, str]) -> None:
    """Under `submit()` on real daemon workers, function tasks run in-process; called graphs dispatch.

    The route of a step dispatched on a daemon worker is out of reach of the test process;
    `test_daemon_runner_call_site_modes` observes it.
    """
    launch_inputs, result = _SCENARIOS[scenario]
    node = submit_and_await(GraphProcess, **launch_inputs())
    assert node.is_finished_ok
    assert node.outputs.result.value == result
    launches = {call_site: launch for call_site, (launch, _) in _call_site_launches(node).items()}
    assert launches == {
        call_site: 'in-process' if mode == 'in-process' else 'dispatched' for call_site, mode in modes.items()
    }


def _reports(node: ProcessNode) -> list[str]:
    """Return the report messages of a process node, without their log prefix."""
    return [log.message.split(']: ', 1)[1] for log in Log.collection.get_logs_for(node)]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_local_and_inline_reports() -> None:
    """Local launch acceptance differs from inline completion; Python blocks produce no reports."""
    outputs, node = run_get_node(runtime.calls_child, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    called = {link.link_label: link.node for link in node.base.links.get_outgoing(link_type=LinkType.CALL)}
    assert set(called) == {'child_0', 'increment_1'}
    assert _reports(node) == [
        f"scheduled step `child_0` as {called['child_0'].pk} on this runner's event loop",
        f'completed inline task `increment_1` as {called["increment_1"].pk}',
    ]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_broker_dispatch_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Broker acceptance leaves the step pending, without claiming completion."""
    with Runner() as runner:
        process = t.cast(
            GraphProcess, GraphProcess(inputs=runtime.calls_child.get_launch_inputs(value=3), runner=runner)
        )
        dispatched: GraphNode = GraphNode().store()
        submit: Mock = Mock(return_value=dispatched)
        monkeypatch.setattr(process, 'submit', submit)
        monkeypatch.setattr(Runner, 'is_daemon_runner', property(lambda self: True))
        try:
            start = process._run_state.step().starts[0]
            process._submit(start=start)
            submit.assert_called_once()
            assert process._run_state.pending == {start.key: dispatched.pk}
            assert not process._run_state.done
            assert _reports(process.node) == [
                f'broker-dispatched step `{start.call_link_label}` as {dispatched.pk} to a daemon worker'
            ]
        finally:
            process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_inline_failure_report() -> None:
    """A raising inline task keeps its failure reports and never reports success."""
    outputs, node = run_get_node(runtime.failed, value=2)
    assert outputs == {}
    assert node.exit_status == 400
    assert len(node.called) == 1
    assert node.called[0].is_excepted
    assert _reports(node) == ['task `fail_always_1` raised ValueError: deliberately failed']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_graph_level_metadata_reaches_process() -> None:
    """Standard `metadata` reaches the graph process; `runtime_config` stays off its input links."""
    outputs, node = run_get_node(python_blocks.straight, value=1, metadata={'label': 'given-label'})
    assert node.is_finished_ok
    assert outputs['result'].value == 3
    assert node.label == 'given-label'
    assert set(node.inputs) == {'graph', 'graph_inputs'}
