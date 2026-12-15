###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source-order stages and explicit dataflow scheduling."""

import json
from pathlib import Path

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.links import LinkType
from aiida.engine import dataflow
from aiida.engine.launch import run_get_node
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    GraphCall,
    GraphIR,
    LoopControl,
    OrderDependency,
    TaskCall,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.orm import GraphNode
from tests.engine.processes.graphs.programs import parity_dataflow as programs

pytestmark = pytest.mark.presto


def _done_names(process: GraphProcess) -> set[str]:
    """Return the call-site names of the completed executions of a graph process."""
    run = process._run_state
    return {run.graph.step(step_id).name for [(step_id, _)] in run.done}


@pytest.mark.parametrize(
    ('declaration', 'expected'), [(programs.sequential, ['chain']), (programs.parallel, ['chain', 'chain_2'])]
)
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_initial_ready_call_sites(declaration, expected) -> None:
    graph = declaration.build()._require_template()
    restored = GraphIR.from_dict(json.loads(json.dumps(graph.to_dict())))
    assert restored.dependencies == graph.dependencies
    run = GraphRun(restored, given={'value': 3})
    assert [start.call_link_label for start in run.step().starts] == expected


@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_dataflow_fences_and_value_dependencies() -> None:
    graph = programs.fences.build()._require_template()
    initial, first, second, dependent, final = graph.steps
    orders = {edge for edge in graph.dependencies if isinstance(edge, OrderDependency)}
    assert orders == {
        OrderDependency(source=initial.id, target=first.id),
        OrderDependency(source=initial.id, target=second.id),
        OrderDependency(source=first.id, target=final.id),
    }
    assert first.id in graph.predecessors(dependent.id)
    assert second.id not in graph.predecessors(dependent.id)
    assert graph.predecessors(final.id) == {first.id, second.id, dependent.id}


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
            {'branch_1.if.add': True, 'branch_1.else.add': True, 'add': True, 'add_2': False},
            id='branch',
        ),
        pytest.param(
            programs.loop_in_block,
            {'loop_1.add': True, 'loop_1.add_2': True, 'loop_1.is_positive': True, 'add': True, 'add_2': False},
            id='loop',
        ),
        pytest.param(
            programs.loop_in_branch_in_block,
            {
                'branch_1.if.loop_2_initial__is_positive': True,
                'branch_1.if.loop_2.add': True,
                'branch_1.if.loop_2.is_positive': True,
                'branch_1.else.add': True,
                'add': True,
                'add_2': False,
            },
            id='loop-in-branch',
        ),
        pytest.param(
            programs.arm_in_block,
            {
                'branch_1.if.add': True,
                'branch_1.if.add_2': True,
                'branch_1.else.add': True,
                'add': True,
                'add_2': False,
            },
            id='arm-in-block',
        ),
        pytest.param(
            programs.block_in_arm,
            {
                'branch_1.if.add': True,
                'branch_1.if.add_2': True,
                'branch_1.if.add_3': False,
                'branch_1.else.add': False,
            },
            id='block-in-arm',
        ),
        pytest.param(
            programs.parallel,
            {'chain.add': False, 'chain.add_2': False, 'chain_2.add': False, 'chain_2.add_2': False, 'add': False},
            id='called-graph',
        ),
        pytest.param(
            programs.graph_in_block,
            {
                'parallel_tasks.add': True,
                'parallel_tasks.add_2': True,
                'parallel_tasks.add_3': False,
                'add': True,
                'add_2': False,
            },
            id='called-graph-with-block',
        ),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_dataflow_reaches_nested_bodies(declaration, expected) -> None:
    """Branch arms and loop bodies inside `dataflow()` belong to the block; called graph bodies do not."""
    graph = declaration.build()._require_template()
    restored = GraphIR.from_dict(json.loads(json.dumps(graph.to_dict())))
    assert _task_calls(restored) == expected


@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_dataflow_loop_body_keeps_only_value_dependencies() -> None:
    """A loop body inside `dataflow()` orders its steps by value dependencies alone."""
    (loop, *_) = programs.loop_in_block.build()._require_template().steps
    assert isinstance(loop, LoopControl)
    value, count, running = loop.body.steps
    assert not any(isinstance(edge, OrderDependency) for edge in loop.body.dependencies)
    assert loop.body.predecessors(running.id) == {value.id}
    assert loop.body.predecessors(count.id) == set()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'inputs', 'expected'),
    [
        (programs.sequential, {'value': 3}, 12),
        (programs.parallel, {'value': 3}, 12),
        (programs.sequential_tasks, {'value': 3}, 9),
        (programs.parallel_tasks, {'value': 3}, 9),
        (programs.empty, {'value': 3}, 4),
        (programs.loop, {'value': 3, 'running': True}, 0),
        (programs.branch_in_block, {'value': 3, 'flag': True}, 10),
        (programs.loop_in_block, {'value': 2, 'count': 0, 'start': 1, 'running': True}, 11),
        (programs.loop_in_branch_in_block, {'value': 2, 'start': 1, 'flag': True}, 11),
        (programs.loop_in_branch_in_block, {'value': 2, 'start': 1, 'flag': False}, 14),
        (programs.arm_in_block, {'value': 3, 'flag': True}, 11),
        (programs.arm_in_block, {'value': 3, 'flag': False}, 11),
        (programs.block_in_arm, {'value': 3, 'flag': True}, 9),
        (programs.block_in_arm, {'value': 3, 'flag': False}, 6),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_dataflow_execution(declaration, inputs, expected) -> None:
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.parametrize('declaration', [programs.invalid_arguments, programs.invalid_binding, programs.invalid_return])
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_invalid_dataflow_blocks(declaration) -> None:
    with pytest.raises(GraphLanguageError, match='dataflow'):
        declaration.build()


@pytest.mark.parametrize(
    ('declaration', 'line', 'column', 'opened'),
    [
        pytest.param(programs.nested_block, 116, 9, 114, id='block'),
        pytest.param(programs.nested_block_in_loop, 125, 13, 123, id='loop-in-block'),
        pytest.param(programs.nested_block_in_loop_arm, 136, 17, 133, id='loop-in-branch-in-block'),
        pytest.param(programs.nested_block_in_arm, 200, 13, 198, id='branch-in-block'),
    ],
)
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_nested_dataflow_block_rejected(declaration: GraphHandle, line: int, column: int, opened: int) -> None:
    """Lowering rejects a block opened inside another block and reports the line of the enclosing block."""
    text = Path(programs.__file__).read_text(encoding='utf-8').splitlines()[line - 1]
    with pytest.raises(GraphLanguageError) as caught:
        declaration.build()
    assert str(caught.value) == (
        f'{programs.__file__}:{line}:{column}: {declaration.identifier}: '
        + f'already inside `dataflow()` (opened at line {opened}); a nested block has no effect, '
        + 'because the enclosing block covers its call sites; remove the inner `with dataflow():`'
        + f'\n    {text}\n    {" " * (column - 1)}^'
    )


def test_dataflow_cannot_execute_directly() -> None:
    with pytest.raises(GraphLanguageError, match='graph declaration'):
        dataflow()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_failed_graph_blocks_ordered_successor() -> None:
    outputs, node = run_get_node(programs.sequential_failure, value=3)
    assert node.exit_status == 400
    assert outputs == {}
    assert len(node.called) == 1
    assert node.called[0].is_failed


@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_parallel_flag_roundtrip() -> None:
    body = programs.parallel_tasks.build()._require_template()
    restored = GraphIR.from_dict(json.loads(json.dumps(body.to_dict())))
    assert [step.parallel for step in restored.steps] == [True, True, False]
    legacy = body.to_dict()
    for step in legacy['tasks']:
        step.pop('parallel', None)
    assert not any(step.parallel for step in GraphIR.from_dict(legacy).steps)


@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_stored_parallel_requires_boolean() -> None:
    data = programs.parallel_tasks.build()._require_template().to_dict()
    data['tasks'][0]['parallel'] = 1
    with pytest.raises(GraphTypeCheckError, match='boolean'):
        GraphIR.from_dict(data)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_function_tasks_submit_inside_dataflow(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiida.engine.processes.states import Wait

    process = GraphProcess(inputs=programs.parallel_tasks.get_launch_inputs(value=1))
    submitted: list[str] = []
    executed: list[str] = []

    class _Node:
        def __init__(self, pk: int) -> None:
            self.pk = pk

    pks = iter([101, 102])

    def submit(_process_class: object, **inputs: object) -> _Node:
        submitted.append(inputs['metadata']['call_link_label'])  # type: ignore[index]
        return _Node(next(pks))

    def execute_in_process(start: object, *_args: object, **_kwargs: object) -> None:
        executed.append(start.call_link_label)  # type: ignore[attr-defined]

    monkeypatch.setattr(process, 'submit', submit)
    monkeypatch.setattr(process, '_execute_in_process', execute_in_process)
    try:
        assert isinstance(process._do_step(), Wait)
        assert submitted == ['add', 'add_2']
        assert executed == []
        assert set(process._run_state.pending.values()) == {101, 102}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
def test_function_tasks_run_in_process_outside_dataflow() -> None:
    from aiida.engine.processes.states import Continue

    process = GraphProcess(inputs=programs.sequential_tasks.get_launch_inputs(value=1))
    try:
        assert isinstance(process._do_step(), Continue)
        assert _done_names(process) == {'add'}
        assert isinstance(process._do_step(), Continue)
        assert _done_names(process) == {'add', 'add_2'}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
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
        assert process.outputs['result'].value == 9
        assert sorted(saved) == [('add', 'created'), ('add', 'running'), ('add_2', 'created'), ('add_2', 'running')]
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.xfail(strict=True, reason='parity:dataflow')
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
        ('chain', 'add'),
        ('chain_2', 'add'),
        ('chain', 'add_2'),
        ('chain_2', 'add_2'),
    ]
