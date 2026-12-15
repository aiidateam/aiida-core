###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution mode of each graph call site, per launcher and position relative to `dataflow()`.

Relative to the graph that calls it, a call site runs in one of four modes:

* `graph-step`: `GraphRun` calls a helper as a plain function within the calling graph's step, without a process.
* `in-process`: `GraphProcess._execute_in_process` runs it to completion inside the calling graph's `_do_step`.
* `same-loop`: `Runner.submit` schedules it as a separate asyncio task on the calling graph's event loop.
* `broker`: `Runner.submit` checkpoints it and sends it through the broker to a daemon worker.

`run()` keeps every dispatched call site of the graph tree on the event loop of the interpreter;
`submit()` sends them to daemon workers. Expected mode per call site kind, launcher, and position
relative to `dataflow()`:

| Call site        | `run()` outside | `run()` inside | `submit()` outside | `submit()` inside |
| ---------------- | --------------- | -------------- | ------------------ | ----------------- |
| helper           | graph-step      | graph-step     | graph-step         | graph-step        |
| `@task` function | in-process      | same-loop      | in-process         | broker            |
| `@graph`         | same-loop       | same-loop      | broker             | broker            |
| `CalcJob`        | same-loop       | same-loop      | broker             | broker            |
| `WorkChain`      | same-loop       | same-loop      | broker             | broker            |

Each parametrization pins one cell; trailing function tasks outside `dataflow()` pin the
`@task` outside cell again. Call sites in branch arms and loop bodies inside `dataflow()`, at any
nesting depth, are inside; call sites in the body of a called `@graph` are outside unless that body
opens its own `dataflow()`. The graph's `completed inline task` report marks an in-process call site, and a
spy on `Runner.submit` records the path each dispatched step took. The stored graph declaration
marks a helper call site, which leaves neither a report nor a node.

Each runner polls for terminated processes far less often than a test runs, so every scenario
also pins that the finish notification of a called process resumes the waiting graph: a state
broadcast, or the local finish callback of a runner without a communicator.
"""

import asyncio
import contextlib
import logging
import re
import typing as t
from collections.abc import Callable, Iterator
from unittest.mock import Mock

import pytest

from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.launch import run_get_node
from aiida.engine.processes.events import get_or_create_event_loop
from aiida.engine.processes.graphs.ir import GraphIR, HelperCall
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.launcher import ProcessLauncher
from aiida.engine.processes.persistence import CheckpointContext
from aiida.engine.runners import Runner
from aiida.manage.manager import Manager
from aiida.orm import Code, GraphNode, Int, Log, Node, ProcessNode
from aiida.workflows.arithmetic.multiply_add import MultiplyAddWorkChain
from tests.engine.processes.graphs.programs import branches, calcjobs, calls, workchains
from tests.engine.processes.graphs.programs import parity_dataflow as dataflow
from tests.engine.processes.graphs.programs import parity_helpers as helpers

# Graph program of each scenario, as launch inputs built from an `ArithmeticAddCalculation` code, and its result.
_SCENARIOS: dict[str, tuple[Callable[[Code], dict[str, t.Any]], int]] = {
    'helper-outside-dataflow': (lambda _: helpers.sequential_helpers.get_launch_inputs(value=3), 9),
    'helper-inside-dataflow': (lambda _: helpers.parallel_helpers.get_launch_inputs(value=3), 10),
    'task-outside-dataflow': (lambda _: dataflow.sequential_tasks.get_launch_inputs(value=3), 9),
    'task-inside-dataflow': (lambda _: dataflow.parallel_tasks.get_launch_inputs(value=3), 9),
    'graph-outside-dataflow': (lambda _: dataflow.sequential.get_launch_inputs(value=3), 12),
    'graph-inside-dataflow': (lambda _: dataflow.parallel.get_launch_inputs(value=3), 12),
    'calcjob-outside-dataflow': (lambda code: calcjobs.add_single.get_launch_inputs(x=2, y=3, code=code), 5),
    'calcjob-inside-dataflow': (lambda code: calcjobs.add_independent.get_launch_inputs(x=2, y=3, code=code), 10),
    'workchain-outside-dataflow': (lambda _: workchains.add_single.get_launch_inputs(x=2, y=3), 5),
    'workchain-inside-dataflow': (lambda _: workchains.add_independent.get_launch_inputs(x=2, y=3), 10),
    'branch-inside-dataflow': (lambda _: dataflow.branch_in_block.get_launch_inputs(value=3, flag=True), 10),
    'loop-inside-dataflow': (
        lambda _: dataflow.loop_in_block.get_launch_inputs(value=2, count=0, start=1, running=True),
        11,
    ),
    'loop-in-branch-inside-dataflow': (
        lambda _: dataflow.loop_in_branch_in_block.get_launch_inputs(value=2, start=1, flag=True),
        11,
    ),
    'arm-outside-dataflow': (lambda _: branches.two_statement_arms.get_launch_inputs(value=2, refine=True), 13),
    'arm-inside-dataflow': (lambda _: dataflow.arm_in_block.get_launch_inputs(value=3, flag=True), 11),
    'block-in-arm': (lambda _: dataflow.block_in_arm.get_launch_inputs(value=3, flag=True), 9),
}


def _nested_modes(mode: str) -> list[t.Any]:
    """Return the scenarios with call sites in a branch arm or loop body, dispatched by `mode` inside `dataflow()`."""
    loop = {f'loop_1_iteration_{index}__{name}': mode for index in range(2) for name in ('add', 'add_2', 'is_positive')}
    nested_loop = {
        f'branch_1__if__loop_2_iteration_{index}__{name}': mode for index in range(2) for name in ('add', 'is_positive')
    }
    return [
        pytest.param(
            'branch-inside-dataflow',
            {'branch_1__if__add': mode, 'add': mode, 'add_2': 'in-process'},
            id='branch-inside-dataflow',
        ),
        pytest.param('loop-inside-dataflow', {**loop, 'add': mode, 'add_2': 'in-process'}, id='loop-inside-dataflow'),
        pytest.param(
            'loop-in-branch-inside-dataflow',
            {'branch_1__if__loop_2_initial__is_positive': mode, **nested_loop, 'add': mode, 'add_2': 'in-process'},
            id='loop-in-branch-inside-dataflow',
        ),
        pytest.param(
            'arm-outside-dataflow',
            {'branch_1__if__add': 'in-process', 'branch_1__if__add_2': 'in-process'},
            id='arm-outside-dataflow',
        ),
        pytest.param(
            'arm-inside-dataflow',
            {'branch_1__if__add': mode, 'branch_1__if__add_2': mode, 'add': mode, 'add_2': 'in-process'},
            id='arm-inside-dataflow',
        ),
        pytest.param(
            'block-in-arm',
            {'branch_1__if__add': mode, 'branch_1__if__add_2': mode, 'branch_1__if__add_3': 'in-process'},
            id='block-in-arm',
        ),
    ]


_INTERPRETER_MODES = [
    pytest.param(
        'helper-outside-dataflow', {'double': 'graph-step', 'add': 'in-process'}, id='helper-outside-dataflow'
    ),
    pytest.param(
        'helper-inside-dataflow',
        {'double': 'graph-step', 'add': 'same-loop', 'add_2': 'in-process'},
        id='helper-inside-dataflow',
    ),
    pytest.param(
        'task-outside-dataflow',
        {'add': 'in-process', 'add_2': 'in-process', 'add_3': 'in-process'},
        id='task-outside-dataflow',
    ),
    pytest.param(
        'task-inside-dataflow',
        {'add': 'same-loop', 'add_2': 'same-loop', 'add_3': 'in-process'},
        id='task-inside-dataflow',
    ),
    pytest.param(
        'graph-outside-dataflow',
        {'chain': 'same-loop', 'chain_2': 'same-loop', 'add': 'in-process'},
        id='graph-outside-dataflow',
    ),
    pytest.param(
        'graph-inside-dataflow',
        {'chain': 'same-loop', 'chain_2': 'same-loop', 'add': 'in-process'},
        id='graph-inside-dataflow',
    ),
    pytest.param('calcjob-outside-dataflow', {'add_calc': 'same-loop'}, id='calcjob-outside-dataflow'),
    pytest.param(
        'calcjob-inside-dataflow',
        {'add_calc': 'same-loop', 'add_calc_2': 'same-loop', 'add_calc_3': 'same-loop'},
        id='calcjob-inside-dataflow',
    ),
    pytest.param('workchain-outside-dataflow', {'add_chain': 'same-loop'}, id='workchain-outside-dataflow'),
    pytest.param(
        'workchain-inside-dataflow',
        {'add_chain': 'same-loop', 'add_chain_2': 'same-loop', 'add': 'in-process'},
        id='workchain-inside-dataflow',
    ),
    *_nested_modes('same-loop'),
]

_DAEMON_MODES = [
    pytest.param(
        'helper-outside-dataflow', {'double': 'graph-step', 'add': 'in-process'}, id='helper-outside-dataflow'
    ),
    pytest.param(
        'helper-inside-dataflow',
        {'double': 'graph-step', 'add': 'broker', 'add_2': 'in-process'},
        id='helper-inside-dataflow',
    ),
    pytest.param(
        'task-outside-dataflow',
        {'add': 'in-process', 'add_2': 'in-process', 'add_3': 'in-process'},
        id='task-outside-dataflow',
    ),
    pytest.param(
        'task-inside-dataflow',
        {'add': 'broker', 'add_2': 'broker', 'add_3': 'in-process'},
        id='task-inside-dataflow',
    ),
    pytest.param(
        'graph-outside-dataflow',
        {'chain': 'broker', 'chain_2': 'broker', 'add': 'in-process'},
        id='graph-outside-dataflow',
    ),
    pytest.param(
        'graph-inside-dataflow',
        {'chain': 'broker', 'chain_2': 'broker', 'add': 'in-process'},
        id='graph-inside-dataflow',
    ),
    pytest.param('calcjob-outside-dataflow', {'add_calc': 'broker'}, id='calcjob-outside-dataflow'),
    pytest.param(
        'calcjob-inside-dataflow',
        {'add_calc': 'broker', 'add_calc_2': 'broker', 'add_calc_3': 'broker'},
        id='calcjob-inside-dataflow',
    ),
    pytest.param('workchain-outside-dataflow', {'add_chain': 'broker'}, id='workchain-outside-dataflow'),
    pytest.param(
        'workchain-inside-dataflow',
        {'add_chain': 'broker', 'add_chain_2': 'broker', 'add': 'in-process'},
        id='workchain-inside-dataflow',
    ),
    *_nested_modes('broker'),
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
    """Return the mode of each call site of a finished graph: `graph-step`, `in-process`, or its dispatch route."""
    body = GraphIR.from_dict(node.inputs.graph.get_dict())
    helper_modes = {step.name: 'graph-step' for step in body.steps if isinstance(step, HelperCall)}
    return {
        **helper_modes,
        **{
            call_site: launch if launch == 'in-process' else ' + '.join(routes.get(pk, ['unrecorded']))
            for call_site, (launch, pk) in _call_site_launches(node).items()
        },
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
        return create_runner(**{'poll_interval': _POLL_INTERVAL, **kwargs})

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


@pytest.fixture
def add_code(aiida_code_installed) -> Code:
    """Return an installed code for `ArithmeticAddCalculation`."""
    return aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')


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
@pytest.mark.parametrize(('scenario', 'modes'), _INTERPRETER_MODES)
def test_run_call_site_modes(
    interpreter_run: Callable[..., tuple[dict[str, t.Any], ProcessNode]],
    submit_routes: dict[int, list[str]],
    add_code: Code,
    scenario: str,
    modes: dict[str, str],
) -> None:
    """Under `run()`, function tasks outside `dataflow()` run in-process; every other call site on the same loop."""
    launch_inputs, result = _SCENARIOS[scenario]
    outputs, node = _before_deadline(lambda: interpreter_run(GraphProcess, **launch_inputs(add_code)))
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
    _run_until(runner, lambda: node.is_terminated)
    return node


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client', 'hourly_polling')
@pytest.mark.parametrize(
    ('launcher', 'mode'),
    [pytest.param('run', 'same-loop', id='run'), pytest.param('submit', 'broker', id='submit')],
)
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_called_graph_ignores_caller_dataflow(
    request: pytest.FixtureRequest, submit_routes: dict[int, list[str]], launcher: str, mode: str
) -> None:
    """A called `@graph` inside `dataflow()` runs the function tasks of its own body in-process."""
    node = _run_or_submit(request, launcher, dataflow.parallel.get_launch_inputs(value=3))
    assert node.is_finished_ok
    assert node.outputs.result.value == 12
    assert _call_site_modes(node, submit_routes) == {'chain': mode, 'chain_2': mode, 'add': 'in-process'}
    called = {
        link.link_label: _call_site_modes(link.node, submit_routes)
        for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        if isinstance(link.node, GraphNode)
    }
    assert called == {
        'chain': {'add': 'in-process', 'add_2': 'in-process'},
        'chain_2': {'add': 'in-process', 'add_2': 'in-process'},
    }


@pytest.mark.usefixtures('aiida_profile_clean', 'hourly_polling')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_run_workchain_keeps_interpreter_routing(submit_routes: dict[int, list[str]], add_code: Code) -> None:
    """Under `run()`, a top-level `WorkChain` schedules the processes it submits on the loop of the interpreter."""
    _, node = _before_deadline(lambda: run_get_node(MultiplyAddWorkChain, x=Int(1), y=Int(2), z=Int(3), code=add_code))
    assert node.is_finished_ok
    assert node.outputs.result.value == 5
    assert {called.process_label: submit_routes.get(called.pk) for called in node.called} == {
        'multiply': None,
        'ArithmeticAddCalculation': ['same-loop'],
    }


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client')
def test_run_needs_no_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under `run()`, a graph with dispatched call sites needs neither the daemon nor a broker connection."""
    connections: list[str] = []
    monkeypatch.setattr(Manager, 'get_communicator', lambda self: connections.append('communicator'))
    outputs, node = run_get_node(dataflow.parallel_tasks, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 9
    assert connections == []


@pytest.mark.usefixtures('aiida_profile_clean', 'stopped_daemon_client')
@pytest.mark.parametrize(('scenario', 'modes'), _DAEMON_MODES)
def test_daemon_runner_call_site_modes(
    daemon_runner: Runner, submit_routes: dict[int, list[str]], add_code: Code, scenario: str, modes: dict[str, str]
) -> None:
    """Under `submit()`, function tasks outside `dataflow()` run in-process; every other call site broker → worker.

    The daemon runner runs in the test process, so the spy observes every broker hop; the real
    daemon stays stopped so this runner's launcher consumes every process task it sends.
    """
    launch_inputs, result = _SCENARIOS[scenario]
    node = daemon_runner.submit(GraphProcess, **launch_inputs(add_code))
    _run_until(daemon_runner, lambda: node.is_terminated)
    assert node.is_finished_ok
    assert node.outputs.result.value == result
    assert _call_site_modes(node, submit_routes) == modes


@pytest.mark.usefixtures('aiida_profile_clean', 'started_daemon_client')
@pytest.mark.flaky(reruns=2)
@pytest.mark.parametrize(('scenario', 'modes'), _DAEMON_MODES)
def test_submit_call_site_modes(submit_and_await, add_code: Code, scenario: str, modes: dict[str, str]) -> None:
    """Under `submit()` on real daemon workers, function tasks outside `dataflow()` run in-process; others dispatch.

    The route of a step dispatched on a daemon worker is out of reach of the test process;
    `test_daemon_runner_call_site_modes` observes it.
    """
    launch_inputs, result = _SCENARIOS[scenario]
    node = submit_and_await(GraphProcess, **launch_inputs(add_code))
    assert node.is_finished_ok
    assert node.outputs.result.value == result
    launches = {call_site: launch for call_site, (launch, _) in _call_site_launches(node).items()}
    assert launches == {
        call_site: 'in-process' if mode == 'in-process' else 'dispatched'
        for call_site, mode in modes.items()
        if mode != 'graph-step'
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:helpers')
def test_local_and_inline_reports(caplog: pytest.LogCaptureFixture) -> None:
    """Local launch acceptance differs from inline completion; helpers produce no reports."""
    caplog.set_level(logging.DEBUG, logger='aiida.engine.processes.graphs.run')
    outputs, node = run_get_node(helpers.parallel_helpers, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 10
    called: dict[str, Node] = {
        link.link_label: link.node for link in node.base.links.get_outgoing(link_type=LinkType.CALL)
    }
    assert set(called) == {'add', 'add_2'}
    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == 'aiida.engine.processes.graphs.run'
    ] == [
        (logging.DEBUG, 'evaluated helper `double`'),
    ]
    reports: list[str] = [log.message.split(']: ', 1)[1] for log in Log.collection.get_logs_for(node)]
    assert reports == [
        f"scheduled step `add` as {called['add'].pk} on this runner's event loop",
        f'completed inline task `add_2` as {called["add_2"].pk}',
    ]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_broker_dispatch_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Broker acceptance leaves the step pending, without claiming completion."""
    with Runner() as runner:
        process: GraphProcess = t.cast(
            GraphProcess, GraphProcess(inputs=dataflow.parallel_tasks.get_launch_inputs(value=3), runner=runner)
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
            reports: list[str] = [log.message.split(']: ', 1)[1] for log in Log.collection.get_logs_for(process.node)]
            assert reports == [
                f'broker-dispatched step `{start.call_link_label}` as {dispatched.pk} to a daemon worker'
            ]
        finally:
            process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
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
