###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build-only contracts for straight-line source graphs."""

import importlib
import json
import re
import typing as t
from dataclasses import field, replace

import pytest

from aiida.common.exceptions import (
    GraphError,
    GraphLanguageError,
    GraphRuntimeError,
    GraphTypeCheckError,
    MissingRequiredInputsError,
)
from aiida.engine import PortModel, run_get_node, task
from aiida.engine.processes.graphs.inputs import _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Dependency,
    Endpoint,
    GraphCall,
    GraphIR,
    LoopControl,
    OrderDependency,
    PythonBlock,
    Source,
    StepId,
    TaskCall,
    TaskIR,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import load_declaration
from aiida.engine.processes.graphs.python_blocks import python_block_graph
from aiida.orm import Dict
from tests.engine.processes.graphs.programs import (
    assignments,
    branches,
    calls,
    loops,
    parameters,
    ports,
    statements,
    tasks,
    workchains,
)
from tests.utils.processes import DummyProcess


def test_graph_cannot_be_called_directly() -> None:
    with pytest.raises(GraphError, match='declares a graph'):
        calls.chain(x=1, y=2)


def test_build_does_not_invoke_graph_or_task_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise AssertionError('must not invoke a task while lowering')

    monkeypatch.setattr(tasks.add.process_class, '_func', staticmethod(fail))
    spec = calls.chain.build()._require_template()
    assert spec.step_names == ('add', 'add_2')
    first, second = (step.id for step in spec.steps)
    assert set(spec.dependencies) == {
        Dependency(Source.GRAPH_INPUT, first, 'x', 'x'),
        Dependency(Source.GRAPH_INPUT, first, 'y', 'y'),
        Dependency(Source.GRAPH_INPUT, second, 'y', 'y'),
        Dependency(first, second, 'result', 'x'),
        OrderDependency(source=first, target=second),
    }
    assert spec.predecessors(first) == set()
    assert spec.predecessors(second) == {first}
    stored = spec.to_dict()
    assert stored['inputs'] == {'x': [[first, 'x']], 'y': [[first, 'y'], [second, 'y']]}
    assert stored['dependencies'] == [
        Dependency(first, second, 'result', 'x').to_dict(),
        OrderDependency(source=first, target=second).to_dict(),
    ]
    assert GraphIR.from_dict(stored) == spec


@pytest.mark.usefixtures('aiida_profile_clean')
def test_signed_literals_keep_their_sign() -> None:
    outputs, node = run_get_node(parameters.signed_literals)
    assert node.is_finished_ok
    assert outputs['result'].value == -2


def test_optional_collection_keeps_both_types() -> None:
    spec = parameters.optional_collection.build()._require_template()
    assert spec.build_input_namespace()['values'].valid_type == (list, type(None))


def test_optional_output_round_trips_through_serialization() -> None:
    spec = calls.optional_result.build()._require_template()
    assert spec.output_typehints == {'result': (int, type(None))}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_region_unknown_name_points_at_use() -> None:
    """An unknown name in a loop body is reported at its use, not the body start."""
    pytest.importorskip('mypy')
    with pytest.raises(GraphTypeCheckError, match=r'zz_missing_value.*\[name-defined\]') as caught:
        loops.unknown_name_in_loop.build()
    assert 'total = add(x=total, y=zz_missing_value)' in str(caught.value)


def test_reserved_branch_name_builds() -> None:
    """A task named like generated step names does not collide with branch controls."""
    spec = branches.reserved_branch_name.build()._require_template()
    assert spec.steps[0].name == 'branch_2'
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    assert branch.name != 'branch_2'
    assert GraphIR.from_dict(spec.to_dict()).step_names == spec.step_names


def test_control_labels_follow_step_order() -> None:
    spec = branches.sequential_branches.build()._require_template()
    assert [step.name for step in spec.steps if isinstance(step, BranchControl)] == ['branch_2', 'branch_4']


def _prepared(spec: GraphIR, given: dict[str, t.Any]) -> dict[str, t.Any]:
    """Fill a graph's launch inputs with its declared defaults."""
    return _prepare_graph_inputs(spec.build_input_namespace(), given, spec.identifier)


def test_factory_defaults_are_independent_per_launch() -> None:
    spec = parameters.factory_defaults.build()._require_template()
    first = _prepared(spec, {'settings': {}})
    second = _prepared(spec, {'settings': {}})
    assert first == second == {'settings': {'values': []}}
    first['settings']['values'].append(1)
    assert second == {'settings': {'values': []}}
    assert _prepared(GraphIR.from_dict(spec.to_dict()), {'settings': {}}) == second


_default_calls: list[int] = []


def _counted_default() -> list[int]:
    value = len(_default_calls) + 1
    _default_calls.append(value)
    return [value]


class _DefaultSettings(PortModel):
    values: list[int] = field(default_factory=_counted_default)


def read_settings(settings: _DefaultSettings, values: list[int] = _counted_default) -> int:  # type: ignore[assignment]
    return len(settings.values) + len(values)


def _needs_argument(value: int) -> int:
    return value


def invalid_task_default(value: int = _needs_argument) -> int:  # type: ignore[assignment]
    return value


def test_task_default_factories_snapshot_at_declaration() -> None:
    start = len(_default_calls)
    spec = task(read_settings).spec()
    assert len(_default_calls) == start + 2

    first = spec.inputs.pre_process({'settings': {}})
    second = spec.inputs.pre_process({'settings': {}})
    assert first['settings']['values'] == second['settings']['values'] == [start + 1]
    assert first['values'] == second['values'] == [start + 2]
    first['settings']['values'].append(-1)
    first['values'].append(-1)
    assert second['settings']['values'] == [start + 1]
    assert second['values'] == [start + 2]
    assert len(_default_calls) == start + 2


def test_task_rejects_default_factory_requiring_arguments() -> None:
    with pytest.raises(GraphTypeCheckError, match='default factory failed'):
        task(invalid_task_default)


def test_graph_declarations_can_be_reloaded() -> None:
    before = parameters.default_parameter.build()._require_template().to_dict()
    importlib.reload(parameters)
    assert parameters.default_parameter.build()._require_template().to_dict() == before


def test_declared_spec_round_trips_through_json() -> None:
    spec = calls.multiply_add.build()._require_template()
    restored = GraphIR.from_dict(json.loads(json.dumps(spec.to_dict())))
    assert restored.to_dict() == spec.to_dict()
    assert restored.identifier == f'{calls.__name__}.multiply_add'
    assert set(restored.outputs) == {'result'}


def test_declared_union_input_rejected() -> None:
    """Union declarations are rejected; optional static inputs need no declaration."""
    from aiida.calculations.shell import ShellJob
    from aiida.orm import RemoteData, SinglefileData

    with pytest.raises(GraphTypeCheckError, match='takes `Data` subclasses'):
        task(ShellJob, inputs={'x': RemoteData | None}, outputs={'stdout': SinglefileData})
    with pytest.raises(GraphTypeCheckError, match='takes `Data` subclasses'):
        task(
            ShellJob,
            inputs={'nodes': {'text': SinglefileData}},
            outputs={'x': RemoteData | None},
        )


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(calls.multiply_add, id='plain'),
        pytest.param(calls.generic_mixed, id='generic'),
    ],
)
def test_restored_spec_equals_declared_spec(declaration: GraphHandle) -> None:
    """Lowering-only task metadata stays out of equality, so a restored spec equals its source."""
    spec = declaration.build()._require_template()
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))) == spec


def test_identifier_includes_module() -> None:
    assert calls.labelled.identifier == f'{calls.__name__}:labelled'
    assert calls.labelled.build()._require_template().identifier == f'{calls.__name__}.labelled'
    assert calls.chain.build()._require_template().identifier == f'{calls.__name__}.chain'


def test_graph_rejects_identifier_argument() -> None:
    from aiida.engine import graph

    with pytest.raises(TypeError, match="unexpected keyword argument 'identifier'"):
        graph(identifier='custom-label')


def test_task_alias_does_not_collide_with_generated_name() -> None:
    assert len(calls.collision.build()._require_template().steps) == 3


def test_call_site_aliases_survive_serialization() -> None:
    """Aliases name calls and their wiring without adding steps of their own."""
    spec = calls.named_calls.build()._require_template()
    assert spec.step_names == ('prepare_sum', 'finish_sum')
    first, second = (step.id for step in spec.steps)
    assert spec.dependencies == (
        Dependency(Source.GRAPH_INPUT, first, 'x', 'x'),
        Dependency(first, second, 'result', 'x'),
        OrderDependency(source=first, target=second),
    )
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))) == spec


def test_reconfiguring_a_caller_does_not_change_the_original() -> None:
    assert calls.reconfigured_callers.build()._require_template().step_names == ('second', 'first')


def test_configured_callers_are_visible_in_branch_bodies() -> None:
    from aiida.engine.processes.graphs.ir import BranchControl

    spec = calls.caller_in_branches.build()._require_template()
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    for arm in branch.branches:
        assert [step.name for step in arm.steps if isinstance(step, TaskCall)] == ['adjust']


def test_named_nested_call_rejected() -> None:
    with pytest.raises(GraphLanguageError, match='tracked calls must be top-level assignments'):
        calls.named_nested_call.build()


@pytest.mark.parametrize(
    ('declaration', 'message'),
    [
        pytest.param(calls.duplicate_call_alias, "call-site name 'same' is already in use", id='duplicate'),
        pytest.param(calls.alias_after_generated_name, "call-site name 'add' is already in use", id='generated'),
        pytest.param(calls.invalid_call_alias, "invalid call-site name 'not-a-label'", id='invalid-label'),
        pytest.param(calls.dynamic_call_alias, 'requires a literal string name', id='dynamic'),
        pytest.param(calls.caller_as_output, 'a configured caller is not a graph value', id='caller-as-output'),
        pytest.param(calls.fstring_call_alias, 'requires a literal string name', id='fstring'),
        pytest.param(calls.unknown_call_option, 'accepts only explicit', id='unknown-option'),
        pytest.param(calls.unpacked_call_options, 'accepts only explicit', id='unpacked-options'),
        pytest.param(calls.starred_call_options, 'does not support positional unpacking', id='starred-options'),
        pytest.param(calls.duplicate_call_option, r'duplicate `bind\(\)` option', id='duplicate-option'),
        pytest.param(calls.invalid_graph_catch, 'requires a task with declared failures', id='graph-catch'),
    ],
)
def test_invalid_call_site_options(declaration: GraphHandle, message: str) -> None:
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


def test_partial_preserves_subgraph_boundary_and_wires() -> None:
    spec = calls.partial_subgraph.build()._require_template()
    assert spec.step_names == ('calibrated',)
    (step,) = spec.steps
    assert step.inputs == {'y': 3}
    assert spec.dependencies == (
        Dependency(Source.GRAPH_INPUT, step.id, 'x', 'x'),
        Dependency(Source.GRAPH_INPUT, step.id, 'z', 'z'),
    )
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))) == spec


def test_partial_reuses_computed_input_wire() -> None:
    spec = calls.reused_partial.build()._require_template()
    block, first, second = spec.steps
    assert isinstance(block, PythonBlock)
    (shared,) = block.output_declaration.fields
    assert Dependency(block.id, first.id, shared[0], 'y') in spec.dependencies
    assert Dependency(block.id, second.id, shared[0], 'y') in spec.dependencies


def test_partial_and_name_use_same_region_input() -> None:
    spec = calls.partial_shares_region_input.build()._require_template()
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    port = 'value'
    assert port in branch.body.input_names
    (call,) = branch.body.steps
    assert set(branch.body.dependencies) == {
        Dependency(Source.GRAPH_INPUT, call.id, port, 'x'),
        Dependency(Source.GRAPH_INPUT, call.id, port, 'y'),
    }
    assert Dependency(Source.GRAPH_INPUT, branch.id, 'value', port) in spec.dependencies


@pytest.mark.parametrize(
    ('declaration', 'reason'),
    [
        pytest.param(calls.partial_duplicate_at_invocation, "input 'x' is already fixed", id='duplicate-call'),
        pytest.param(calls.partial_duplicate_at_configuration, "input 'x' is already fixed", id='duplicate-binding'),
        pytest.param(calls.partial_unknown_input, "'z' is not an input", id='unknown'),
        pytest.param(calls.partial_positional_input, 'fixed inputs by keyword', id='positional'),
    ],
)
def test_invalid_partial_inputs(declaration: GraphHandle, reason: str) -> None:
    with pytest.raises(GraphLanguageError, match=reason):
        declaration.build()


def test_parameter_defaults_fill_missing_inputs() -> None:
    """Literal parameter defaults apply without passing the input."""
    spec = parameters.default_parameter.build()._require_template()
    assert _prepared(spec, {}) == {'value': 2}
    assert _prepared(spec, {'value': 5}) == {'value': 5}


def test_required_non_nullable_none_is_missing() -> None:
    """An explicit `None` for a required non-nullable port reads as absent."""
    spec = calls.chain.build()._require_template()
    with pytest.raises(MissingRequiredInputsError, match='x'):
        _prepared(spec, {'x': None, 'y': 2})


def test_nullable_none_stays_a_value() -> None:
    """An explicit `None` for a nullable port stays a value."""
    spec = parameters.optional_collection.build()._require_template()
    assert _prepared(spec, {'values': None}) == {'values': None}


def test_defaulted_none_falls_back_to_default() -> None:
    """An explicit `None` for a defaulted non-nullable port yields the default."""
    spec = parameters.default_parameter.build()._require_template()
    assert _prepared(spec, {'value': None}) == {'value': 2}


def test_call_validates_effective_options() -> None:
    (call,) = calls.override_graph_catch.build()._require_template().steps
    assert isinstance(call, GraphCall)


_STARRED_BOUNDARY = 'starred task/graph arguments are not supported'
_TRACKED_ASSIGNMENT = 'tracked calls must be top-level assignments'


@pytest.mark.usefixtures('skip_source_check')
@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(calls.expanded_task_arguments, _STARRED_BOUNDARY, id='expanded'),
        pytest.param(calls.recursive_call, 'recursive graph calls', id='recursive'),
        pytest.param(calls.unused_recursive_bind, 'recursive graph calls', id='unused-recursive-bind'),
        pytest.param(calls.recursive_partial, 'recursive graph calls', id='recursive-partial'),
        pytest.param(calls.missing_task_input, 'is missing required inputs', id='missing-input'),
        pytest.param(calls.starred_call, _STARRED_BOUNDARY, id='starred'),
        pytest.param(calls.spread_missing, _STARRED_BOUNDARY, id='spread-missing'),
        pytest.param(calls.spread_leaf, _STARRED_BOUNDARY, id='spread-leaf'),
        pytest.param(calls.spread_call, _TRACKED_ASSIGNMENT, id='spread-call'),
        pytest.param(calls.spread_override, _STARRED_BOUNDARY, id='spread-override'),
        pytest.param(calls.spread_double, _STARRED_BOUNDARY, id='spread-double'),
        pytest.param(calls.spread_extra, _STARRED_BOUNDARY, id='spread-extra'),
        pytest.param(calls.forwarded_unknown, _STARRED_BOUNDARY, id='forwarded-unknown'),
        pytest.param(calls.forwarded_exclude_unknown, _STARRED_BOUNDARY, id='forwarded-exclude-unknown'),
        pytest.param(assignments.attribute_assignment, 'task results require one name', id='attribute'),
        pytest.param(assignments.augmented_assignment, 'not a newly computed plain value', id='aug-assign'),
        pytest.param(assignments.chained_assignment, 'task results require a single target', id='chained-assignment'),
        pytest.param(loops.chained_countdown, _TRACKED_ASSIGNMENT, id='chained-assignment-loop'),
        pytest.param(loops.fanout, _TRACKED_ASSIGNMENT, id='fanout'),
        pytest.param(loops.list_comprehension, _TRACKED_ASSIGNMENT, id='listcomp'),
        pytest.param(loops.fresh_name_in_loop, _TRACKED_ASSIGNMENT, id='loop-fresh-name'),
        pytest.param(parameters.variadic_parameters, 'variadic graph parameters are not supported', id='variadic'),
        pytest.param(parameters.infinite_default, 'finite JSON', id='infinite-default'),
        pytest.param(ports.literal_return, 'end with `return name`', id='literal'),
        pytest.param(ports.missing_final_return, 'end with `return name`', id='missing-return'),
        pytest.param(statements.nested_definition, 'unsupported statement `FunctionDef`', id='nested-def'),
        pytest.param(statements.with_block, 'move it into a task', id='with'),
        pytest.param(statements.try_block, 'unsupported statement `Try`', id='try'),
        pytest.param(branches.early_return, 'unsupported statement `Return`', id='early-return'),
        pytest.param(branches.match_statement, 'end with `return name`', id='match'),
        pytest.param(branches.conditional_expression, 'end with `return name`', id='ifexp'),
    ],
)
def test_rejected_source_syntax_fails_during_build(declaration: GraphHandle, message: str) -> None:
    """Tier 1 rejects unsupported syntax before graph execution."""
    with pytest.raises(GraphLanguageError, match=message):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(assignments.reassigned_name, {'value': 2}, 5, id='rebound'),
        pytest.param(assignments.input_reassignment, {'value': 2}, 3, id='input-rebind'),
        pytest.param(assignments.annotated_assignment, {'value': 2}, 3, id='ann-assign'),
        pytest.param(branches.boolean_condition, {'value': 2, 'flag': True}, 3, id='boolean-condition'),
        pytest.param(branches.walrus_condition, {'value': 2, 'flag': False}, 4, id='walrus-condition'),
    ],
)
def test_python_source_syntax_executes(declaration: GraphHandle, inputs: dict[str, object], expected: int) -> None:
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, error, match',
    [
        pytest.param(statements.raise_statement, ValueError, 'graphs signal errors as values', id='raise'),
        pytest.param(statements.assert_statement, AssertionError, '^$', id='assert'),
    ],
)
def test_block_propagates_python_error(declaration: GraphHandle, error: type[Exception], match: str) -> None:
    with pytest.raises(error, match=match):
        run_get_node(declaration, value=0)


def test_argument_free_bind_emits_only_the_invocation() -> None:
    (call,) = calls.argument_free_bind.build()._require_template().steps
    assert isinstance(call, GraphCall)
    assert call.name == 'chain'


def test_nested_graph_builds_process_call() -> None:
    from aiida.engine.processes.graphs.ir import ProcessCall

    spec = calls.nested_multiply_add.build()._require_template()
    call = spec.steps[0]
    assert issubclass(GraphCall, ProcessCall)
    assert isinstance(call, GraphCall)
    assert call.body.identifier == f'{calls.__name__}.multiply_add'


def test_subgraph_ir_is_shared_by_cached_handle() -> None:
    spec = calls.reused_subgraph.build()._require_template()
    first = next(step for step in spec.steps if isinstance(step, GraphCall))
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    for arm in branch.branches:
        (call,) = arm.steps
        assert isinstance(call, GraphCall)
        assert call.body is first.body

    separate_call = calls.nested_multiply_add.build()._require_template().steps[0]
    assert isinstance(separate_call, GraphCall)
    assert separate_call.body is first.body


@pytest.mark.usefixtures('skip_source_check')
def test_subgraph_cache_distinguishes_redefined_functions() -> None:
    """A saved alias keeps its original body even after the graph name is rebound."""
    spec = calls.calls_redefined_child.build()._require_template()
    first, second, third = spec.steps
    assert isinstance(first, GraphCall) and isinstance(second, GraphCall) and isinstance(third, GraphCall)
    assert spec.step_names == ('original_child', 'redefined_child', 'original_child_2')
    assert first.body.identifier == second.body.identifier
    assert first.body is third.body
    assert first.body is not second.body
    nested = second.body.steps[0]
    assert isinstance(nested, GraphCall)
    assert nested.body is first.body
    assert first.body.steps[0].inputs == {'y': 1}
    assert second.body.steps[1].inputs == {'y': 10}


@pytest.mark.usefixtures('skip_source_check')
def test_redefined_graph_can_call_original_definition() -> None:
    """Calling a different function with the same qualified name is not recursion."""
    spec = calls.redefined_child.build()._require_template()
    first = spec.steps[0]
    assert isinstance(first, GraphCall)
    assert first.body.identifier == spec.identifier
    assert first.body.steps[0].inputs == {'y': 1}


@pytest.mark.usefixtures('skip_source_check')
@pytest.mark.parametrize(
    ('declaration', 'producer_ports'),
    [(branches.external_choice, ('result', 'result')), (branches.distinct_producer_ports, ('alpha', 'beta'))],
)
def test_branches_expose_region_bindings(declaration: GraphHandle, producer_ports: tuple[str, str]) -> None:
    from aiida.engine.processes.graphs.ir import BranchControl, ProcessCall

    spec = declaration.build()._require_template()
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    assert not isinstance(branch, ProcessCall)
    assert not hasattr(branch, 'input_ports')
    assert branch.input_declarations == (branch.body.input_declaration, branch.otherwise.input_declaration)
    assert branch.output_declaration == branch.body.output_declaration == branch.otherwise.output_declaration
    for arm, port in zip(branch.branches, producer_ports, strict=True):
        assert arm.outputs == {'selected_branch': Endpoint(step=arm.steps[0].id, port=port)}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_loops_expose_carried_bindings() -> None:
    from aiida.engine.processes.graphs.ir import LoopControl, ProcessCall

    spec = loops.countdown.build()._require_template()
    loop = next(step for step in spec.steps if isinstance(step, LoopControl))
    assert not isinstance(loop, ProcessCall)
    assert not hasattr(loop, 'output_ports')
    assert loop.input_declarations == (loop.body.input_declaration,)
    expected = {'value', 'condition', loop.condition_port}
    assert {name for name, _ in loop.output_declaration.fields} == expected
    assert set(loop.body.outputs) == expected


def test_namespace_loop_body_builds_nested_outputs() -> None:
    """A namespace rebound in a loop lowers to nested body outputs."""
    from aiida.engine.processes.graphs.ir import LoopControl

    spec = loops.loop_pair_sum.build()._require_template()
    [loop] = [step for step in spec.steps if isinstance(step, LoopControl)]
    assert set(loop.body.outputs) == {'pair', 'count', 'running', loop.condition_port}
    assert isinstance(loop.body.outputs['pair'], dict)
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('rounds', [0, 2])
def test_loop_output_into_dynamic_input(rounds: int) -> None:
    """A loop-carried namespace wires into an optional dynamic process input."""
    spec = workchains.loop_into_dynamic_input.build()._require_template()
    restored = GraphHandle(GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))))
    original = Dict({'answer': 42}).store()
    outputs, node = run_get_node(restored, text=original, rounds=rounds)
    assert node.is_finished_ok
    assert outputs['result'].uuid == original.uuid


def test_call_namespace_arms_build() -> None:
    """Namespace graph calls on both arms lower to root branch outputs."""
    spec = branches.call_namespace_both.build()._require_template()
    assert set(spec.outputs) == {'result'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_tracked_condition_requires_an_explicit_assignment() -> None:
    with pytest.raises(GraphLanguageError, match='tracked calls must be top-level assignments'):
        branches.direct_condition.build()
    spec = branches.computed_choice.build()._require_template()
    branch = next(step for step in spec.steps if isinstance(step, BranchControl))
    assert spec.step('is_positive').id in spec.predecessors(branch.id)


@pytest.mark.parametrize(
    'declaration, error, message',
    [
        pytest.param(
            branches.alias_namespace_mismatched,
            GraphLanguageError,
            'live local `chosen` needs an explicit supported state annotation',
            id='namespace-leaf',
        ),
        pytest.param(
            branches.alias_namespace_call_mismatched,
            GraphTypeCheckError,
            'must return the same outputs',
            id='namespace-call',
        ),
    ],
)
@pytest.mark.usefixtures('skip_source_check')
def test_mismatched_branch_outputs_fail_during_build(
    declaration: GraphHandle, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        declaration.build()


def test_namespace_return_builds_namespace_output() -> None:
    """A whole input namespace lowers to a namespace output."""
    spec = ports.namespace_return.build()._require_template()
    assert set(spec.outputs) == {'result'}
    outputs = spec.build_output_namespace()
    assert outputs['result']['settings']['nullable'].required is False
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_nested_outputs_build_nested_output() -> None:
    """A nested dict return lowers to a nested output."""
    spec = ports.nested_outputs.build()._require_template()
    assert set(spec.outputs) == {'outer'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_return_pair_builds_namespace_output() -> None:
    """A whole task-outputs namespace lowers to a namespace output."""
    spec = ports.return_pair.build()._require_template()
    assert set(spec.outputs) == {'result'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(
            branches.alias_namespace_both,
            id='alias-only',
            marks=pytest.mark.xfail(
                strict=True, raises=GraphLanguageError, reason='a pure Python branch cannot retain a PortModel alias'
            ),
        ),
        pytest.param(branches.alias_namespace_mixed, id='alias-and-tracked-call'),
    ],
)
def test_namespace_alias_arms_build(declaration: GraphHandle) -> None:
    """Whole-namespace alias arms lower with merged namespace outputs."""
    spec = declaration.build()._require_template()
    assert any(isinstance(step, BranchControl) for step in spec.steps)
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(
            branches.mismatched_type_branches,
            'graph output `result` has incompatible types: `Int` or `Float` cannot feed `Float`.',
            id='mismatched-types',
        ),
        pytest.param(
            calls.generic_str_input,
            'graph input `value` has incompatible types: `Str` cannot feed `Int` or `Float`.',
            id='generic-str',
        ),
        pytest.param(
            branches.forward_mismatch,
            'dependency `arithmetic_pair` to `add` has incompatible value and namespace declarations.',
            id='namespace-to-leaf',
        ),
        pytest.param(
            branches.forward_extra_field,
            'dependency `arithmetic_pair` to `read_sum` has unexpected field `product`.',
            id='namespace-extra-field',
        ),
    ],
)
@pytest.mark.usefixtures('skip_source_check')
def test_mismatched_contracts_fail_during_build(declaration: GraphHandle, message: str) -> None:
    """Wirings across incompatible contracts fail naming the context and both types."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        declaration.build()
    assert str(excinfo.value) == message


def test_incompatible_boundary_types_fail_during_build() -> None:
    with pytest.raises(GraphTypeCheckError, match='incompatible types'):
        ports.wrong_type.build()


def test_rejection_carries_source_location() -> None:
    pytest.importorskip('mypy')
    with pytest.raises(GraphTypeCheckError, match=r'missing.*\[name-defined\]') as caught:
        assignments.unbound.build()
    assert 'programs/assignments.py' in str(caught.value)
    assert 'result = add(x=value, y=missing)' in str(caught.value)
    assert '^~~~~~~' in str(caught.value)


@pytest.mark.usefixtures('aiida_profile_clean', 'skip_source_check')
def test_task_input_collection_contract_rejects_infinite_float() -> None:
    """A computed dictionary cannot pass a float into an integer member contract."""
    with pytest.raises(GraphRuntimeError, match='violates its state annotation'):
        run_get_node(ports.nonfinite_dict_value)


def test_malformed_forward_ref_rejected_during_build() -> None:
    """Unresolvable hints raise a build diagnostic instead of escaping as `SyntaxError`."""
    handle = python_block_graph(tasks.unhinted)
    with pytest.raises(GraphLanguageError, match='resolve type hints'):
        handle.build()


@pytest.mark.parametrize('version', ['0.2', '0.3', '0.4', '99'])
def test_graph_template_rejects_other_versions(version: str) -> None:
    data = {**calls.chain.build()._require_template().to_dict(), 'version': version}
    with pytest.raises(GraphTypeCheckError, match='cannot read a graph declaration'):
        GraphIR.from_dict(data)


def test_task_version_and_unknown_kind_rejection() -> None:
    task_data = tasks.add._task_spec.to_dict()
    task_data['version'] = '99'
    with pytest.raises(GraphTypeCheckError, match='cannot read a task declaration'):
        TaskIR.from_dict(task_data)
    data = calls.chain.build()._require_template().to_dict()
    data['tasks'][0]['kind'] = 'map'
    with pytest.raises(GraphTypeCheckError, match='unsupported graph step kind'):
        GraphIR.from_dict(data)
    with pytest.raises(GraphTypeCheckError, match='Unknown graph port declaration'):
        load_declaration({'kind': 'many', 'required': True})


def test_step_ids_survive_template_reordering() -> None:
    spec = calls.chain.build()._require_template()
    stored = spec.to_dict()
    stored['tasks'].reverse()
    restored = GraphIR.from_dict(stored)
    first, second = (step.id for step in spec.steps)
    assert restored.predecessors(second) == {first}
    assert restored.outputs == spec.outputs
    assert restored.step(first) == spec.step(first)


def test_malformed_declarations_name_the_missing_key() -> None:
    """Corrupted templates fail as `GraphTypeCheckError`, not `KeyError` or `TypeError`."""
    with pytest.raises(GraphTypeCheckError, match='malformed port declaration'):
        load_declaration({'kind': 'leaf'})
    with pytest.raises(GraphTypeCheckError, match='malformed port declaration'):
        load_declaration({'kind': 'namespace', 'required': True})
    with pytest.raises(GraphTypeCheckError, match='malformed dependency declaration'):
        Dependency.from_dict({'source': 0})
    with pytest.raises(GraphTypeCheckError, match='malformed endpoint declaration'):
        Endpoint.from_dict({'task': 0})
    data = calls.chain.build()._require_template().to_dict()
    del data['tasks']
    with pytest.raises(GraphTypeCheckError, match='malformed graph declaration'):
        GraphIR.from_dict(data)


def test_failing_default_factory_rejected() -> None:
    """A default factory that raises fails as `GraphTypeCheckError`."""
    from aiida.engine.processes.graphs.port_declarations import declaration_for_annotation

    def boom() -> int:
        raise ValueError('nope')

    with pytest.raises(GraphTypeCheckError, match='default factory failed'):
        declaration_for_annotation(int, default=boom)


def test_cyclic_and_invalid_dependencies() -> None:
    spec = calls.chain.build()._require_template()
    first, second = (step.id for step in spec.steps)
    with pytest.raises(GraphTypeCheckError, match='contain a cycle between'):
        replace(spec, dependencies=(*spec.dependencies, Dependency(second, first, 'result', 'x')))
    with pytest.raises(GraphTypeCheckError, match='contain a cycle between'):
        replace(spec, dependencies=(*spec.dependencies, OrderDependency(source=second, target=first)))
    with pytest.raises(GraphTypeCheckError, match='ordering dependency refers to unknown step'):
        replace(spec, dependencies=(*spec.dependencies, OrderDependency(source=first, target=StepId(999))))
    with pytest.raises(GraphTypeCheckError, match='must name both ports as strings'):
        Dependency(first, second, source_port='result', target_port=None)  # type: ignore[arg-type]
    with pytest.raises(GraphTypeCheckError, match='graph-input dependency must name an input port'):
        Dependency(Source.GRAPH_INPUT, first, source_port='', target_port='x')


def test_duplicate_step_ids_fail_validation() -> None:
    spec = calls.chain.build()._require_template()
    with pytest.raises(GraphTypeCheckError, match='step IDs must be unique'):
        replace(spec, steps=(*spec.steps, spec.steps[0]))


def test_duplicate_provenance_labels_fail_validation() -> None:
    spec = calls.chain.build()._require_template()
    first, second = spec.steps
    with pytest.raises(GraphTypeCheckError, match=f'duplicated: {first.name}'):
        replace(spec, steps=(first, replace(second, name=first.name)))


def test_boundary_mismatch_names_expected_and_received() -> None:
    """Stored input routes must agree with the declared graph boundary."""
    stored = calls.chain.build()._require_template().to_dict()
    expected = sorted(stored['inputs'])
    received = sorted([*expected, 'zzz'])
    stored['inputs']['zzz'] = []
    with pytest.raises(GraphTypeCheckError, match=re.escape(f'expected {expected}, received {received}')):
        GraphIR.from_dict(stored)


@pytest.mark.parametrize(
    ('mutate', 'message'),
    [
        pytest.param(
            lambda spec: replace(
                spec,
                dependencies=(*spec.dependencies, Dependency(Source.GRAPH_INPUT, StepId(999), 'x', 'x')),
            ),
            'unknown step',
            id='input',
        ),
        pytest.param(
            lambda spec: replace(
                spec,
                dependencies=(*spec.dependencies, Dependency(Source.GRAPH_INPUT, spec.steps[0].id, 'missing', 'x')),
            ),
            'unknown graph input',
            id='input-source',
        ),
        pytest.param(
            lambda spec: replace(
                spec, dependencies=(*spec.dependencies, Dependency(StepId(999), spec.steps[0].id, 'result', 'x'))
            ),
            'unknown step',
            id='dependency',
        ),
        pytest.param(
            lambda spec: replace(spec, outputs={'result': Endpoint(port='result', step=StepId(999))}),
            'unknown step',
            id='output-task',
        ),
        pytest.param(
            lambda spec: replace(spec, outputs={'result': Endpoint(port='nope', step=None)}),
            'must reference a declared leaf',
            id='output-port',
        ),
    ],
)
def test_invalid_endpoint_fails_validation(mutate, message) -> None:
    """A hand-built route to a missing task or port raises a diagnostic, not `KeyError`."""

    spec = calls.chain.build()._require_template()
    with pytest.raises(GraphTypeCheckError, match=message):
        mutate(spec)


def test_stored_nested_input_routes_must_match_boundary() -> None:
    """The stored routes and declaration must agree at a nested boundary too."""
    stored = calls.nested.build()._require_template().to_dict()
    call = next(step for step in stored['tasks'] if step['name'] == 'chain')
    call['body']['inputs']['zzz'] = []
    with pytest.raises(GraphTypeCheckError, match='graph boundary namespace must declare exactly the graph inputs'):
        GraphIR.from_dict(stored)


def test_dunder_main_function_gets_identifier() -> None:
    """Functions in `__main__` identify by module and name for pickled executors."""
    from aiida.engine.processes.graphs.lowering import _function_identifier

    namespace = {'__name__': '__main__'}
    exec(compile('def generated(value: int) -> int:\n    return value + 1\n', '<generated-id>', 'exec'), namespace)
    assert _function_identifier(namespace['generated']) == '__main__:generated'


def test_dunder_main_task_round_trips_through_pickle() -> None:
    """Tasks defined in `__main__` persist through pickled executors, not imports."""

    namespace = {'__name__': '__main__'}
    exec(
        compile('def generated(value: int) -> int:\n    return value + 1\n', '<generated-task>', 'exec'),
        namespace,
    )
    handle = task(namespace['generated'])
    assert handle._task_spec.executor.payload is not None
    restored = TaskIR.from_dict(json.loads(json.dumps(handle._task_spec.to_dict())))
    assert isinstance(restored.process_class, type)
    assert restored.process_class.__name__ == handle._task_spec.process_class.__name__


@pytest.mark.parametrize(
    ('target', 'exception', 'message'),
    [
        pytest.param(tasks.unannotated_function, GraphTypeCheckError, 'return annotation', id='unannotated'),
        pytest.param(tasks.kwargs_function, GraphTypeCheckError, 'fixed inputs', id='kwargs'),
        pytest.param(tasks.args_function, GraphTypeCheckError, 'fixed inputs', id='args'),
        pytest.param(DummyProcess, GraphTypeCheckError, 'a `CalcJob` subclass', id='process-class'),
        pytest.param(tasks.calc_addition, GraphTypeCheckError, 'undecorated function', id='process-function'),
    ],
)
def test_task_registration_rejects_excluded_contracts(target, exception, message) -> None:
    """Task registration rejects unsupported contracts with a diagnostic."""

    with pytest.raises(exception, match=message):
        task(target)


def test_task_registration_rejects_workchain_dynamic_outputs() -> None:
    """Task registration rejects a `WorkChain` with dynamic outputs."""
    from aiida.engine import WorkChain
    from aiida.orm import Int

    class DynamicOutputsWorkChain(WorkChain):
        """A `WorkChain` with dynamic outputs, unrepresentable as static leaves."""

        @classmethod
        def define(cls, spec) -> None:  # type: ignore[override]
            super().define(spec)
            spec.input('x', valid_type=Int)
            spec.output('result', valid_type=Int)
            spec.outputs.dynamic = True
            spec.outline(cls.step)

        def step(self):
            """Placeholder step; registration rejects the spec before running."""

    with pytest.raises(GraphTypeCheckError, match='static outputs'):
        task(DynamicOutputsWorkChain)


def test_task_registration_accepts_workchain_output_namespace() -> None:
    """Task registration accepts a `WorkChain` exposing a static output namespace."""
    from aiida.engine import WorkChain
    from aiida.orm import Int

    class NamespacedOutputsWorkChain(WorkChain):
        """A `WorkChain` with a static `PortNamespace` output."""

        @classmethod
        def define(cls, spec) -> None:  # type: ignore[override]
            super().define(spec)
            spec.input('x', valid_type=Int)
            spec.output_namespace('nested')
            spec.output('nested.value', valid_type=Int)
            spec.outline(cls.step)

        def step(self):
            """Placeholder step; registration only checks the spec."""

    handle = task(NamespacedOutputsWorkChain)
    assert 'nested' in handle.spec().outputs


def test_task_registration_rejects_nested_dynamic_output_namespace() -> None:
    """Task registration rejects a static namespace holding a dynamic namespace."""
    from aiida.engine import WorkChain
    from aiida.orm import Int

    class NestedDynamicOutputsWorkChain(WorkChain):
        """A `WorkChain` with a dynamic namespace nested in a static one."""

        @classmethod
        def define(cls, spec) -> None:  # type: ignore[override]
            super().define(spec)
            spec.input('x', valid_type=Int)
            spec.output_namespace('nested')
            spec.output_namespace('nested.inner', dynamic=True)
            spec.outline(cls.step)

        def step(self):
            """Placeholder step; registration rejects the spec before running."""

    with pytest.raises(GraphTypeCheckError, match='static outputs'):
        task(NestedDynamicOutputsWorkChain)


def test_graph_body_rejects_local_class_definition() -> None:
    """Local process class definitions are rejected with module-scope guidance."""
    with pytest.raises(GraphLanguageError, match='unsupported statement `ClassDef`'):
        statements.local_class.build()


def test_task_registration_rejects_local_function() -> None:
    """Task registration rejects functions outside module scope."""

    def local_function(x: int) -> int:
        return x

    with pytest.raises(GraphLanguageError, match='module scope'):
        task(local_function)


def test_loop_condition_must_be_threaded_state() -> None:
    """A loop whose condition is not loop state fails naming the loop."""
    spec = loops.countdown.build()._require_template()
    tasks = list(spec.steps)
    index = next(n for n, task in enumerate(tasks) if isinstance(task, LoopControl))
    tasks[index] = replace(tasks[index], condition_port='zzz')
    with pytest.raises(GraphTypeCheckError, match='must take its condition as state'):
        replace(spec, steps=tuple(tasks))
