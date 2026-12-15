###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Boundary parity of block-compiled graphs: callees, ports, outputs, and parameters."""

import typing as t

import pytest

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphLanguageError
from aiida.common.links import LinkType
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import Dependency, Endpoint, GraphIR, Source, TaskCall
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle
from tests.engine.processes.graphs.programs import boundaries as programs

pytestmark = pytest.mark.presto


@pytest.fixture(autouse=True)
def skip_source_check(monkeypatch):
    """Skip the mypy pass of `build`, which costs seconds per handle and is not under test here.

    `test_programs_type_check` runs the real check once on a fresh handle so the program module stays well-typed.
    """
    monkeypatch.setattr(PythonBlockGraphHandle, '_check_source', lambda self: None)


def _ir(handle: PythonBlockGraphHandle[t.Any, t.Any]) -> GraphIR:
    """Return the privately cached template of a built handle for white-box assertions."""
    template = handle.build()._template
    assert template is not None
    return template


def test_programs_type_check(monkeypatch):
    monkeypatch.undo()
    PythonBlockGraphHandle(programs.workchain_sum.function).validate()


def test_process_class_tasks_compile_to_task_calls():
    graph = _ir(programs.calcjob_recognized)
    assert [(step.kind, step.spec.process_class) for step in graph.steps if isinstance(step, TaskCall)] == [
        ('process', ArithmeticAddCalculation),
        ('process', programs.AddWorkChain),
    ]
    assert len(graph.steps) == 2


def test_output_unpacking_binds_each_field():
    graph = _ir(programs.unpack_pair)
    (call,) = [step for step in graph.steps if isinstance(step, TaskCall)]
    assert graph.outputs == {'result': Endpoint('sum', call.id)}
    assert Endpoint('product', call.id) not in graph.outputs.values()
    assert 'summation' not in {name for name, _ in graph.input_declaration.fields}


def test_output_field_access_wires_declared_fields():
    graph = _ir(programs.select_pair)
    (pair,) = [step for step in graph.steps if isinstance(step, TaskCall) and step.name.startswith('arithmetic')]
    field_edges = [
        edge
        for edge in graph.dependencies
        if isinstance(edge, Dependency) and edge.source is pair.id and edge.source_port == 'sum'
    ]
    assert field_edges, 'field reads must wire the selected output ports'
    assert graph.outputs == {'result': Endpoint('result', graph.steps[-1].id)}


def test_calcjob_output_field_compiles_to_leaf_endpoint():
    graph = _ir(programs.calcjob_output)
    (call,) = [step for step in graph.steps if isinstance(step, TaskCall)]
    assert graph.outputs == {'result': Endpoint('sum', call.id)}


def test_docstring_compiles_to_no_block():
    """`calcjob_recognized` opens with a docstring, which documents the graph and runs as no step."""
    assert [step.kind for step in _ir(programs.calcjob_recognized).steps] == ['process', 'process']


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'handle,inputs,expected,calls',
    [
        pytest.param(programs.workchain_sum, {'x': 2, 'y': 3}, 8, 1, id='workchain'),
        pytest.param(programs.module_qualified, {'value': 2}, 3, 1, id='module-qualified'),
        pytest.param(programs.unpack_pair, {'x': 2, 'y': 3}, 5, 1, id='unpack-discard'),
        pytest.param(programs.unpack_pair_named, {'x': 2, 'y': 3}, 6, 1, id='unpack-named'),
        pytest.param(programs.select_pair, {'x': 2, 'y': 3}, 20, 2, id='field-access'),
        pytest.param(programs.forward_namespace, {'x': 2, 'y': 3}, 11, 2, id='namespace-input'),
        pytest.param(programs.scaled_graph, {'value': 3, 'config': {'scale': 4}}, 12, 1, id='pydantic-input'),
        pytest.param(programs.scaled_default, {'value': 1}, 6, 2, id='defaults-filled'),
        pytest.param(programs.scaled_default, {'value': 1, 'amount': 10}, 13, 2, id='default-overridden'),
        pytest.param(programs.scaled_default, {'value': 1, 'scale': 10}, 14, 2, id='kwonly-overridden'),
        pytest.param(programs.parent_positional, {'value': 5}, 6, 1, id='positional-calls'),
        pytest.param(programs.parent_default, {'value': 2}, 5, 1, id='omitted-default'),
        pytest.param(programs.direct_call_return, {'value': 5}, 6, 1, id='direct-call-return'),
    ],
)
def test_boundary_runs_and_returns_task_node(handle, inputs, expected, calls):
    outputs, node = run_get_node(handle, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    outgoing = node.base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
    assert len(outgoing) == calls
    assert outputs['result'].pk in {
        output.pk for call in outgoing for output in call.base.links.get_outgoing().all_nodes()
    }


@pytest.mark.usefixtures('aiida_profile_clean')
def test_data_live_value_calcjob_runs_end_to_end(aiida_localhost):
    from aiida.orm import InstalledCode

    code = InstalledCode(computer=aiida_localhost, filepath_executable='/bin/bash')
    outputs, node = run_get_node(programs.data_live_value, value=2, code=code)
    assert node.is_finished_ok
    assert outputs['result'].value == 6
    calls = node.base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
    assert {type(call).__name__ for call in calls} == {'TaskNode', 'CalcJobNode'}
    assert outputs['result'].pk in {
        output.pk for call in calls for output in call.base.links.get_outgoing().all_nodes()
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('saved_after', [1, 2, 3])
def test_data_live_value_restore_reuses_nodes(saved_after, aiida_localhost):
    from aiida.engine.persistence import AiidaCheckpointPersister
    from aiida.engine.processes.graphs.process import GraphProcess
    from aiida.engine.processes.states import Continue, Wait
    from aiida.orm import InstalledCode

    code = InstalledCode(computer=aiida_localhost, filepath_executable='/bin/bash')
    process = t.cast(GraphProcess, GraphProcess(inputs=programs.data_live_value.get_launch_inputs(value=2, code=code)))
    restored = None
    try:
        for _ in range(saved_after):
            assert isinstance(process._do_step(), (Continue, Wait))
        completed = {entry.node.pk for entry in process.node.base.links.get_outgoing(link_type=LinkType.CALL).all()}
        state = process._run_state.to_dict()
        persister = AiidaCheckpointPersister()
        persister.save_checkpoint(process)
        process.close()
        restored = t.cast(GraphProcess, persister.load_checkpoint(process.pid).decode())
        assert restored._run_state.to_dict() == state
        restored.execute()
        assert restored.node.is_finished_ok
        assert restored.outputs['result'].value == 6
        calls = restored.node.base.links.get_outgoing(link_type=LinkType.CALL).all()
        assert completed <= {entry.node.pk for entry in calls}
    finally:
        if restored is not None:
            restored.close()
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_structured_return_regroups_task_outputs():
    outputs, node = run_get_node(programs.structured_return, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['total'].value == 5
    assert outputs['product'].value == 6


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_return_regroups_task_outputs():
    outputs, node = run_get_node(programs.namespace_return, x=2, y=3)
    assert node.is_finished_ok
    assert outputs['result']['sum'].value == 5
    assert outputs['result']['product'].value == 6


def test_call_site_aliases_name_steps_and_wire():
    graph = _ir(programs.named_calls)
    assert [step.name for step in graph.steps] == ['prepare_sum', 'finish_sum']
    first, second = (step.id for step in graph.steps)
    assert [edge for edge in graph.dependencies if isinstance(edge, Dependency)] == [
        Dependency(Source.GRAPH_INPUT, first, 'value', 'value'),
        Dependency(first, second, 'result', 'x'),
    ]


def test_reconfiguring_a_caller_keeps_each_name():
    assert [step.name for step in _ir(programs.reconfigured_callers).steps] == ['second', 'first']


def test_configured_caller_visible_in_branch_body():
    from aiida.engine.processes.graphs.ir import BranchControl, TaskCall

    graph = _ir(programs.caller_in_branches)
    (branch,) = [step for step in graph.steps if isinstance(step, BranchControl)]
    for body in (branch.body, branch.otherwise):
        (call,) = [step for step in body.steps if isinstance(step, TaskCall)]
        assert call.name == 'adjust'


def test_catch_combines_with_alias():
    from aiida.engine.processes.graphs.ir import TaskCall

    (call,) = [step for step in _ir(programs.aliased_catch).steps if isinstance(step, TaskCall)]
    assert call.catch and call.name == 'quotient'


def test_partial_subgraph_names_configured_graph_call():
    from aiida.engine.processes.graphs.ir import GraphCall

    graph = _ir(programs.partial_subgraph)
    (call,) = [step for step in graph.steps if isinstance(step, GraphCall)]
    assert call.name == 'calibrated'
    assert call.inputs == {}


def test_partial_reuses_one_computed_input_wire():
    from aiida.engine.processes.graphs.ir import PythonBlock, TaskCall

    graph = _ir(programs.reused_partial)
    (block,) = [step for step in graph.steps if isinstance(step, PythonBlock)]
    calls = [step for step in graph.steps if isinstance(step, TaskCall)]
    assert len(calls) == 2
    assert all(
        Dependency(block.id, call.id, next(iter(block.output_declaration.fields))[0], 'y') in graph.dependencies
        for call in calls
    )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'handle,inputs,expected',
    [
        pytest.param(programs.named_calls, {'value': 1}, 3, id='named'),
        pytest.param(programs.reconfigured_callers, {'value': 1}, 4, id='reconfigured'),
        pytest.param(programs.argument_free_bind, {'x': 1, 'y': 2}, 3, id='bind-free'),
        pytest.param(programs.reused_partial, {'x': 1}, 5, id='partial-shared'),
        pytest.param(programs.partial_subgraph, {'x': 1, 'z': 2}, 3, id='partial-graph'),
        pytest.param(programs.partial_namespace, {'count': 1}, 1, id='partial-namespace'),
        pytest.param(programs.override_catch, {'numerator': 4.0, 'denominator': 2.0}, 2.0, id='override'),
    ],
)
def test_configured_calls_run(handle, inputs, expected):
    outputs, node = run_get_node(handle, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'flag,expected',
    [pytest.param(True, 2, id='taken'), pytest.param(False, 0, id='otherwise')],
)
def test_configured_caller_in_branches_runs(flag, expected):
    outputs, node = run_get_node(programs.caller_in_branches, value=1, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs,expected,status',
    [
        pytest.param({'numerator': 4.0, 'denominator': 2.0}, 2.0, 0, id='success'),
        pytest.param({'numerator': 1.0, 'denominator': 0.0}, 0.0, 410, id='zero-denominator'),
        pytest.param({'numerator': -1.0, 'denominator': 2.0}, 1.0, 411, id='negative'),
    ],
)
def test_ratio_signed_routes_failures(inputs, expected, status):
    from aiida.orm import TaskNode

    outputs, node = run_get_node(programs.ratio_signed, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    fallible = [
        call
        for call in node.base.links.get_outgoing(link_type=LinkType.CALL).all_nodes()
        if isinstance(call, TaskNode) and call.process_label == 'divide_signed'
    ]
    assert len(fallible) == 1
    assert fallible[0].exit_status == status


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs,expected',
    [
        pytest.param({'numerator': 1.0, 'denominator': 2.0}, 0.5, id='success'),
        pytest.param({'numerator': 1.0, 'denominator': 0.0}, -1.0, id='fallback'),
    ],
)
def test_selected_ratio_selects_arms(inputs, expected):
    outputs, node = run_get_node(programs.selected_ratio, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


def test_graph_parameter_defaults_declare_optional_inputs():
    declaration = _ir(programs.scaled_default).input_declaration
    assert declaration.select('value').required
    assert declaration.select('amount').default == 3
    assert not declaration.select('amount').required
    assert declaration.select('scale').default == 2
    assert not declaration.select('scale').required


@pytest.mark.parametrize(
    'name,message',
    [
        pytest.param('nested_qualified', 'tracked calls must be top-level assignments', id='nested-qualified'),
        pytest.param(
            'aliased_handle', r'`python_blocks.increment` refers to a task or graph outside a call', id='alias'
        ),
        pytest.param(
            'handle_method', r'`python_blocks.increment` refers to a task or graph outside a call', id='method'
        ),
        pytest.param('positional_process', r'`add_chain` takes named inputs only', id='positional-process'),
        pytest.param(
            'unknown_process_input', "'z' is not an input of 'add_chain'; check the spelling instead", id='unknown'
        ),
        pytest.param(
            'missing_process_input',
            r"task 'add_chain' is missing required inputs: \['y'\]; pass them as call arguments",
            id='missing',
        ),
        pytest.param('calcjob_in_condition', 'tracked calls must be top-level assignments', id='condition'),
        pytest.param(
            'unpack_arity_mismatch', r'unpack all 2 declared outputs \(`sum`, `product`\), one name each', id='arity'
        ),
        pytest.param('unpack_scalar', 'the call has one output', id='scalar-unpack'),
        pytest.param('unknown_output_field', 'has no declared field `difference`', id='unknown-field'),
        pytest.param('whole_namespace_read', 'reads the whole output namespace', id='whole-namespace'),
        pytest.param('native_field_read', 'receives as a native; use the binding directly', id='native-field'),
        pytest.param('native_item_read', 'receives as a native; use the binding directly', id='native-item'),
        pytest.param('variadic_graph', 'variadic graph parameters are not supported', id='variadic'),
        pytest.param('kwargs_graph', 'variadic graph parameters are not supported', id='kwargs'),
        pytest.param('bad_default', 'graph parameter default for `value` must be a finite JSON value', id='default'),
        pytest.param(
            'mixed_dict_return',
            'graph output `prepared` must return an existing task-created node',
            id='mixed-dict',
        ),
        pytest.param('duplicate_dict_key', 'duplicate graph output `total`', id='duplicate-key'),
        pytest.param('unquoted_dict_key', 'name each output with a quoted name', id='unquoted-key'),
        pytest.param('invalid_graph_catch', 'requires a task with declared failures', id='graph-catch'),
        pytest.param('catch_without_declared_failures', 'requires a task with declared failures', id='infallible'),
        pytest.param('duplicate_call_alias', "call-site name 'same' is already in use", id='duplicate-alias'),
        pytest.param('invalid_call_alias', "invalid call-site name 'not-a-label'", id='invalid-alias'),
        pytest.param('dynamic_call_alias', 'requires a literal string name', id='dynamic-alias'),
        pytest.param('unknown_call_option', 'accepts only explicit', id='unknown-option'),
        pytest.param('unpacked_call_options', 'accepts only explicit', id='unpacked-options'),
        pytest.param('starred_call_options', 'does not support positional unpacking', id='starred-options'),
        pytest.param('duplicate_call_option', r'duplicate `bind\(\)` option', id='duplicate-option'),
        pytest.param('caller_as_output', 'a configured caller is not a graph value', id='caller-as-output'),
        pytest.param('catch_after_invocation', 'before invoking', id='already-invoked'),
        pytest.param('caller_reassignment', 'cannot be reassigned', id='caller-reassignment'),
        pytest.param('partial_duplicate_at_invocation', "input 'x' is already fixed", id='duplicate-call'),
        pytest.param('partial_duplicate_at_configuration', "input 'x' is already fixed", id='duplicate-binding'),
        pytest.param('partial_unknown_input', "'z' is not an input", id='unknown-partial'),
        pytest.param('partial_positional_input', 'fixed inputs by keyword', id='positional-partial'),
    ],
)
def test_tracked_callee_misuse_rejects_at_build(name, message):
    with pytest.raises(GraphLanguageError, match=message):
        getattr(programs, name).build()
