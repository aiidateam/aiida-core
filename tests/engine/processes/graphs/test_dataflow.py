###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source-order stages and explicit dataflow scheduling of block-compiled graphs."""

import importlib
import inspect
import json
import re
import typing as t

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.common.links import LinkType
from aiida.engine import dataflow
from aiida.engine.launch import run_get_node
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Dependency,
    GraphCall,
    GraphIR,
    LoopControl,
    OrderDependency,
    PythonBlock,
    TaskCall,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.engine.processes.states import Continue, Wait
from aiida.orm import GraphNode
from tests.engine.processes.graphs.programs import dataflow as programs

pytestmark = pytest.mark.presto

_CHECK_SOURCE = PythonBlockGraphHandle._check_source


@pytest.fixture(autouse=True)
def _skip_source_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the per-handle mypy run (about 9 s per build) for scheduling tests.

    `test_programs_type_check` runs the checker once on the programs module.
    """
    monkeypatch.setattr(PythonBlockGraphHandle, '_check_source', lambda _self: None)


def _ir(handle: PythonBlockGraphHandle[t.Any, t.Any]) -> GraphIR:
    """Return the privately cached template of a built handle, round-tripped through JSON."""
    template = handle.build()._template
    assert template is not None
    restored = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert restored.dependencies == template.dependencies
    return restored


def _orders(body: GraphIR) -> set[tuple[int, int]]:
    return {(edge.source, edge.target) for edge in body.dependencies if isinstance(edge, OrderDependency)}


def _done_names(process: GraphProcess) -> set[str]:
    """Return the call-site names of the completed executions of a graph process."""
    run = process._run_state
    return {run.graph.step(step_id).name for [(step_id, _)] in run.done}


def test_programs_type_check() -> None:
    _CHECK_SOURCE(programs.parallel_tasks)


@pytest.mark.parametrize(
    ('declaration', 'expected'),
    [
        pytest.param(programs.sequential_tasks, ['add_0'], id='sequential'),
        pytest.param(programs.parallel_tasks, ['add_0', 'decrement_1'], id='dataflow'),
    ],
)
def test_initial_ready_call_sites(declaration, expected) -> None:
    run = GraphRun(_ir(declaration), given={'value': 3})
    assert [start.call_link_label for start in run.step().starts] == expected


def test_dataflow_fences_and_value_dependencies() -> None:
    """Steps of a block wait for the previous stage; the next stage waits for the whole block."""
    graph = _ir(programs.fences)
    initial, first, second, dependent, final = (step.id for step in graph.steps)
    assert _orders(graph) == {
        (initial, first),
        (initial, second),
        (initial, dependent),
        (first, final),
        (second, final),
        (dependent, final),
    }
    assert graph.predecessors(dependent) == {initial, first}
    assert graph.predecessors(final) == {first, second, dependent}


def test_sequential_steps_form_a_chain() -> None:
    graph = _ir(programs.sequential_tasks)
    first, second, final = (step.id for step in graph.steps)
    assert _orders(graph) == {(first, second), (second, final)}


def _task_calls(body: GraphIR, prefix: str = '') -> dict[str, bool]:
    """Return the `parallel` flag of every `TaskCall` in `body` and its nested bodies, keyed by step path."""
    flags: dict[str, bool] = {}
    for step in body.steps:
        path = f'{prefix}{step.name}'
        if isinstance(step, TaskCall):
            flags[path] = step.parallel
        elif isinstance(step, BranchControl):
            flags |= _task_calls(step.body, f'{path}.if.') | _task_calls(step.otherwise, f'{path}.else.')
        elif isinstance(step, (LoopControl, GraphCall)):
            flags |= _task_calls(step.body, f'{path}.')
    return flags


@pytest.mark.parametrize(
    ('declaration', 'expected'),
    [
        pytest.param(
            programs.branch_in_block,
            {'branch_1.if.add_1': True, 'branch_1.else.add_1': True, 'add_3': True, 'add_4': False},
            id='branch',
        ),
        pytest.param(
            programs.loop_in_block,
            {
                'loop_1.decrement_0': True,
                'loop_1.add_2': True,
                'loop_1.is_positive_3': True,
                'add_3': True,
                'add_4': False,
            },
            id='loop',
        ),
        pytest.param(
            programs.arm_in_block,
            {
                'branch_1.if.add_1': True,
                'branch_1.if.add_3': True,
                'branch_1.else.add_1': True,
                'add_3': True,
                'add_4': False,
            },
            id='arm-in-block',
        ),
        pytest.param(
            programs.block_in_arm,
            {
                'branch_1.if.add_1': True,
                'branch_1.if.add_3': True,
                'branch_1.if.add_4': False,
                'branch_1.else.add_1': False,
            },
            id='block-in-arm',
        ),
        pytest.param(
            programs.parallel,
            {
                'chain_1.add_0': False,
                'chain_1.add_1': False,
                'chain_3.add_0': False,
                'chain_3.add_1': False,
                'add_4': False,
            },
            id='called-graph',
        ),
        pytest.param(
            programs.graph_in_block,
            {
                'parallel_tasks_0.add_0': True,
                'parallel_tasks_0.decrement_1': True,
                'parallel_tasks_0.add_2': False,
                'add_2': True,
                'add_3': False,
            },
            id='called-graph-with-block',
        ),
    ],
)
def test_dataflow_reaches_nested_bodies(declaration, expected) -> None:
    """Branch arms and loop bodies inside `dataflow()` belong to the block; called graph bodies do not."""
    assert _task_calls(_ir(declaration)) == expected


def test_dataflow_loop_body_keeps_only_value_dependencies() -> None:
    """A loop body inside `dataflow()` orders its steps by value dependencies alone."""
    loop = next(step for step in _ir(programs.loop_in_block).steps if isinstance(step, LoopControl))
    value, argument, count, running, condition = loop.body.steps
    assert isinstance(argument, PythonBlock)
    assert isinstance(condition, PythonBlock)
    assert _orders(loop.body) == set()
    assert loop.body.predecessors(running.id) == {value.id}
    assert loop.body.predecessors(count.id) == {argument.id}
    assert loop.body.predecessors(condition.id) == {running.id}


def test_effectful_blocks_keep_source_order() -> None:
    """Blocks touching module state chain in source order; a pure block orders by its data alone."""
    graph = _ir(programs.effects)
    names = [step.name for step in graph.steps]
    assert names == [
        'add_0',
        'python_block_1',
        'decrement_2',
        'python_block_3',
        'add_4',
        'python_block_5',
        'add_6',
        'add_7',
    ]
    assert _orders(graph) == {(1, 5), *((source, 7) for source in range(7))}
    assert graph.predecessors(3) == set()


_ORDERING_PRELUDE = """from aiida.engine import dataflow
from aiida.engine.processes.graphs.python_blocks import python_block_graph
from tests.engine.processes.graphs.programs.tasks import add, decrement

OFFSET = 1
EVENTS: list[str] = []


def offset(value: int) -> int:
    EVENTS.append('offset')
    return value + OFFSET


@python_block_graph
def workflow(value: int) -> int:
    values: list[int] = [value]
    with dataflow():
        first = add(x=value, y=value)
        {early}
        second = decrement(value=value)
        {late}
        third = add(x=later, y=second)
    result = add(x=first, y=third)
    return result
"""


def _write_module(tmp_path, monkeypatch, name: str, source: str) -> t.Any:
    (tmp_path / f'{name}.py').write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(name)


@pytest.mark.parametrize(
    ('early', 'late', 'ordered'),
    [
        pytest.param('EVENTS.append(str(first))', 'later: int = abs(value) * 2', False, id='pure'),
        pytest.param('EVENTS.append(str(first))', 'later: int = offset(value)', True, id='module-helper'),
        pytest.param('EVENTS.append(str(first))', 'later: int = value + OFFSET', True, id='module-constant'),
        pytest.param('EVENTS.append(str(first))', 'import math; later: int = math.floor(value)', True, id='import'),
        pytest.param('values.append(first)', 'later: int = len(values)', True, id='mutable-state'),
        pytest.param('values.append(first)', 'later: int = value', False, id='scalar-state'),
    ],
)
def test_dataflow_block_ordering(tmp_path, monkeypatch, early: str, late: str, ordered: bool) -> None:
    """An effectful block waiting on a task holds back a later effectful block, never a pure one."""
    name = f'dataflow_ordering_{abs(hash((early, late)))}'
    module = _write_module(tmp_path, monkeypatch, name, _ORDERING_PRELUDE.format(early=early, late=late))
    graph = _ir(module.workflow)
    _setup, early_block, late_block = [step.id for step in graph.steps if isinstance(step, PythonBlock)]
    assert ((early_block, late_block) in _orders(graph)) is ordered


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'inputs', 'expected'),
    [
        (programs.sequential, {'value': 3}, 12),
        (programs.parallel, {'value': 3}, 12),
        (programs.sequential_tasks, {'value': 3}, 8),
        (programs.parallel_tasks, {'value': 3}, 8),
        (programs.fences, {'value': 3}, 17),
        (programs.empty, {'value': 3}, 4),
        (programs.loop, {'value': 3, 'running': True}, 0),
        (programs.branch_in_block, {'value': 3, 'flag': True}, 10),
        (programs.branch_in_block, {'value': 3, 'flag': False}, 11),
        (programs.loop_in_block, {'value': 2, 'count': 0, 'start': 1, 'running': True}, 11),
        (programs.arm_in_block, {'value': 3, 'flag': True}, 11),
        (programs.arm_in_block, {'value': 3, 'flag': False}, 11),
        (programs.block_in_arm, {'value': 3, 'flag': True}, 9),
        (programs.block_in_arm, {'value': 3, 'flag': False}, 6),
        (programs.graph_in_block, {'value': 3}, 12),
    ],
)
def test_dataflow_execution(declaration, inputs, expected) -> None:
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_effectful_blocks_execute_in_source_order() -> None:
    programs.EVENTS.clear()
    outputs, node = run_get_node(programs.effects, value=3)
    assert node.is_finished_ok
    assert programs.EVENTS == ['first:6']
    assert outputs['result'].value == 15


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(programs.invalid_binding, 'only `with dataflow():` is supported here', id='binding'),
        pytest.param(programs.invalid_return, 'a `dataflow` block cannot return', id='return'),
    ],
)
def test_invalid_dataflow_blocks(declaration, message: str) -> None:
    with pytest.raises(GraphLanguageError, match=re.escape(message)):
        declaration.build()


@pytest.mark.parametrize(
    'header',
    [
        pytest.param('with dataflow(value):', id='arguments'),
        pytest.param("with open('/dev/null'):", id='other-context-manager'),
        pytest.param('with dataflow(), dataflow():', id='several-items'),
    ],
)
def test_invalid_dataflow_headers(tmp_path, monkeypatch, header: str) -> None:
    """Ill-typed headers live in temporary modules, so they never reach the shared programs module."""
    source = f"""from aiida.engine import dataflow
from aiida.engine.processes.graphs.python_blocks import python_block_graph
from tests.engine.processes.graphs.programs.tasks import add


@python_block_graph
def workflow(value: int) -> int:
    {header}
        result = add(x=value, y=value)
    return result
"""
    module = _write_module(tmp_path, monkeypatch, f'dataflow_header_{abs(hash(header))}', source)
    with pytest.raises(GraphLanguageError, match='only `with dataflow\\(\\):` is supported here'):
        module.workflow.build()


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(programs.nested_block, id='block'),
        pytest.param(programs.nested_block_in_loop, id='loop-in-block'),
        pytest.param(programs.nested_block_in_arm, id='branch-in-block'),
    ],
)
def test_nested_dataflow_block_rejected(declaration: PythonBlockGraphHandle[t.Any, t.Any]) -> None:
    """Compilation rejects a block opened inside another block and reports the line of the enclosing block."""
    lines, start = inspect.getsourcelines(declaration.function)
    opened = start + next(index for index, line in enumerate(lines) if 'with dataflow():' in line)
    with pytest.raises(GraphLanguageError) as caught:
        declaration.build()
    assert str(caught.value) == (
        f'Experimental Python blocks: already inside `dataflow()` (opened at line {opened}); '
        'a nested block has no effect, because the enclosing block covers its call sites; '
        'remove the inner `with dataflow():`.'
    )


def test_dataflow_cannot_execute_directly() -> None:
    with pytest.raises(GraphLanguageError, match='graph declaration'):
        dataflow()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_function_tasks_submit_inside_dataflow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both independent tasks of a block are dispatched before either finishes."""
    process = GraphProcess(inputs=programs.parallel_tasks.get_launch_inputs(value=1))
    submitted: list[str] = []
    executed: list[str] = []

    class _Node:
        def __init__(self, pk: int) -> None:
            self.pk = pk

    pks = iter([101, 102])

    def submit(_process_class: object, **inputs: t.Any) -> _Node:
        submitted.append(inputs['metadata']['call_link_label'])
        return _Node(next(pks))

    def execute_in_process(start: t.Any, *_args: object, **_kwargs: object) -> None:
        executed.append(start.call_link_label)

    monkeypatch.setattr(process, 'submit', submit)
    monkeypatch.setattr(process, '_execute_in_process', execute_in_process)
    try:
        assert isinstance(process._do_step(), Wait)
        assert submitted == ['add_0', 'decrement_1']
        assert executed == []
        assert set(process._run_state.pending.values()) == {101, 102}
        assert process._run_state.done == {}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_function_tasks_run_in_process_outside_dataflow() -> None:
    process = GraphProcess(inputs=programs.sequential_tasks.get_launch_inputs(value=1))
    try:
        assert isinstance(process._do_step(), Continue)
        assert _done_names(process) == {'add_0'}
        assert isinstance(process._do_step(), Continue)
        assert _done_names(process) == {'add_0', 'decrement_1'}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_run_submits_dataflow_function_tasks(runner, monkeypatch: pytest.MonkeyPatch) -> None:
    """Under `run()`, dataflow function tasks launch as persisted children; the trailing task runs unpersisted."""
    saved: list[tuple[str, str]] = []
    persister = AiidaCheckpointPersister()
    save_checkpoint = persister.save_checkpoint

    def record(process, *args, **kwargs):
        if isinstance(process, TaskProcess):
            saved.append((process.metadata.call_link_label, process.state.value))
        return save_checkpoint(process, *args, **kwargs)

    monkeypatch.setattr(persister, 'save_checkpoint', record)
    monkeypatch.setattr(runner, '_persister', persister)
    process = GraphProcess(inputs=programs.parallel_tasks.get_launch_inputs(value=3), runner=runner)
    try:
        process.execute()
        assert process.node.is_finished_ok
        assert process.outputs['result'].value == 8
        assert sorted(saved) == [
            ('add_0', 'created'),
            ('add_0', 'running'),
            ('decrement_1', 'created'),
            ('decrement_1', 'running'),
        ]
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_run_interleaves_dataflow_graphs() -> None:
    """Under `run()`, called graphs of a dataflow stage yield to each other after every in-process task."""
    _, node = run_get_node(programs.parallel, value=3)
    assert node.is_finished_ok
    tasks = sorted(
        (link.node.pk, graph.base.links.get_incoming(link_type=LinkType.CALL).one().link_label, link.link_label)
        for graph in node.called
        if isinstance(graph, GraphNode)
        for link in graph.base.links.get_outgoing(link_type=LinkType.CALL).all()
    )
    assert [(graph, task) for _, graph, task in tasks] == [
        ('chain_1', 'add_0'),
        ('chain_3', 'add_0'),
        ('chain_1', 'add_1'),
        ('chain_3', 'add_1'),
    ]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'children', 'expected'),
    [
        pytest.param(programs.parallel_tasks, {'add_0', 'decrement_1'}, 8, id='tasks'),
        pytest.param(programs.parallel, {'chain_1', 'chain_3'}, 12, id='graphs'),
    ],
)
def test_restore_with_parallel_children_in_flight(declaration, children: set[str], expected: int) -> None:
    """A checkpoint taken while a block's children run restores their watches and finishes once."""
    process = GraphProcess(inputs=declaration.get_launch_inputs(value=3))
    restored = None
    try:
        # The process scope links submitted children to the graph, as the engine's step does.
        with process._process_scope():
            while not isinstance(process._do_step(), Wait):
                pass
        run = process._run_state
        assert {run.graph.step(step_id).name for [(step_id, _)] in run.pending} == children
        assert run.done == {}
        state = run.to_dict()
        pending = set(run.pending.values())
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.to_dict() == state
        assert restored._run_state.step().starts == []
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == expected
        calls = restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        assert {call.link_label for call in calls} == {*children, restored._graph.steps[-1].name}
        assert pending <= {call.node.pk for call in calls}
        assert len(calls) == len(children) + 1
    finally:
        if restored is not None:
            restored.close()
        process.close()


def test_dataflow_value_wiring_survives_roundtrip() -> None:
    graph = _ir(programs.parallel_tasks)
    first, second, final = graph.steps
    assert [step.parallel for step in graph.steps] == [True, True, False]
    assert {edge for edge in graph.dependencies if isinstance(edge, Dependency) and edge.target == final.id} == {
        Dependency(first.id, final.id, 'result', 'x'),
        Dependency(second.id, final.id, 'result', 'y'),
    }
