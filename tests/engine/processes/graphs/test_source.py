###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build-only contracts for straight-line source graphs."""

import copy
import importlib
import json
import re
import typing as t
from dataclasses import replace

import pytest

from aiida.common.exceptions import GraphError, GraphLanguageError, GraphTypeCheckError, MissingRequiredInputsError
from aiida.engine.processes.graphs.inputs import _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import Dependency, Endpoint, GraphIR, LoopControl, Route, TaskIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.shapes import load_shape
from tests.engine.processes.graphs.programs import (
    assignments,
    branches,
    calls,
    expressions,
    loops,
    parameters,
    ports,
    statements,
    tasks,
)
from tests.utils.processes import DummyProcess


def test_graph_cannot_be_called_directly() -> None:
    with pytest.raises(GraphError, match='declares a graph'):
        calls.chain(x=1, y=2)


def test_build_does_not_invoke_graph_or_task_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise AssertionError('must not invoke a task while lowering')

    monkeypatch.setattr(tasks.add.process_class, '_func', staticmethod(fail))
    spec = calls.chain.build()
    assert spec.task_names == ('add', 'add_2')
    assert spec.dependencies == (Dependency('add', 'add_2', 'result', 'x'),)
    assert spec.inputs == {'x': (('add', 'x'),), 'y': (('add', 'y'), ('add_2', 'y'))}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_signed_literals_keep_their_sign() -> None:
    assert parameters.signed_literals.build().tasks[0].inputs == {'x': -3, 'y': 1}


def test_optional_collection_keeps_both_types() -> None:
    spec = parameters.optional_collection.build()
    assert spec.build_input_namespace()['values'].valid_type == (list, type(None))


def test_optional_output_round_trips_through_serialization() -> None:
    spec = calls.optional_result.build()
    assert spec.output_typehints == {'result': (int, type(None))}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_region_unknown_name_points_at_use() -> None:
    """An unknown name in a loop body is reported at its use, not the body start."""
    with pytest.raises(GraphLanguageError, match='zz_missing_value') as caught:
        loops.unknown_name_in_loop.build()
    assert 'total = add(x=total, y=zz_missing_value)' in str(caught.value)


def test_reserved_branch_name_builds() -> None:
    """A task named like generated step names does not collide with branch controls."""
    assert 'branch_2_2' in branches.reserved_branch_name.build().task_names


def _prepared(spec: GraphIR, given: dict[str, t.Any]) -> dict[str, t.Any]:
    """Fill a graph's launch inputs with its declared defaults."""
    return _prepare_graph_inputs(spec.build_input_namespace(), given, spec.identifier)


def test_factory_defaults_are_independent_per_launch() -> None:
    spec = parameters.factory_defaults.build()
    first = _prepared(spec, {'settings': {}})
    second = _prepared(spec, {'settings': {}})
    assert first == second == {'settings': {'values': []}}
    first['settings']['values'].append(1)
    assert second == {'settings': {'values': []}}
    assert _prepared(GraphIR.from_dict(spec.to_dict()), {'settings': {}}) == second


def test_graph_declarations_can_be_reloaded() -> None:
    before = parameters.default_parameter.build().to_dict()
    importlib.reload(parameters)
    assert parameters.default_parameter.build().to_dict() == before


def test_declared_spec_round_trips_through_json() -> None:
    spec = calls.multiply_add.build()
    restored = GraphIR.from_dict(json.loads(json.dumps(spec.to_dict())))
    assert restored.to_dict() == spec.to_dict()
    assert restored.identifier == f'{calls.__name__}:multiply_add'
    assert set(restored.outputs) == {'result'}


def test_declared_union_input_rejected() -> None:
    """Union declarations are rejected; optional static inputs need no declaration."""
    from aiida.calculations.shell import ShellJob
    from aiida.engine.processes.graphs.lowering import task as declare_task
    from aiida.orm import RemoteData, SinglefileData

    with pytest.raises(GraphTypeCheckError, match='takes `Data` subclasses'):
        declare_task(ShellJob, inputs={'x': RemoteData | None}, outputs={'stdout': SinglefileData})
    with pytest.raises(GraphTypeCheckError, match='takes `Data` subclasses'):
        declare_task(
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
    spec = declaration.build()
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))) == spec


def test_identifier_includes_module() -> None:
    assert calls.labelled.identifier == f'{calls.__name__}:labelled'
    assert calls.labelled.build().identifier == f'{calls.__name__}:labelled'
    assert calls.chain.build().identifier == f'{calls.__name__}:chain'


def test_graph_rejects_identifier_argument() -> None:
    from aiida.engine import graph

    with pytest.raises(TypeError, match="unexpected keyword argument 'identifier'"):
        graph(identifier='custom-label')


def test_task_alias_does_not_collide_with_generated_name() -> None:
    assert len(calls.collision.build().tasks) == 3


def test_parameter_defaults_fill_missing_inputs() -> None:
    """Literal parameter defaults apply without passing the input."""
    spec = parameters.default_parameter.build()
    assert _prepared(spec, {}) == {'value': 2}
    assert _prepared(spec, {'value': 5}) == {'value': 5}


def test_required_non_nullable_none_is_missing() -> None:
    """An explicit `None` for a required non-nullable port reads as absent."""
    spec = calls.chain.build()
    with pytest.raises(MissingRequiredInputsError, match='x'):
        _prepared(spec, {'x': None, 'y': 2})


def test_nullable_none_stays_a_value() -> None:
    """An explicit `None` for a nullable port stays a value."""
    spec = parameters.optional_collection.build()
    assert _prepared(spec, {'values': None}) == {'values': None}


def test_defaulted_none_falls_back_to_default() -> None:
    """An explicit `None` for a defaulted non-nullable port yields the default."""
    spec = parameters.default_parameter.build()
    assert _prepared(spec, {'value': None}) == {'value': 2}


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(calls.expanded_task_arguments, 'only a namespace-typed name spreads', id='expanded'),
        pytest.param(calls.recursive_call, 'Recursive graph call', id='recursive'),
        pytest.param(calls.missing_task_input, 'is missing required inputs', id='missing-input'),
        pytest.param(calls.unregistered_call, 'unregistered call', id='unregistered'),
        pytest.param(calls.builtin_call, 'wrap it in a task', id='builtin'),
        pytest.param(calls.unknown_call, 'check the spelling', id='unknown'),
        pytest.param(calls.starred_call, 'list each input by name', id='starred'),
        pytest.param(calls.spread_missing, 'is missing required inputs', id='spread-missing'),
        pytest.param(calls.spread_leaf, 'only a namespace-typed name spreads', id='spread-leaf'),
        pytest.param(calls.spread_override, 'given twice', id='spread-override'),
        pytest.param(calls.spread_double, 'given twice', id='spread-double'),
        pytest.param(calls.spread_extra, 'matches no input', id='spread-extra'),
        pytest.param(calls.forwarded_unknown, 'only tasks and graphs forward', id='forwarded-unknown'),
        pytest.param(calls.forwarded_exclude_unknown, 'matches no input here', id='forwarded-exclude-unknown'),
        pytest.param(calls.namespaced_unknown, 'unknown name', id='namespaced-unknown'),
        pytest.param(calls.namespaced_shadowed, 'both a wire and a declaration', id='namespaced-shadowed'),
        pytest.param(branches.namespaced_shadowed, 'both a wire and a declaration', id='namespaced-shadowed-branch'),
        pytest.param(calls.list_argument, 'provide collections as graph inputs', id='list'),
        pytest.param(expressions.arithmetic_expression, 'cannot feed', id='expression'),
        pytest.param(expressions.nonfinite_literal, 'inline numbers must be finite', id='nonfinite-literal'),
        pytest.param(expressions.fstring_argument, 'without `!s`', id='fstring'),
        pytest.param(assignments.reassigned_name, 'assign each result a new name', id='rebound'),
        pytest.param(assignments.input_reassignment, 'recorded once at launch', id='input-rebind'),
        pytest.param(assignments.unbound, 'is not known here', id='unbound'),
        pytest.param(assignments.attribute_assignment, 'assign to a plain name', id='attribute'),
        pytest.param(assignments.augmented_assignment, 'assign each result a new name', id='aug-assign'),
        pytest.param(assignments.annotated_assignment, 'drop the annotation', id='ann-assign'),
        pytest.param(loops.augassign_top, 'assign each result a new name', id='augassign-top'),
        pytest.param(loops.augassign_power, 'not supported inline', id='augassign-power'),
        pytest.param(loops.augassign_member, 'rebinds a whole wire', id='augassign-member'),
        pytest.param(loops.augassign_unknown, 'is not known here', id='augassign-unbound'),
        pytest.param(loops.alias_in_loop, 'before the loop instead', id='loop-fresh-alias'),
        pytest.param(loops.for_else, 'take no else', id='for-else'),
        pytest.param(loops.for_unpack, 'bind one item name', id='for-unpack'),
        pytest.param(loops.for_call, 'by name', id='for-call'),
        pytest.param(loops.for_rebind, 'stays fixed', id='for-rebind'),
        pytest.param(loops.range_arity, 'one to three positional', id='range-arity'),
        pytest.param(loops.range_zero_step, 'must not be zero', id='range-zero-step'),
        pytest.param(loops.range_float, 'is an integer, not', id='range-float'),
        pytest.param(loops.range_shadow, 'overwrite the wire it shadows', id='range-shadow'),
        pytest.param(loops.range_rebind, 'advances itself', id='range-rebind'),
        pytest.param(loops.break_else_arm, 'taken arm', id='break-else'),
        pytest.param(loops.while_else, 'no else', id='while-else'),
        pytest.param(loops.fanout, 'before the loop instead', id='fanout'),
        pytest.param(loops.list_comprehension, 'write out one call per value', id='listcomp'),
        pytest.param(loops.fresh_name_in_loop, 'before the loop instead', id='loop-fresh-name'),
        pytest.param(branches.loop_arm_two_names, 'exposes one wire', id='loop-arm-names'),
        pytest.param(parameters.variadic_parameters, 'list each input separately', id='variadic'),
        pytest.param(parameters.infinite_default, 'finite JSON', id='infinite-default'),
        pytest.param(ports.literal_return, 'return a task output or graph input', id='literal'),
        pytest.param(assignments.nonfinite_literal_binding, 'inline numbers must be finite', id='nonfinite-binding'),
        pytest.param(assignments.literal_direct_return, 'pass the value to a task', id='literal-direct'),
        pytest.param(ports.make_config, "unregistered call 'Configuration'", id='make-config'),
        pytest.param(ports.missing_final_return, 'end the graph with a return', id='missing-return'),
        pytest.param(ports.nonfinite_dict_value, 'finite JSON', id='nonfinite-dict'),
        pytest.param(statements.nested_definition, 'move it into a task', id='nested-def'),
        pytest.param(statements.with_block, r'only `with dataflow\(\):`', id='with'),
        pytest.param(statements.try_block, 'move it into a task', id='try'),
        pytest.param(statements.raise_statement, 'move it into a task', id='raise'),
        pytest.param(statements.assert_statement, 'move it into a task', id='assert'),
        pytest.param(branches.match_statement, 'end the graph with a return', id='match'),
        pytest.param(branches.else_return, 'taken arm', id='else-return'),
        pytest.param(branches.dead_after_return, 'never runs', id='dead-after-return'),
        pytest.param(branches.early_return_trailing, 'one following `return`', id='early-return-trailing'),
        pytest.param(branches.nested_early_return, 'end its branch arm directly', id='nested-early-return'),
        pytest.param(branches.boolean_condition, 'must be boolean', id='boolop'),
        pytest.param(branches.walrus_condition, 'discards a value', id='walrus'),
        pytest.param(loops.loop_return_trailing, 'lead directly', id='loop-return-trailing'),
        pytest.param(loops.loop_return_call_fallback, 'plain name', id='loop-return-call-fallback'),
        pytest.param(loops.loop_return_nested, 'flatten the test', id='loop-return-nested'),
        pytest.param(loops.loop_return_else_only, 'test the exit first', id='loop-return-else-only'),
        pytest.param(loops.loop_return_nested_loop, 'lead directly', id='loop-return-nested-loop'),
        pytest.param(loops.loop_return_mapping, 'bind the fields first', id='loop-return-mapping'),
    ],
)
def test_rejected_source_syntax_fails_during_build(declaration: GraphHandle, message: str) -> None:
    """Rejected syntax raises before graph execution."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()


def test_nested_graph_builds_subgraph_task() -> None:
    from aiida.engine.processes.graphs.ir import SubgraphTask

    spec = calls.nested_multiply_add.build()
    assert isinstance(spec.tasks[0], SubgraphTask)
    assert spec.tasks[0].body.identifier == f'{calls.__name__}:multiply_add'


def test_branches_build_control_tasks() -> None:
    from aiida.engine.processes.graphs.ir import BranchControl

    spec = branches.external_choice.build()
    assert isinstance(spec.tasks[0], BranchControl)
    assert set(spec.tasks[0].body.outputs) == {'result'}
    assert set(spec.tasks[0].otherwise.outputs) == {'result'}


def test_loops_build_control_tasks() -> None:
    from aiida.engine.processes.graphs.ir import LoopControl

    spec = loops.countdown.build()
    assert isinstance(spec.tasks[0], LoopControl)
    assert set(spec.tasks[0].body.outputs) == {'value', 'condition'}
    called = loops.countdown_call.build()
    assert isinstance(called.tasks[1], LoopControl)
    assert set(called.tasks[1].body.outputs) == {'value', 'condition'}


def test_namespace_loop_body_builds_nested_outputs() -> None:
    """A namespace rebound in a loop lowers to nested body outputs."""
    from aiida.engine.processes.graphs.ir import LoopControl

    spec = loops.loop_pair_sum.build()
    [task] = [task for task in spec.tasks if isinstance(task, LoopControl)]
    assert set(task.body.outputs) == {'pair', 'count', 'condition'}
    assert isinstance(task.body.outputs['pair'], dict)
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_call_namespace_arms_build() -> None:
    """Namespace graph calls on both arms lower to root branch outputs."""
    spec = branches.call_namespace_both.build()
    assert set(spec.outputs) == {'result'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_inline_condition_matches_bound_form() -> None:
    """An inline predicate call lowers like its explicit assignment form."""
    inline = branches.inline_condition.build().to_dict()
    bound = branches.computed_choice.build().to_dict()
    inline.pop('identifier')
    bound.pop('identifier')
    assert inline == bound


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(branches.mismatched_branches, id='leaf-names'),
        pytest.param(branches.alias_namespace_mismatched, id='namespace-leaf'),
        pytest.param(branches.alias_namespace_call_mismatched, id='namespace-call'),
    ],
)
def test_mismatched_branch_outputs_fail_during_build(declaration: GraphHandle) -> None:
    with pytest.raises(GraphTypeCheckError, match='same outputs'):
        declaration.build()


def test_namespace_return_builds_namespace_output() -> None:
    """A whole input namespace lowers to a namespace output."""
    spec = ports.namespace_return.build()
    assert set(spec.outputs) == {'result'}
    outputs = spec.build_output_namespace()
    assert outputs['result']['settings']['nullable'].required is False
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_nested_outputs_build_nested_output() -> None:
    """A nested dict return lowers to a nested output."""
    spec = ports.nested_outputs.build()
    assert set(spec.outputs) == {'outer'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_return_pair_builds_namespace_output() -> None:
    """A whole task-outputs namespace lowers to a namespace output."""
    spec = ports.return_pair.build()
    assert set(spec.outputs) == {'result'}
    assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


def test_namespace_alias_arms_build() -> None:
    """Whole-namespace alias arms lower with merged namespace outputs."""
    from aiida.engine.processes.graphs.ir import BranchControl

    for declaration in (branches.alias_namespace_both, branches.alias_namespace_mixed):
        spec = declaration.build()
        assert any(isinstance(task, BranchControl) for task in spec.tasks)
        assert GraphIR.from_dict(spec.to_dict()).to_dict() == spec.to_dict()


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(
            branches.mismatched_type_branches,
            'branch `branch_1` has incompatible types: `Int` cannot feed `Float`.',
            id='mismatched-types',
        ),
        pytest.param(
            calls.generic_str_input,
            'graph input `value` has incompatible types: `Str` cannot feed `Int` or `Float`.',
            id='generic-str',
        ),
        pytest.param(
            branches.alias_mismatched,
            'branch `branch_1` has incompatible types: `Int` cannot feed `Str`.',
            id='alias-mismatched',
        ),
        pytest.param(
            branches.literal_mismatched,
            'branch `branch_1` has incompatible types: `Int` cannot feed `Str`.',
            id='literal-mismatched',
        ),
        pytest.param(
            branches.forward_mismatch,
            'dependency `arithmetic_pair` to `add` has incompatible value and namespace shapes.',
            id='namespace-to-leaf',
        ),
        pytest.param(
            branches.forward_extra_field,
            'dependency `arithmetic_pair` to `read_sum` has unexpected field `product`.',
            id='namespace-extra-field',
        ),
    ],
)
def test_mismatched_contracts_fail_during_build(declaration: GraphHandle, message: str) -> None:
    """Wirings across incompatible contracts fail naming the context and both types."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        declaration.build()
    assert str(excinfo.value) == message


def test_mismatched_branch_types_fail_during_build() -> None:
    """Branches returning incompatible types fail naming the context."""
    with pytest.raises(GraphTypeCheckError, match='incompatible types'):
        branches.mismatched_type_branches.build()


def test_ordering_dependency_carries_no_value() -> None:
    """An `after` dependency orders graph steps without wiring an output value."""
    specification = calls.ordered_named.build()
    assert [(edge.source, edge.target, edge.source_port, edge.target_port) for edge in specification.dependencies] == [
        ('prepare', 'add', None, None)
    ]


def test_incompatible_boundary_types_fail_during_build() -> None:
    with pytest.raises(GraphTypeCheckError, match='incompatible types'):
        ports.wrong_type.build()


def test_rejection_carries_source_location() -> None:
    with pytest.raises(GraphLanguageError) as caught:
        assignments.unbound.build()
    assert 'programs/assignments.py' in str(caught.value)
    assert 'is not known here' in str(caught.value)
    assert '^' in str(caught.value)


def test_nonfinite_dict_value_rejected() -> None:
    """Dictionary literal values must be finite JSON."""
    with pytest.raises(GraphLanguageError, match='dictionary values must be finite'):
        ports.nonfinite_dict_value.build()


def test_nonliteral_dict_entry_rejected() -> None:
    """Dictionary entries holding names point at the offending value."""
    with pytest.raises(GraphLanguageError, match='must be a literal value'):
        ports.nonliteral_dict_value.build()


def test_malformed_forward_ref_rejected() -> None:
    """Unresolvable hints raise a diagnostic instead of escaping as `SyntaxError`."""
    with pytest.raises(GraphLanguageError, match='Cannot resolve type hints'):
        GraphHandle(tasks.unhinted)


def test_spec_version_and_unknown_task_kind_rejection() -> None:
    data = calls.chain.build().to_dict()
    data['version'] = '99'
    with pytest.raises(GraphTypeCheckError, match='cannot read a graph declaration'):
        GraphIR.from_dict(data)
    task_data = tasks.add._task_spec.to_dict()
    task_data['version'] = '99'
    with pytest.raises(GraphTypeCheckError, match='cannot read a task declaration'):
        TaskIR.from_dict(task_data)
    data = calls.chain.build().to_dict()
    data['tasks'][0]['kind'] = 'scatter'
    with pytest.raises(GraphTypeCheckError, match='unsupported graph task kind'):
        GraphIR.from_dict(data)
    with pytest.raises(GraphTypeCheckError, match='Unknown graph value shape'):
        load_shape({'kind': 'many', 'required': True})


def test_malformed_declarations_name_the_missing_key() -> None:
    """Corrupted templates fail as `GraphTypeCheckError`, not `KeyError` or `TypeError`."""
    with pytest.raises(GraphTypeCheckError, match='malformed shape declaration'):
        load_shape({'kind': 'leaf'})
    with pytest.raises(GraphTypeCheckError, match='malformed shape declaration'):
        load_shape({'kind': 'namespace', 'required': True})
    assert Dependency.from_dict({'source': 'add', 'target': 'add_2', 'bogus': 1}) == Dependency('add', 'add_2')
    with pytest.raises(GraphTypeCheckError, match='malformed dependency declaration'):
        Dependency.from_dict({'source': 'add'})
    with pytest.raises(GraphTypeCheckError, match='malformed endpoint declaration'):
        Endpoint.from_dict({'task': 'add'})
    data = calls.chain.build().to_dict()
    del data['tasks']
    with pytest.raises(GraphTypeCheckError, match='malformed graph declaration'):
        GraphIR.from_dict(data)


def test_failing_default_factory_rejected() -> None:
    """A default factory that raises fails as `GraphTypeCheckError`."""
    from aiida.engine.processes.graphs.shapes import shape_for_annotation

    def boom() -> int:
        raise ValueError('nope')

    with pytest.raises(GraphTypeCheckError, match='default factory failed'):
        shape_for_annotation(int, default=boom)


def test_cyclic_and_invalid_ordering_dependencies() -> None:
    spec = calls.chain.build()
    with pytest.raises(GraphTypeCheckError, match='contain a cycle between'):
        replace(spec, dependencies=(*spec.dependencies, Dependency('add_2', 'add')))
    with pytest.raises(GraphTypeCheckError, match='both ports'):
        Dependency('add', 'add_2', source_port='result')


def test_duplicate_task_names_name_the_duplicates() -> None:
    """Duplicate step names fail naming every duplicated name."""
    spec = calls.chain.build()
    duplicated = spec.tasks[0].name
    with pytest.raises(GraphTypeCheckError, match=f'duplicated: {duplicated}'):
        replace(spec, tasks=(*spec.tasks, spec.tasks[0]))


def test_boundary_mismatch_names_expected_and_received() -> None:
    """A boundary declaring the wrong inputs fails naming both sides."""
    spec = calls.chain.build()
    expected = sorted(spec.build_input_namespace().keys())
    received = sorted([*expected, 'zzz'])
    with pytest.raises(GraphTypeCheckError, match=re.escape(f'expected {expected}, received {received}')):
        replace(spec, inputs={**spec.inputs, 'zzz': ()})


@pytest.mark.parametrize(
    ('mutate', 'message'),
    [
        pytest.param(
            lambda spec: replace(
                spec,
                inputs={
                    name: tuple(Route('missing', route.port) for route in routes)
                    for name, routes in spec.inputs.items()
                },
            ),
            'unknown task',
            id='input',
        ),
        pytest.param(
            lambda spec: replace(spec, dependencies=(*spec.dependencies, Dependency('missing', spec.task_names[0]))),
            'unknown task',
            id='dependency',
        ),
        pytest.param(
            lambda spec: replace(spec, outputs={'result': Endpoint(port='result', task='missing')}),
            'unknown task',
            id='output-task',
        ),
        pytest.param(
            lambda spec: replace(spec, outputs={'result': Endpoint(port='nope', task=None)}),
            'must reference a declared leaf',
            id='output-port',
        ),
    ],
)
def test_invalid_endpoint_fails_validation(mutate, message) -> None:
    """A hand-built route to a missing task or port raises a diagnostic, not `KeyError`."""

    spec = calls.chain.build()
    with pytest.raises(GraphTypeCheckError, match=message):
        mutate(spec)


def test_mutated_nested_inputs_fail_port_validation() -> None:
    """Mutating a nested body past its boundary fails validation naming the task."""
    from aiida.engine.processes.graphs.ir import SubgraphTask
    from aiida.engine.processes.graphs.validate import validate_graph

    spec = copy.deepcopy(calls.nested.build())
    task = spec.task('chain')
    assert isinstance(task, SubgraphTask)
    task.body.inputs['zzz'] = ()
    with pytest.raises(GraphTypeCheckError, match='task `chain` declares ports'):
        validate_graph(spec)


def test_dunder_main_function_gets_identifier() -> None:
    """Functions in `__main__` identify by module and name for pickled executors."""
    from aiida.engine.processes.graphs.lowering import _function_identifier

    namespace = {'__name__': '__main__'}
    exec(compile('def generated(value: int) -> int:\n    return value + 1\n', '<generated-id>', 'exec'), namespace)
    assert _function_identifier(namespace['generated']) == '__main__:generated'


def test_dunder_main_task_round_trips_through_pickle() -> None:
    """Tasks defined in `__main__` persist through pickled executors, not imports."""
    from aiida.engine.processes.graphs.lowering import task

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
        pytest.param(tasks.after_parameter, GraphTypeCheckError, 'reserved for source graph', id='after-parameter'),
    ],
)
def test_task_registration_rejects_excluded_contracts(target, exception, message) -> None:
    """Task registration rejects unsupported contracts with a diagnostic."""
    from aiida.engine.processes.graphs.lowering import task

    with pytest.raises(exception, match=message):
        task(target)


def test_task_registration_rejects_workchain_dynamic_outputs() -> None:
    """Task registration rejects a `WorkChain` with dynamic outputs."""
    from aiida.engine import WorkChain
    from aiida.engine.processes.graphs.lowering import task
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
    from aiida.engine.processes.graphs.lowering import task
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
    from aiida.engine.processes.graphs.lowering import task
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


def test_graph_body_rejects_inline_class_definition() -> None:
    """Inline process class definitions are rejected with module-scope guidance."""
    from tests.engine.processes.graphs.programs import inline_definitions

    with pytest.raises(GraphLanguageError, match='define process classes at module scope'):
        inline_definitions.inline_class.build()


def test_task_registration_rejects_local_function() -> None:
    """Task registration rejects functions outside module scope."""
    from aiida.engine.processes.graphs.lowering import task

    def local_function(x: int) -> int:
        return x

    with pytest.raises(GraphLanguageError, match='module scope'):
        task(local_function)


def test_loop_condition_must_be_threaded_state() -> None:
    """A loop whose condition is not loop state fails naming the loop."""
    spec = loops.countdown.build()
    tasks = list(spec.tasks)
    index = next(n for n, task in enumerate(tasks) if isinstance(task, LoopControl))
    tasks[index] = replace(tasks[index], condition_port='zzz')
    with pytest.raises(GraphTypeCheckError, match='must take its condition as state'):
        replace(spec, tasks=tuple(tasks))
