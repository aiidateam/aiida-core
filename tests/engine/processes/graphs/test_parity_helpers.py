###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Helper tasks: plain function calls within the graph step, without a process or a node."""

import json
import re
import typing as t

import pytest

from aiida import orm
from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError, GraphValidationError
from aiida.common.links import LinkType
from aiida.common.processes import ProcessState
from aiida.engine import GraphHandle, graph, run_get_node, task
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import GraphIR, PythonBlock
from aiida.engine.processes.graphs.port_declarations import LeafPortDeclaration
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.results import Result
from aiida.engine.processes.states import Continue
from aiida.engine.runners import Runner
from aiida.workflows.arithmetic.multiply_add import MultiplyAddWorkChain
from tests.engine.processes.graphs.programs import parity_helpers as programs
from tests.engine.processes.graphs.programs.parity_results import DivisionErrors
from tests.engine.processes.graphs.programs.port_models import AddBundle

CREATED, RUNNING, FINISHED = (ProcessState.CREATED, ProcessState.RUNNING, ProcessState.FINISHED)
CELL = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


def _called(node: orm.ProcessNode) -> dict[str, orm.ProcessNode]:
    """Return the processes a graph called, by call-link label."""
    return {link.link_label: link.node for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()}


def _block_result_types(body: GraphIR) -> tuple[type, ...] | None:
    """Return the type contract for the helper result feeding the next task."""
    block = next(step for step in body.steps if isinstance(step, PythonBlock))
    ((_, result),) = block.output_declaration.fields
    assert isinstance(result, LeafPortDeclaration)
    return result.types


def _call_labels(node: orm.ProcessNode) -> list[str]:
    """Return the sorted call-link labels of the processes a graph called, one per call."""
    return sorted(node.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels())


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'steps'),
    [
        pytest.param(programs.doubled, 2, id='helpers'),
        pytest.param(programs.doubled_by_tasks, 3, id='function-tasks'),
    ],
)
def test_helpers_share_one_block_checkpoint(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, declaration: GraphHandle[..., int], steps: int
) -> None:
    """Chained helpers share one block and checkpoint; each function task is its own step."""
    events: list[tuple[str, ProcessState | None, ProcessState]] = []
    on_entered = GraphProcess.on_entered

    def record_transition(process: GraphProcess, from_state: t.Any) -> None:
        events.append(('enter', None if from_state is None else from_state.LABEL, process.state))
        on_entered(process, from_state)

    persister = AiidaCheckpointPersister()
    save_checkpoint = persister.save_checkpoint

    def record_checkpoint(process: t.Any, *args: t.Any, **kwargs: t.Any) -> None:
        if isinstance(process, GraphProcess):
            events.append(('checkpoint', None, process.state))
        save_checkpoint(process, *args, **kwargs)

    monkeypatch.setattr(GraphProcess, 'on_entered', record_transition)
    monkeypatch.setattr(persister, 'save_checkpoint', record_checkpoint)
    monkeypatch.setattr(runner, '_persister', persister)
    process = GraphProcess(inputs=declaration.get_launch_inputs(value=2), runner=runner)
    try:
        process.execute()
        assert process.outputs['result'].value == 9
    finally:
        process.close()
    running = [('enter', RUNNING, RUNNING), ('checkpoint', None, RUNNING)] * steps
    assert events == [
        ('enter', None, CREATED),
        ('checkpoint', None, CREATED),
        ('enter', CREATED, RUNNING),
        ('checkpoint', None, RUNNING),
        *running,
        ('enter', RUNNING, FINISHED),
    ]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_in_loop_body() -> None:
    """A helper in a loop body runs in every iteration, and only the function tasks of the body leave call links."""
    outputs, node = run_get_node(programs.halving, value=8, condition=True)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    called = _called(node)
    assert sorted(called) == [
        f'loop_1_iteration_{index}__{name}' for index in range(4) for name in ('add', 'is_positive')
    ]
    assert [called[f'loop_1_iteration_{index}__add'].inputs.x.value for index in range(4)] == [4, 2, 1, 0]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('value', 'result'), [(4, 5), (3, 13)])
def test_helper_selects_branch(value: int, result: int) -> None:
    """A boolean helper result selects a branch arm."""
    outputs, node = run_get_node(programs.branch_on_helper, value=value)
    assert outputs['result'].value == result
    arm = 'if' if value == 4 else 'else'
    assert _call_labels(node) == [f'branch_1__{arm}__add']


def returns_node(value: int) -> orm.Int:
    return orm.Int(value)


def returns_node_list(value: int) -> list[orm.Int]:
    return [orm.Int(value)]


def returns_node_union(value: int) -> int | orm.Int:
    return value


def returns_nothing(value: int) -> None:
    return None


def returns_model(value: int) -> AddBundle:
    raise NotImplementedError


def returns_result(value: int) -> Result[int, DivisionErrors]:
    raise NotImplementedError


@pytest.mark.parametrize(
    ('function', 'message'),
    [
        pytest.param(
            returns_node,
            'helper `returns_node` returns the stored node type `Int`, but a helper result is a plain Python value '
            'without a node; return the native value, or drop `helper=True` to store the result as a task output.',
            id='node',
        ),
        pytest.param(
            returns_node_list,
            'helper `returns_node_list` returns the stored node type `Int`, but a helper result is a plain Python '
            'value without a node; return the native value, or drop `helper=True` to store the result as a task '
            'output.',
            id='node-members',
        ),
        pytest.param(
            returns_node_union,
            'helper `returns_node_union` returns the stored node type `Int`, but a helper result is a plain Python '
            'value without a node; return the native value, or drop `helper=True` to store the result as a task '
            'output.',
            id='node-alternative',
        ),
        pytest.param(
            returns_nothing,
            'helper `returns_nothing` must return one plain value; '
            'return named outputs or a `Result` from a task without `helper=True`.',
            id='nothing',
        ),
        pytest.param(
            returns_model,
            'helper `returns_model` must return one plain value; '
            'return named outputs or a `Result` from a task without `helper=True`.',
            id='named-outputs',
        ),
        pytest.param(
            returns_result,
            'helper `returns_result` must return one plain value; '
            'return named outputs or a `Result` from a task without `helper=True`.',
            id='result',
        ),
    ],
)
def test_helper_rejects_return_without_plain_value(function: t.Callable[..., t.Any], message: str) -> None:
    """A helper declaration rejects a return annotation with a stored node type, or without a single value."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        task(helper=True)(function)
    assert str(excinfo.value) == message


def test_helper_result_cannot_be_recorded_graph_output() -> None:
    """A recorded graph cannot return the plain result of a helper, because it has no node."""
    with pytest.raises(GraphLanguageError, match='return an existing task-created node in a recorded graph'):
        programs.returns_helper_result.get_launch_inputs(value=2)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('value', 'expected'), [(0, 10), (2, 3)])
def test_helper_predicate_uses_python_truthiness(value: int, expected: int) -> None:
    """An ordinary Python condition can use the truthiness of a helper result."""
    outputs, node = run_get_node(programs.branch_on_number, value=value)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.parametrize(
    'process_class',
    [pytest.param(ArithmeticAddCalculation, id='calcjob'), pytest.param(MultiplyAddWorkChain, id='workchain')],
)
def test_helper_rejects_process_class(process_class: t.Any) -> None:
    """Only a task function can be a helper; a process class always runs as a process."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        task(helper=True)(process_class)
    assert str(excinfo.value) == (
        f'`helper=True` applies to task functions; `{process_class.__name__}` is a process class, '
        'which always runs as a process; drop `helper=True`.'
    )


def test_graph_has_no_helper_option() -> None:
    """A graph cannot be a helper and names the task-function alternative."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        graph(helper=True)  # type: ignore[call-overload]
    assert str(excinfo.value) == (
        'graphs always run as processes; use `@task(helper=True)` on a task function '
        'for a plain helper computation, or drop `helper=True` from `@graph`.'
    )


def test_helper_requires_boolean() -> None:
    with pytest.raises(GraphValidationError, match=re.escape('`helper` must be a boolean, not 1.')):
        task(helper=1)  # type: ignore[call-overload]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_runtime_config_rejects_helper() -> None:
    """A helper has no tracked call site that runtime configuration can address."""
    with pytest.raises(GraphValidationError, match='double'):
        run_get_node(programs.doubled, value=2, runtime_config={'double': {'metadata': {'label': 'first'}}})


def returns_node_list_union(value: int) -> list[orm.Int] | int:
    return [orm.Int(value)]


def returns_node_mapping_union(value: int) -> dict[str, orm.Int] | int:
    return {'value': orm.Int(value)}


def returns_node_nested_union(value: int) -> list[dict[str, t.Annotated[orm.Int, 'node']]] | dict[str, int]:
    return [{'value': orm.Int(value)}]


@pytest.mark.parametrize(
    'function',
    [returns_node_list_union, returns_node_mapping_union, returns_node_nested_union],
)
def test_helper_rejects_node_members_in_collection_unions(function: t.Callable[..., t.Any]) -> None:
    """Inspect every annotation alternative before unions discard their member contracts."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        task(helper=True)(function)
    assert str(excinfo.value) == (
        f'helper `{function.__name__}` returns the stored node type `Int`, but a helper result is a plain '
        'Python value without a node; return the native value, or drop `helper=True` to store the result '
        'as a task output.'
    )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'value', 'name'),
    [
        *[pytest.param(programs.consumes_hidden_node, index, 'hidden_node', id=f'any-{index}') for index in range(8)],
        pytest.param(programs.consumes_hidden_node_list, 1, 'hidden_node_list', id='bare-list'),
        pytest.param(programs.consumes_hidden_node_dict, 1, 'hidden_node_dict', id='bare-dict'),
    ],
)
def test_helper_rejects_runtime_nodes_before_retaining_or_consuming(
    declaration: GraphHandle[..., int], value: int, name: str
) -> None:
    """Data hidden under Any or a bare collection never enters the run state or its consumer."""
    process = t.cast(GraphProcess, GraphProcess(inputs=declaration.get_launch_inputs(value=value)))
    try:
        with pytest.raises(GraphRuntimeError) as excinfo:
            process._do_step()
        kind: str = 'Data' if name == 'hidden_node' and 4 <= value < 7 else 'Int'
        assert str(excinfo.value) == (
            f'helper `{name}` returned a `Data` node (`{kind}`), possibly nested in a collection; '
            'return only plain Python values, or drop `helper=True` to store the result as a task output.'
        )
        assert process._run_state.passed == {}
        assert _called(process.node) == {}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('value', 'expected'), [(0, [2, 3]), (1, {'values': [2, 3]}), (2, 5)])
@pytest.mark.xfail(strict=True, raises=GraphLanguageError, reason='Python block state cannot carry a collection union')
def test_helper_plain_collection_union_checkpoint(value: int, expected: object) -> None:
    """Valid collection alternatives survive a real checkpoint without rerunning their helper."""
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.collection_checkpoint.get_launch_inputs(value=value)))
    restored: GraphProcess | None = None
    try:
        assert isinstance(process._do_step(), Continue)
        helper = next(step.id for step in process._run_state.graph.steps if isinstance(step, PythonBlock))
        assert process._run_state.passed == {helper: {'collection': expected}}
        assert isinstance(process._do_step(), Continue)
        first = _called(process.node)['add']
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.passed == {helper: {'collection': expected}}
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 7
        assert _called(restored.node)['add'].pk == first.pk
        assert _call_labels(restored.node) == ['add', 'add_2', 'total']
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(programs.narrowed_identity, id='constrained'),
        pytest.param(programs.narrowed_unbounded_identity, id='unbounded'),
    ],
)
@pytest.mark.parametrize('roundtrip', [False, True])
def test_helper_generic_result_narrows_to_native_input_type(
    declaration: GraphHandle[..., int], roundtrip: bool
) -> None:
    """A solved generic helper feeds an int-only task and keeps its native contract after storage."""
    body = declaration.build()._require_template()
    if roundtrip:
        body = GraphIR.from_dict(json.loads(json.dumps(body.to_dict())))
    assert _block_result_types(body) == (int,)
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(body, {'value': 2}))
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(programs.node_typed_unbounded_identity, id='unbounded'),
        pytest.param(programs.node_typed_constrained_identity, id='constrained'),
    ],
)
@pytest.mark.parametrize('roundtrip', [False, True])
def test_helper_generic_unwraps_node_typed_input(declaration: GraphHandle[..., int], roundtrip: bool) -> None:
    """A node-typed graph input bound to a `TypeVar` reaches the helper as its plain value."""
    body = declaration.build()._require_template()
    if roundtrip:
        body = GraphIR.from_dict(json.loads(json.dumps(body.to_dict())))
    assert _block_result_types(body) == (int,)
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(body, {'value': orm.Int(2)}))
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_constrained_generic_unwraps_task_result() -> None:
    """A task result reaches a constrained generic helper as its plain value."""
    body = programs.task_result_constrained_identity.build()._require_template()
    assert _block_result_types(body) == (int,)
    outputs, node = run_get_node(GraphProcess, **GraphProcess._launch_inputs(body, {'value': 2}))
    assert node.is_finished_ok
    assert outputs['result'].value == 3


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('node_type', 'value', 'expected'),
    [
        pytest.param(orm.Bool, True, 'bool', id='Bool'),
        pytest.param(orm.Int, 2, 'int', id='Int'),
        pytest.param(orm.Float, 1.5, 'float', id='Float'),
        pytest.param(orm.Str, 'text', 'str', id='Str'),
        pytest.param(orm.List, [1, 2], 'list', id='List'),
        pytest.param(orm.Dict, {'key': 1}, 'dict', id='Dict'),
    ],
)
def test_helper_generic_unwraps_each_native_node_type(
    node_type: t.Callable[[t.Any], orm.Data], value: object, expected: str
) -> None:
    """Every node type with a plain Python counterpart reaches a generic helper parameter as that value."""
    outputs, node = run_get_node(programs.native_kind, value=node_type(value))
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_generic_rejects_node_without_plain_value() -> None:
    """A node without a native representation fails before the helper body runs."""
    structure = orm.StructureData(cell=CELL)
    with pytest.raises(GraphValidationError, match=r'`StructureData` has no plain counterpart'):
        run_get_node(programs.structure_identity, value=structure)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_generic_rejects_untyped_node_without_plain_value() -> None:
    """A node without a plain Python value under an untyped wire fails before the helper runs."""
    process = t.cast(
        GraphProcess,
        GraphProcess(inputs=programs.untyped_identity.get_launch_inputs(value=orm.StructureData(cell=CELL))),
    )
    try:
        with pytest.raises(GraphValidationError) as excinfo:
            process._do_step()
        assert str(excinfo.value) == (
            'helper `unbounded_identity` received `StructureData` for the generic parameter `value`, but a '
            'generic helper parameter receives a plain Python value and `StructureData` has no plain counterpart; '
            'annotate `value` with `StructureData`, or drop `helper=True` to run `unbounded_identity` as a task.'
        )
        assert process._run_state.passed == {}
        assert _called(process.node) == {}
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_non_generic_node_parameter_receives_node() -> None:
    """A helper parameter annotated with a node type receives the node and returns a plain value."""
    structure = orm.StructureData(cell=CELL)
    structure.append_atom(position=(0, 0, 0), symbols='H')
    structure.append_atom(position=(0.5, 0, 0), symbols='H')
    body = programs.counts_atoms.build()._require_template()
    assert _block_result_types(body) == (int,)
    outputs, node = run_get_node(programs.counts_atoms, structure=structure)
    assert node.is_finished_ok
    assert outputs['result'].value == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_unwrapped_generic_result_checkpoint() -> None:
    """An unwrapped generic helper result survives a real checkpoint as a plain value."""
    process = t.cast(
        GraphProcess, GraphProcess(inputs=programs.unwrapped_checkpoint.get_launch_inputs(value=orm.Int(2)))
    )
    restored: GraphProcess | None = None
    try:
        assert isinstance(process._do_step(), Continue)
        block = next(step.id for step in process._run_state.graph.steps if isinstance(step, PythonBlock))
        assert process._run_state.passed == {block: {'plain': 2}}
        assert type(process._run_state.passed[block]['plain']) is int
        assert isinstance(process._do_step(), Continue)
        first = _called(process.node)['add']
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.passed == {block: {'plain': 2}}
        assert type(restored._run_state.passed[block]['plain']) is int
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 4
        assert _called(restored.node)['add'].pk == first.pk
        assert _call_labels(restored.node) == ['add', 'add_2']
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.parametrize('declaration', [programs.broad_identity, programs.mixed_identity])
@pytest.mark.parametrize('roundtrip', [False, True])
def test_helper_unresolved_generic_result_remains_broad(declaration: GraphHandle[..., t.Any], roundtrip: bool) -> None:
    """Ambiguous and conflicting inputs do not accidentally narrow a helper's generic result."""
    body = declaration.build()._require_template()
    if roundtrip:
        body = GraphIR.from_dict(json.loads(json.dumps(body.to_dict())))
    assert _block_result_types(body) == (int, float)
