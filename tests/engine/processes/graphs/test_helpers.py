###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Helpers: `@task(helper=True)` functions that run as plain Python inside the calling Python block."""

import re
import typing as t

import pytest

from aiida import orm
from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError, GraphValidationError
from aiida.common.links import LinkType
from aiida.engine import Result, graph, run_get_node, task
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.graphs.ir import GraphIR, PythonBlock, TaskCall
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.states import Continue
from aiida.workflows.arithmetic.multiply_add import MultiplyAddWorkChain
from tests.engine.processes.graphs.programs import helpers as programs

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('skip_source_check')]


def _called(node: orm.ProcessNode) -> dict[str, orm.Node]:
    """Return the processes a graph called, by call-link label."""
    return {link.link_label: link.node for link in node.base.links.get_outgoing(link_type=LinkType.CALL).all()}


def test_helper_call_compiles_into_block() -> None:
    """A helper call is block code: it adds no step, and only function tasks become task calls."""
    template = programs.doubled._require_template()
    assert [type(step) for step in template.steps] == [PythonBlock, PythonBlock, TaskCall]
    block = template.steps[0]
    assert isinstance(block, PythonBlock)
    assert 'double(value=value)' in block.source
    assert 'double(first)' in block.source
    assert GraphIR.from_dict(template.to_dict()) == template


def test_helper_in_boundary_argument_compiles_into_block() -> None:
    """A helper nested in a task argument evaluates in the argument block, not as a tracked call."""
    template = programs.helper_in_argument._require_template()
    assert [type(step) for step in template.steps] == [PythonBlock, TaskCall]


def test_helper_runs_as_plain_python() -> None:
    """Calling a helper outside a graph runs the function through its task ports, without a process."""
    assert programs.identity(2) == 2
    assert programs.identity(value=2.5) == 2.5
    with pytest.raises(GraphValidationError, match='`double` received invalid inputs'):
        programs.double(value='two')  # type: ignore[arg-type] - deliberate port violation


def test_helper_reads_live_module_globals() -> None:
    """A helper runs the declared function itself, so it shares the live globals of its module."""
    programs.CALLS.clear()
    assert programs.double(value=5) == 10
    assert programs.CALLS == ['double:5']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_runs_without_process() -> None:
    """A helper creates no process node and no call link; its result enters a task as an input node without creator."""
    process_count = orm.QueryBuilder().append(orm.ProcessNode).count()
    outputs, node = run_get_node(programs.doubled, value=2)
    assert node.is_finished_ok
    assert outputs['result'].value == 9
    called = _called(node)
    assert list(called) == ['add_2']
    assert orm.QueryBuilder().append(orm.ProcessNode).count() == process_count + 2
    received = called['add_2'].inputs.x
    assert received.value == 8
    assert received.creator is None


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_in_boundary_argument_runs() -> None:
    """Helpers in task arguments run before the task and pass plain values to its ports."""
    outputs, node = run_get_node(programs.helper_in_argument, value=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert list(_called(node)) == ['add_1']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_in_loop_body() -> None:
    """A helper in a loop body runs in every iteration, and only the function tasks of the body leave call links."""
    outputs, node = run_get_node(programs.halving, value=8)
    assert node.is_finished_ok
    assert outputs['result'].value == 0
    called = _called(node)
    assert sorted(called) == [f'loop_1_iteration_{index}__add_1' for index in range(4)]
    assert [called[f'loop_1_iteration_{index}__add_1'].inputs.x.value for index in range(4)] == [4, 2, 1, 0]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('value', 'result', 'arm'), [(4, 5, 'if__add_1'), (3, 13, 'else__add_1')])
def test_helper_selects_branch(value: int, result: int, arm: str) -> None:
    """A boolean helper result selects a branch arm."""
    outputs, node = run_get_node(programs.branch_on_helper, value=value)
    assert outputs['result'].value == result
    assert list(_called(node)) == [f'branch_1__{arm}']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_resume_before_checkpoint_reruns_helper() -> None:
    """A graph resuming from a checkpoint taken before the block holding a helper ran calls the helper again.

    The run state holds block results only from the checkpoint after the block ran, so a crash
    in between loses them; the function tasks completed before the checkpoint do not run again.
    """
    programs.CALLS.clear()
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.doubled_after_task.get_launch_inputs(value=2)))
    restored: GraphProcess | None = None
    try:
        for _ in range(2):
            assert isinstance(process._do_step(), Continue)
        first = _called(process.node)['add_1']
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        assert isinstance(process._do_step(), Continue)
        assert programs.CALLS == ['double:3']
        process.close()

        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        restored.execute()
        assert programs.CALLS == ['double:3', 'double:3']
        assert restored.outputs['result'].value == 7
        called = _called(restored.node)
        assert called['add_1'].pk == first.pk
        assert sorted(called) == ['add_1', 'add_4']
    finally:
        if restored is not None:
            restored.close()
        process.close()


def test_helper_result_cannot_be_graph_output() -> None:
    """A graph cannot return the plain result of a helper, because it has no node."""
    with pytest.raises(GraphLanguageError, match='return an existing task-created node'):
        programs.returns_helper_result.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_runtime_config_cannot_address_helper() -> None:
    """A helper call is block code, so it is no placement of `runtime_config`."""
    with pytest.raises(GraphValidationError, match='placement `double`, input ``: unknown placement path'):
        run_get_node(programs.doubled, value=2, runtime_config={'double': {}})


def returns_node(value: int) -> orm.Int:
    return orm.Int(value)


def returns_node_list(value: int) -> list[orm.Int]:
    return [orm.Int(value)]


def returns_node_union(value: int) -> int | orm.Int:
    return value


def returns_nothing(value: int) -> None:
    return None


class DivisionErrors(ExitCodeEnum):
    """Declared failure of `returns_result`."""

    ZERO_DENOMINATOR = ExitCode(410, 'The denominator is zero.')


def returns_result(value: int) -> Result[int, DivisionErrors]:
    raise NotImplementedError


_STORED = (
    'helper `{name}` returns the stored node type `Int`, but a helper result is a plain Python value '
    'without a node; return the native value, or drop `helper=True` to store the result as a task output.'
)
_SINGLE = (
    'helper `{name}` must return one plain value; return named outputs or a `Result` from a task without `helper=True`.'
)


@pytest.mark.parametrize(
    ('function', 'message'),
    [
        pytest.param(returns_node, _STORED, id='node'),
        pytest.param(returns_node_list, _STORED, id='node-members'),
        pytest.param(returns_node_union, _STORED, id='node-alternative'),
        pytest.param(returns_nothing, _SINGLE, id='nothing'),
        pytest.param(returns_result, _SINGLE, id='result'),
    ],
)
def test_helper_rejects_return_without_plain_value(function: t.Callable[..., t.Any], message: str) -> None:
    """A helper declaration rejects a return annotation with a stored node type, or without a single value."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        task(helper=True)(function)
    assert str(excinfo.value) == message.format(name=function.__name__)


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
    """The helper flag accepts only booleans."""
    with pytest.raises(GraphValidationError, match=re.escape('`helper` must be a boolean, not 1.')):
        task(helper=1)  # type: ignore[call-overload]
