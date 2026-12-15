###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Black-box Python compilation, process checkpoints, and hidden-launch policy."""

import importlib
import inspect
import sys
import textwrap
import traceback
import typing as t

import pytest

from aiida.common.exceptions import GraphError, GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.common.links import LinkType
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.expressions import Literal
from aiida.engine.processes.graphs.ir import BranchControl, Dependency, Endpoint, GraphIR, PythonBlock, Source, StepId
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.states import Continue
from aiida.orm import ProcessNode, QueryBuilder
from tests.engine.processes.graphs.programs import python_blocks as programs

pytestmark = pytest.mark.presto


def test_build_without_execution():
    programs.EVENTS.clear()
    graph = _ir(programs.straight)
    assert programs.EVENTS == []
    assert [step.kind for step in graph.steps] == ['python_block', 'process', 'python_block']
    assert GraphIR.from_dict(graph.to_dict()).to_dict() == graph.to_dict()
    first = graph.steps[0]
    assert isinstance(first, PythonBlock)
    assert tuple(name for name, _ in first.output_declaration.fields) == ('prepared',)
    assert 'lambda' in first.source
    assert 'for index' in first.source


@pytest.mark.parametrize('name', ['nested'])
def test_unsupported_tracked_shapes(name):
    with pytest.raises(GraphLanguageError, match='top-level assignments'):
        getattr(programs, name).build()


def test_mypy_valid_module_without_running_body():
    programs.EVENTS.clear()
    programs.straight.validate()
    assert programs.EVENTS == []


def _validation_graph(
    tmp_path,
    monkeypatch,
    name: str,
    *,
    body: str,
    returns: str = 'int',
    parameter: str = 'value: int',
    task_parameter: str = 'value: int',
    helper_body: str | None = None,
):
    untyped_helper = (
        f'\n\ndef untyped_helper(value):\n{textwrap.indent(helper_body, "    ")}\n' if helper_body is not None else ''
    )
    dependency = (
        'import typing as t\nif t.TYPE_CHECKING:\n    import missing_python_block_dependency\n'
        if name == 'missing_import'
        else ''
    )
    source = f"""{dependency}from aiida.engine import task
from aiida.engine.processes.graphs.python_blocks import python_block_graph


def prepare(value: int) -> int:
    return value * 2


{untyped_helper}

@task
def increment({task_parameter}) -> int:
    return value + 1


@python_block_graph
def workflow({parameter}) -> {returns}:
{textwrap.indent(body, '    ')}
"""
    module_name = f'python_block_validation_{name}'
    (tmp_path / f'{module_name}.py').write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module(module_name)
    return t.cast(PythonBlockGraphHandle[..., object], module.workflow)


def _ir(handle: PythonBlockGraphHandle[t.Any, t.Any]) -> GraphIR:
    """Return the privately cached template of a built handle for white-box assertions."""
    template = handle.build()._template
    assert template is not None
    return template


@pytest.mark.parametrize(
    'name,body,returns,message',
    [
        (
            'wrong_call',
            "prepared: int = prepare('wrong')\nresult = increment(value=prepared)\nreturn result",
            'int',
            'Argument 1 to "prepare" has incompatible type',
        ),
        ('wrong_task', "result = increment(value='wrong')\nreturn result", 'int', 'Argument.*incompatible type'),
        ('wrong_return', 'result = increment(value=value)\nreturn result', 'str', 'Incompatible return value type'),
        (
            'missing_import',
            'prepared: int = missing_python_block_dependency.prepare(value)\n'
            'result = increment(value=prepared)\nreturn result',
            'int',
            'Cannot find implementation or library stub for module named "missing_python_block_dependency"',
        ),
    ],
)
def test_mypy_reports_graph_internal_errors(tmp_path, monkeypatch, name, body, returns, message):
    graph = _validation_graph(tmp_path, monkeypatch, name, body=body, returns=returns)
    with pytest.raises(GraphTypeCheckError, match=message) as exception:
        graph.validate()
    if name != 'missing_import':
        assert 'Cannot find implementation' not in str(exception.value)
    if name in ('wrong_call', 'wrong_return'):
        assert str(exception.value).count('error:') == 1


def test_graph_boundary_annotations_required(tmp_path, monkeypatch):
    graph = _validation_graph(
        tmp_path,
        monkeypatch,
        'missing_annotation',
        parameter='value',
        body='result = increment(value=value)\nreturn result',
    )
    with pytest.raises(GraphLanguageError, match='graph parameters require annotations'):
        graph.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('saved_after', [1, 2, 3])
def test_restore_does_not_repeat_completed_blocks_or_task(saved_after):
    programs.EVENTS.clear()
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.straight.get_launch_inputs(value=4)))
    restored = None
    try:
        for _ in range(saved_after):
            assert isinstance(process._do_step(), Continue)
        state = process._run_state.to_dict()
        assert state['passed']['0'] == {'prepared': 16}
        assert isinstance(state['passed']['0']['prepared'], int)
        completed = process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        assert len(completed) == (0 if saved_after == 1 else 1)
        task_pk = completed[0].node.pk if completed else None
        expected = ['prepare'] if saved_after < 3 else ['prepare', 'final:17:16']
        assert programs.EVENTS == expected
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.to_dict() == state
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 17
        calls = restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        assert len(calls) == 1
        if task_pk is not None:
            assert calls[0].node.pk == task_pk
        assert restored.outputs['result'].creator.pk == calls[0].node.pk
        assert programs.EVENTS == ['prepare', 'final:17:16']
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('name,kind', [('hidden_call', 'task'), ('hidden_graph_call', 'graph')])
def test_hidden_handle_rejected(name, kind):
    process = t.cast(GraphProcess, GraphProcess(inputs=getattr(programs, name).get_launch_inputs(value=4)))
    try:
        with pytest.raises(GraphError, match=f'declares a {kind}'):
            process._do_step()
        assert process.node.base.links.get_outgoing(link_type=LinkType.CALL).all() == []
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('launch', ['task_run', 'engine_run', 'submit'])
def test_hidden_launch_rejected_before_creation_and_scope_reset(launch):
    process = t.cast(
        GraphProcess, GraphProcess(inputs=programs.launch_in_helper.get_launch_inputs(value=1, mode=launch))
    )
    try:
        before = QueryBuilder().append(ProcessNode).count()
        with pytest.raises(GraphRuntimeError, match=r'hidden engine launch.*explicit top-level'):
            process._do_step()
        assert QueryBuilder().append(ProcessNode).count() == before
        assert programs.increment.run(value=1) == 2
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_plain_control_flow_between_two_tasks():
    programs.EVENTS.clear()
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.several_blocks.get_launch_inputs(value=4)))
    try:
        process.execute()
        assert process.node.is_finished_ok
        assert process.outputs['result'].value == 43
        assert programs.EVENTS == ['prepare', 'second:43']
        assert len(process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()) == 2
    finally:
        process.close()


@pytest.mark.parametrize(
    'name,message',
    [
        ('crossing_for', 'tracked calls must be top-level'),
        ('crossing_try', 'unsupported statement `Try`'),
    ],
)
def test_boundary_restrictions(name, message):
    with pytest.raises(GraphLanguageError, match=message):
        getattr(programs, name).build()


@pytest.mark.parametrize('name', ['missing_local_annotation', 'mutable_alias'])
def test_unannotated_live_locals_infer_with_tier2(name):
    handle = PythonBlockGraphHandle(getattr(programs, name).function)
    assert handle.build() is handle


@pytest.mark.parametrize('name', ['missing_local_annotation', 'mutable_alias'])
def test_unannotated_live_locals_reject_without_tier2(name, monkeypatch):
    monkeypatch.setitem(sys.modules, 'mypy', None)
    handle = PythonBlockGraphHandle(getattr(programs, name).function)
    with pytest.raises(GraphLanguageError, match='needs an explicit'):
        handle.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_runtime_live_annotation_enforced():
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.broken_live_value.get_launch_inputs(value=4)))
    try:
        with pytest.raises(GraphRuntimeError, match='live value `prepared` violates its state annotation'):
            process._do_step()
        assert process.node.base.links.get_outgoing(link_type=LinkType.CALL).all() == []
        assert programs.increment.run(value=1) == 2
    finally:
        process.close()


@pytest.mark.usefixtures('skip_source_check')
def test_block_traceback_points_at_declaring_file():
    """A block failure names the graph file and line, not the synthetic block module."""
    template = programs.exploding.build()._require_template()
    run = GraphRun(template, given={'value': 1})
    with pytest.raises(ValueError, match='block boom') as excinfo:
        run.step()
    source, start = inspect.getsourcelines(programs.exploding.function)
    expected = next(number for number, line in enumerate(source, start) if 'block boom' in line)
    frames = traceback.extract_tb(excinfo.value.__traceback__)
    assert frames[-1].filename == inspect.getsourcefile(programs.exploding.function)
    assert frames[-1].lineno == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('saved_after', [1, 3])
def test_block_checkpoint_request_propagates_without_collapsing_region(saved_after):
    """Exercise the existing region scheduler, not support for region source syntax."""
    programs.EVENTS.clear()
    body = _ir(programs.straight)
    region_id = StepId(0)
    region = BranchControl(
        id=region_id,
        name='region',
        body=body,
        otherwise=body,
        predicate=Literal(value=True),
    )
    graph = GraphIR(
        steps=(region,),
        input_declaration=body.input_declaration,
        dependencies=(Dependency(Source.GRAPH_INPUT, region_id, 'value', 'value'),),
        outputs={'result': Endpoint('result', region_id)},
    )
    process = t.cast(GraphProcess, GraphProcess(inputs=GraphProcess._launch_inputs(graph, {'value': 4})))
    restored = None
    try:
        for _ in range(saved_after):
            assert isinstance(process._do_step(), Continue)
        assert process._run_state.passed == {}
        assert region_id in process._run_state.bodies
        state = process._run_state.to_dict()
        assert state['bodies']['0']['passed']['0'] == {'prepared': 16}
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.to_dict() == state
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 17
        assert programs.EVENTS == ['prepare', 'final:17:16']
        assert len(restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all()) == 1
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'name,value,limit,expected,events',
    [
        (
            'mixed',
            0,
            5,
            7,
            ['check:0:5', 'iteration:2', 'check:2:5', 'iteration:4', 'check:4:5', 'iteration:6', 'check:6:5'],
        ),
        ('mixed', 1, 3, 5, ['check:1:3', 'iteration:2', 'check:2:3', 'iteration:4', 'check:4:3']),
        ('mixed', 5, 5, 6, ['check:5:5']),
        ('two_arms', 2, None, 5, []),
        ('two_arms', -2, None, -1, []),
        ('one_arm', 2, None, 4, []),
        ('one_arm', -2, None, 1, []),
    ],
)
def test_nested_control_execution(name, value, limit, expected, events):
    programs.EVENTS.clear()
    arguments = {'value': value}
    if limit is not None:
        arguments['limit'] = limit
    handle = getattr(programs, name)
    graph = _ir(handle)
    assert GraphIR.from_dict(graph.to_dict()).to_dict() == graph.to_dict()
    assert programs.EVENTS == []
    process = t.cast(GraphProcess, GraphProcess(inputs=handle.get_launch_inputs(**arguments)))
    try:
        process.execute()
        assert process.node.is_finished_ok
        assert process.outputs['result'].value == expected
        assert programs.EVENTS == events
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('saved_after', range(1, 14))
def test_restore_nested_control_at_each_transition(saved_after):
    programs.EVENTS.clear()
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.mixed.get_launch_inputs(value=1, limit=3)))
    restored = None
    try:
        for _ in range(saved_after):
            assert isinstance(process._do_step(), Continue)
        state = process._run_state.to_dict()
        calls = process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        saved_tasks = {entry.node.pk for entry in calls}
        saved_events = programs.EVENTS.copy()
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.to_dict() == state
        assert programs.EVENTS == saved_events
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 5
        assert programs.EVENTS == ['check:1:3', 'iteration:2', 'check:2:3', 'iteration:4', 'check:4:3']
        calls = restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        assert len(calls) == 4
        assert saved_tasks <= {entry.node.pk for entry in calls}
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.parametrize(
    'body,message',
    [
        ('if value > 0:\n    result = increment(value=value)\nreturn result', 'not bound on every preceding path'),
        ('while value > 0:\n    result = increment(value=value)\n    value -= 1\nreturn result', 'zero iterations'),
        (
            'while value > 0:\n    value = increment(value=value)\n    break\nreturn value',
            'unsupported statement `Break`',
        ),
        (
            'while value > 0:\n    value = increment(value=value)\n    continue\nreturn value',
            'unsupported statement `Continue`',
        ),
        (
            'if value > 0:\n    value = increment(value=value)\n    return value\nreturn value',
            'unsupported statement `Return`',
        ),
        ('while value > 0:\n    value = increment(value=value)\nelse:\n    value += 1\nreturn value', 'while/else'),
        ('while increment(value=value):\n    value += 1\nreturn value', 'top-level assignments'),
    ],
)
def test_control_scoping_and_abrupt_exit_rejected(tmp_path, monkeypatch, body, message):
    handle = _validation_graph(tmp_path, monkeypatch, f'unsupported_control_{abs(hash(body))}', body=body)
    with pytest.raises(GraphLanguageError, match=message):
        handle.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_nested_subgraphs_execute_and_retain_calls():
    from aiida.engine.launch import run_get_node
    from aiida.orm import GraphNode

    programs.EVENTS.clear()
    ir = _ir(programs.grandparent)
    assert ir.steps[0].kind == 'graph'
    assert GraphIR.from_dict(ir.to_dict()).to_dict() == ir.to_dict()
    assert programs.EVENTS == []
    outputs, node = run_get_node(programs.grandparent, value=1)
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert programs.EVENTS == ['child:1', 'parent:1:3', 'child:3', 'parent:2:7']
    calls = node.base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
    assert len(calls) == 1
    assert isinstance(calls[0], GraphNode)
    inner = calls[0].base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
    assert len(inner) == 2
    assert all(isinstance(child, GraphNode) and child.is_finished_ok for child in inner)
    assert outputs['result'].creator.pk == inner[-1].outputs.result.creator.pk


def test_recursive_subgraph_rejected_and_build_guard_reset():
    for _ in range(2):
        with pytest.raises(GraphLanguageError, match='recursive graph calls'):
            programs.recursive.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('position', ['block', 'task', 'child', 'iteration'])
def test_fresh_interpreter_restores_graph_tree(aiida_profile, tmp_path, position):
    import subprocess
    import sys

    command = [sys.executable, '-m', 'tests.engine.processes.graphs.programs.python_block_restore', aiida_profile.name]
    saved = subprocess.run(
        [*command, 'save', str(tmp_path), position],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        start_new_session=True,
    )
    assert saved.returncode == 0, saved.stdout + saved.stderr
    assert 'SAVED' in saved.stdout
    restored = subprocess.run(
        [*command, 'resume', str(tmp_path), position],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        start_new_session=True,
    )
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert 'RESTORED result=7' in restored.stdout
    print(saved.stdout + restored.stdout)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'value,expected,events', [(1, 15, ['first', 'second', 'child:7']), (-10, -5, ['first', 'second'])]
)
def test_boundary_argument_order_defaults_and_positional_calls(value, expected, events):
    from aiida.engine.launch import run_get_node

    programs.EVENTS.clear()
    programs.call_arguments.build()
    assert programs.EVENTS == []
    outputs, node = run_get_node(programs.call_arguments, value=value)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert programs.EVENTS == events


@pytest.mark.parametrize(
    'body,message',
    [
        (
            'result = increment()\nreturn result',
            r"task 'increment' is missing required inputs: \['value'\]; pass them as call arguments",
        ),
        (
            'result = increment(value, value=value)\nreturn result',
            "one port takes one value; duplicate input 'value'; pass it once",
        ),
        ('result = increment(*[value])\nreturn result', 'starred'),
        ('result = increment(value=(value := 2))\nreturn result', 'assignment expressions'),
    ],
)
def test_invalid_boundary_argument_shapes(tmp_path, monkeypatch, body, message):
    handle = _validation_graph(tmp_path, monkeypatch, f'bad_arguments_{abs(hash(body))}', body=body)
    with pytest.raises(GraphLanguageError, match=message):
        handle.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_argument_expression_checkpoint_does_not_repeat_evaluation():
    programs.EVENTS.clear()
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.call_arguments.get_launch_inputs(value=1)))
    restored = None
    try:
        assert isinstance(process._do_step(), Continue)
        assert programs.EVENTS == ['first', 'second']
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 15
        assert programs.EVENTS == ['first', 'second', 'child:7']
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_blocking_helper_stalls_runner_heartbeat():
    import asyncio
    import time

    from aiida.engine.runners import Runner

    ticks = []
    runner = Runner(communicator=None)
    process = t.cast(
        GraphProcess, GraphProcess(inputs=programs.blocks_event_loop.get_launch_inputs(value=1), runner=runner)
    )

    async def heartbeat():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    async def probe():
        heartbeat_task = runner.loop.create_task(heartbeat())
        try:
            await asyncio.sleep(0.03)
            before = time.monotonic()
            assert isinstance(process._do_step(), Continue)
            after = time.monotonic()
            await asyncio.sleep(0.03)
            assert after - before >= 0.18
            assert any(tick < before for tick in ticks)
            assert any(tick > after for tick in ticks)
            assert not any(before <= tick <= after for tick in ticks)
            print(f'BLOCKING helper elapsed={after - before:.3f}s; no heartbeat during block')
        finally:
            heartbeat_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await heartbeat_task

    try:
        runner.run_until_complete(runner.loop.create_task(probe()))
    finally:
        process.close()
        runner.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_block_local_cannot_fall_back_to_shadowed_module_global(tmp_path, monkeypatch):
    handle = _validation_graph(
        tmp_path,
        monkeypatch,
        'shadowed_global',
        body='prepared: int = shadowed\nshadowed: int = value\nresult = increment(value=prepared)\nreturn result',
    )
    handle.function.__globals__['shadowed'] = 99
    with pytest.raises(GraphTypeCheckError, match='used before definition'):
        handle.get_launch_inputs(value=1)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_conditional_unbound_local_cannot_read_module_global(tmp_path, monkeypatch):
    handle = _validation_graph(
        tmp_path,
        monkeypatch,
        'conditional_shadowed_global',
        body='if value < 0:\n    shadowed: int = value\nprepared: int = shadowed\n'
        'result = increment(value=prepared)\nreturn result',
    )
    handle.function.__globals__['shadowed'] = 99
    process = t.cast(GraphProcess, GraphProcess(inputs=handle.get_launch_inputs(value=1)))
    try:
        with pytest.raises(UnboundLocalError):
            process._do_step()
    finally:
        process.close()


def test_lambda_cannot_read_unbound_local_through_module_global(tmp_path, monkeypatch):
    handle = _validation_graph(
        tmp_path,
        monkeypatch,
        'lambda_shadowed_global',
        body='temporary = lambda: shadowed\nprepared: int = temporary()\n'
        'result = increment(value=prepared)\nshadowed: int = value\nreturn result',
    )
    handle.function.__globals__['shadowed'] = 99
    with pytest.raises(GraphLanguageError, match='local `shadowed` is not bound'):
        handle.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'name,value,limit,expected',
    [
        ('crossing_if', 1, None, 2),
        ('crossing_if', 6, None, 6),
        ('crossing_loop', 1, None, 5),
        ('crossing_loop', 6, None, 6),
        ('condition_from_task', 0, 3, 5),
        ('condition_from_task', 4, 3, 5),
    ],
)
def test_skipped_controls_and_task_updated_condition(name, value, limit, expected):
    from aiida.engine.launch import run_get_node

    inputs = {'value': value}
    if limit is not None:
        inputs['limit'] = limit
    outputs, node = run_get_node(getattr(programs, name), **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('saved_after', [0, 1, 2, 3, 4, 5, 6, 7, 8])
def test_mutable_state_aliases_survive_engine_checkpoint(saved_after):
    """Nested regions and scalar child-process boundaries share the enclosing live state."""
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.mutable_state.get_launch_inputs(value=1)))
    restored = None
    try:
        for _ in range(saved_after):
            assert isinstance(process._do_step(), Continue)
        if saved_after:
            initial = process._run_state.to_dict()['passed']['0']
            assert initial['values'] is initial['alias']
            assert initial['captured']['values'] is initial['alias']
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        if saved_after:
            initial = restored._run_state.to_dict()['passed']['0']
            assert initial['values'] is initial['alias']
            assert initial['captured']['values'] is initial['alias']
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 5
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('kind', ['cycle', 'subclass', 'member'])
def test_unsafe_mutable_state_rejected_before_task(kind):
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.invalid_mutable_state.get_launch_inputs(kind=kind)))
    try:
        with pytest.raises(GraphRuntimeError, match='live value `values` violates its state annotation'):
            process._do_step()
        assert process.node.called == []
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_mutated_capture_is_validated_without_reassignment():
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.invalid_mutation.get_launch_inputs(value=1)))
    try:
        assert isinstance(process._do_step(), Continue)
        assert isinstance(process._do_step(), Continue)
        with pytest.raises(GraphRuntimeError, match='live value `values` violates its state annotation'):
            process._do_step()
        assert len(process.node.called) == 1
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_mutable_state_uninterrupted():
    from aiida.engine import run

    assert run(programs.mutable_state, value=1)['result'].value == 5


@pytest.mark.parametrize('annotation', ['list', 'dict[int, int]', 'list[object]', 'tuple[int, ...]'])
def test_unsupported_mutable_state_annotation(tmp_path, monkeypatch, annotation):
    graph = _validation_graph(
        tmp_path,
        monkeypatch,
        'unsupported_state_' + annotation.split('[')[0],
        body=f'values: {annotation} = []\nfirst = increment(value=value)\n'
        'prepared: int = len(values) + first\nresult = increment(value=prepared)\nreturn result',
    )
    with pytest.raises(GraphLanguageError, match='live local `values` needs an explicit supported state annotation'):
        graph.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('launcher', ['run', 'submit'])
def test_cold_launch_checks_source_before_body_or_dispatch(tmp_path, monkeypatch, started_daemon_client, launcher):
    from aiida import engine

    handle = _validation_graph(
        tmp_path,
        monkeypatch,
        f'cold_{launcher}',
        body="prepared: int = prepare('wrong')\nresult = increment(value=prepared)\nreturn result",
    )
    before = QueryBuilder().append(ProcessNode).count()
    with pytest.raises(GraphTypeCheckError, match='incompatible type'):
        getattr(engine, launcher)(handle, value=1)
    assert QueryBuilder().append(ProcessNode).count() == before


@pytest.mark.usefixtures('aiida_profile_clean')
def test_successful_validated_ir_is_shared_by_build_validate_and_launch(monkeypatch):
    from aiida.engine import run
    from aiida.engine.processes.graphs import python_blocks

    handle = PythonBlockGraphHandle(programs.straight.function)
    checker_calls = []
    build_calls = []
    check_source = python_blocks.collect_static_check
    compile_blocks = python_blocks._compile_blocks

    def checked(function, *, config_file=None):
        checker_calls.append(function)
        return check_source(function, config_file=config_file)

    def compiled(function, *, inferred=None):
        build_calls.append(function)
        return compile_blocks(function, inferred=inferred)

    monkeypatch.setattr(python_blocks, 'collect_static_check', checked)
    monkeypatch.setattr(python_blocks, '_compile_blocks', compiled)
    _ir(handle)
    assert handle.validate() is None
    assert handle.build() is handle
    assert run(handle, value=1)['result'].value == 3
    assert run(handle, value=4)['result'].value == 17
    with pytest.raises(GraphError, match='value'):
        run(handle, value='wrong')
    assert len(checker_calls) == 1
    assert build_calls == [programs.straight.function]
    assert handle.validate() is None


def test_checker_failure_does_not_cache_success(monkeypatch):
    from aiida.engine.processes.graphs import python_blocks

    handle = PythonBlockGraphHandle(programs.straight.function)
    check_source = python_blocks.collect_static_check
    calls = []

    def checked(function, *, config_file=None):
        calls.append(function)
        if len(calls) == 1:
            msg = 'checker unavailable'
            raise GraphTypeCheckError(msg)
        return check_source(function, config_file=config_file)

    monkeypatch.setattr(python_blocks, 'collect_static_check', checked)
    with pytest.raises(GraphTypeCheckError, match='checker unavailable'):
        handle.build()
    handle.validate()
    _ir(handle)
    assert handle.build() is handle
    assert len(calls) == 2


def test_nested_graph_uses_each_successful_declaration_cache(monkeypatch):
    from aiida.engine.processes.graphs import python_blocks

    child = PythonBlockGraphHandle(programs.child.function)
    parent = PythonBlockGraphHandle(programs.parent.function)
    monkeypatch.setattr(programs, 'child', child)
    check_source = python_blocks.collect_static_check
    calls = []

    def checked(function, *, config_file=None):
        calls.append(function)
        return check_source(function, config_file=config_file)

    monkeypatch.setattr(python_blocks, 'collect_static_check', checked)
    assert parent.validate() is None
    _ir(parent)
    assert parent.build() is parent
    assert child.build() is child
    assert child.validate() is None
    assert len(calls) == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_untyped_helper_and_internal_unknowns_are_allowed(tmp_path, monkeypatch):
    from aiida.engine import run

    graph = _validation_graph(
        tmp_path,
        monkeypatch,
        'untyped_allowed',
        body='result = increment(value=untyped_helper(value))\nreturn result',
        helper_body='unused = []\nreturn value',
    )
    assert graph.validate() is None
    assert graph.build() is graph
    assert run(graph, value=2)['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
def test_untyped_wrong_actual_value_rejects_before_task_dispatch(tmp_path, monkeypatch):
    from aiida.engine import run
    from aiida.orm import QueryBuilder, TaskNode

    graph = _validation_graph(
        tmp_path,
        monkeypatch,
        'untyped_wrong_actual',
        body='result = increment(value=untyped_helper(value))\nreturn result',
        helper_body='return str(value)',
    )
    assert graph.validate() is None
    assert graph.build() is graph
    with pytest.raises(GraphRuntimeError, match='annotation'):
        run(graph, value=2)
    assert QueryBuilder().append(TaskNode).count() == 0


@pytest.mark.parametrize('boundary', ['graph', 'task'])
def test_missing_boundary_parameter_annotations_still_reject(tmp_path, monkeypatch, boundary):
    graph = _validation_graph(
        tmp_path,
        monkeypatch,
        f'missing_{boundary}_annotation',
        body='result = increment(value=value)\nreturn result',
        parameter='value' if boundary == 'graph' else 'value: int',
        task_parameter='value' if boundary == 'task' else 'value: int',
    )
    with pytest.raises(GraphLanguageError, match='annotations'):
        graph.validate()
