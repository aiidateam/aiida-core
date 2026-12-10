###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Declared task failures in source contracts, IR and process runs."""

import json
import typing as t

import pytest

from aiida.calculations.shell import ShellJob
from aiida.common.exceptions import GraphError, GraphLanguageError, GraphTypeCheckError, GraphValidationError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine import CalcJob, ExitCode, Failure, Result, task
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import BranchControl, FailureCapture, GraphIR, ProcessTask, TaskIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.results import _result_contract
from aiida.manage.caching import enable_caching
from aiida.orm import CalculationNode, WorkflowNode, load_node
from aiida.workflows.arithmetic.multiply_add import MultiplyAddWorkChain
from tests.engine.processes.graphs.programs import results, shelljobs, workchains
from tests.engine.processes.graphs.programs.results import NegativeNumerator, ZeroDenominator

pytestmark = pytest.mark.presto


@pytest.mark.parametrize('failures', [ZeroDenominator, ZeroDenominator | NegativeNumerator])
def test_result_failure_types(failures: t.Any) -> None:
    success, kinds = _result_contract(Result[float, failures])
    assert success is float
    assert kinds == (t.get_args(failures) or (failures,))


@pytest.mark.parametrize('invalid', [int, ExitCode, ZeroDenominator | None])
def test_result_rejects_non_failure_types(invalid: t.Any) -> None:
    with pytest.raises(GraphTypeCheckError, match='Failure subclass'):
        _result_contract(Result[float, invalid])


def test_failure_has_no_status() -> None:
    failure = ZeroDenominator('Cannot divide by {denominator}', invalidates_cache=True).format(denominator='zero')
    assert isinstance(failure, Failure)
    assert not isinstance(failure, ExitCode)
    assert not hasattr(failure, 'status')
    assert failure.message == 'Cannot divide by zero'
    assert failure.invalidates_cache


def test_plain_annotation_has_no_contract() -> None:
    assert _result_contract(float) == (float, ())


def test_calcjob_task_failure_mapping_round_trip() -> None:
    placed = shelljobs.recover_failing.build().step('fail')
    assert isinstance(placed, ProcessTask)
    kind = ShellJob.ExitCodes.ERROR_COMMAND_FAILED
    identifier = get_object_loader().identify_object(kind)
    assert placed.spec.failure_types[identifier] == ShellJob.spec().exit_codes.ERROR_COMMAND_FAILED.status
    restored = TaskIR.from_dict(json.loads(json.dumps(placed.spec.to_dict())))
    assert restored.failure_types == placed.spec.failure_types


def test_process_failure_types_use_spec_labels() -> None:
    exit_codes = MultiplyAddWorkChain.ExitCodes
    assert exit_codes is MultiplyAddWorkChain.ExitCodes
    assert list(vars(exit_codes)) == ['ERROR_NEGATIVE_NUMBER']
    failure_type = exit_codes.ERROR_NEGATIVE_NUMBER
    assert issubclass(failure_type, Failure)
    loader = get_object_loader()
    identifier = loader.identify_object(failure_type)
    assert identifier.endswith(':MultiplyAddWorkChain.ExitCodes.ERROR_NEGATIVE_NUMBER')
    assert loader.load_object(identifier) is failure_type
    assert vars(ShellJob.ExitCodes).keys().isdisjoint(CalcJob.spec().exit_codes)


def test_inferred_process_errors_round_trip() -> None:
    """A caught graph call retains the generated failure type's identifier."""
    graph = workchains.recover_using_spec.build()
    step = graph.step('flaky_chain_from_spec')
    assert isinstance(step, ProcessTask)
    kind = workchains.FlakyChain.ExitCodes.ERROR_UNSTABLE
    assert step.spec.failure_types == {get_object_loader().identify_object(kind): 410}
    bindings = step.result_binding
    assert isinstance(bindings, tuple)
    success, failure = bindings
    assert success.path == step.success_port
    assert [name for name, _ in step.output_declaration.fields] == ['result']
    assert not success.declaration.required
    assert failure == step.failure_output
    assert failure.path not in step.output_ports()
    assert failure.declaration.types == (kind,)
    assert GraphIR.from_dict(json.loads(json.dumps(graph.to_dict()))) == graph


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('fail, expected', [(False, 'result:1.0'), (True, 'result:0.0')])
def test_workchain_catches_spec_error(fail: bool, expected: str) -> None:
    outputs, node = run_get_node(workchains.recover_using_spec, fail=fail)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_spec_errors_are_not_caught_by_default() -> None:
    outputs, node = run_get_node(workchains.uncaught_using_spec, fail=True)
    assert node.is_failed
    assert outputs == {}
    (child,) = node.called
    assert child.exit_status == workchains.FlakyChain.spec().exit_codes.ERROR_UNSTABLE.status


def test_uncaught_task_does_not_include_failure_mapping() -> None:
    placed = shelljobs.copy_and_count.build().step('cat')
    assert isinstance(placed, ProcessTask)
    assert 'failure_types' not in placed.spec.to_dict()


@pytest.mark.parametrize(
    'declaration, match',
    [
        pytest.param(results.bare_result, 'requires a success type', id='bare-result'),
        pytest.param(results.nested_result, 'nested Result', id='nested-result'),
        pytest.param(results.tuple_success, 'name multiple task outputs', id='tuple-success'),
    ],
)
def test_result_declaration_rejected(declaration: t.Any, match: str) -> None:
    """Success types outside single leaves fail at decoration."""
    with pytest.raises(GraphTypeCheckError, match=match):
        task(declaration)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, failures',
    [
        pytest.param(results.divide, {ZeroDenominator}, id='single-failure'),
        pytest.param(
            results.divide_signed,
            {ZeroDenominator, NegativeNumerator},
            id='failure-union',
        ),
    ],
)
def test_result_task_declares_only_success_output(declaration: t.Any, failures: set[type[Failure]]) -> None:
    """A `Result` task declares a success port and records failures on the node."""
    spec = declaration.spec()
    assert set(spec.outputs) == {'value'}
    assert not spec.outputs['value'].required
    assert set(spec.errors) == failures
    assert declaration._task_spec.failure_types == {
        get_object_loader().identify_object(kind): None for kind in failures
    }


@pytest.mark.parametrize(
    'declaration, failures',
    [(results.bare_ratio, (ZeroDenominator,)), (results.recover_subgraph, ())],
    ids=['propagates-failure', 'catches-failure'],
)
def test_graph_spec_describes_its_own_contract(declaration: GraphHandle, failures: tuple[type[Failure], ...]) -> None:
    spec = declaration.spec()
    assert spec.errors == failures
    assert set(spec.inputs) == {'numerator', 'denominator'}
    assert set(spec.outputs) == {'result'}
    assert spec.exit_codes.ERROR_TASK_FAILED.status == 400

    restored = GraphHandle(GraphIR.from_dict(declaration.build().to_dict()))
    assert restored.spec().errors == failures


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(results.divide, {'numerator': 1.0, 'denominator': 2.0}, 0.5, id='value-arm'),
        pytest.param(results.divide_signed, {'numerator': 3.0, 'denominator': 2.0}, 1.5, id='union-value-arm'),
    ],
)
def test_ok_result_stores_value_arm(declaration: t.Any, inputs: dict[str, t.Any], expected: float) -> None:
    """A declared success exits cleanly with its value output."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['value'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, status, failure_type',
    [
        pytest.param(
            results.divide,
            {'numerator': 1.0, 'denominator': 0.0},
            200,
            ZeroDenominator,
            id='single-failure',
        ),
        pytest.param(
            results.divide_signed,
            {'numerator': -1.0, 'denominator': 2.0},
            200,
            NegativeNumerator,
            id='failure-union',
        ),
    ],
)
def test_err_result_records_failure(
    declaration: t.Any, inputs: dict[str, t.Any], status: int, failure_type: type[Failure]
) -> None:
    """A declared failure records its type and outcome metadata on the process node."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.exit_status == status
    failure = load_node(node.pk).failure
    assert type(failure) is failure_type
    assert failure.message == node.exit_message
    assert failure.invalidates_cache is (failure_type is ZeroDenominator)
    assert node.exit_invalidates_cache is failure.invalidates_cache
    assert not outputs
    assert not set(node.outputs)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('denominator', 'invalidates_cache'),
    [pytest.param(0.0, True, id='invalidates-cache'), pytest.param(2.0, False, id='allows-cache')],
)
def test_declared_failure_cache_policy(denominator: float, invalidates_cache: bool) -> None:
    """A function task's recorded failure policy controls cache reuse."""
    inputs = {'numerator': -1.0, 'denominator': denominator}
    with enable_caching():
        _, source = run_get_node(results.divide_signed, **inputs)
        _, repeated = run_get_node(results.divide_signed, **inputs)

    assert source.is_failed
    assert repeated.is_failed
    assert source.exit_invalidates_cache is invalidates_cache
    assert repeated.base.caching.get_cache_source() == (None if invalidates_cache else source.uuid)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_process_metadata_carries_failure_type_identifier() -> None:
    """The stored failure retains its importable type."""
    outputs, node = run_get_node(results.divide, numerator=1.0, denominator=0.0)
    assert node.exit_status == 200
    assert not outputs
    assert node.failure_type == get_object_loader().identify_object(ZeroDenominator)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, match',
    [
        pytest.param(results.undeclared_error, {'value': 1}, 'undeclared failure', id='undeclared-failure'),
        pytest.param(results.missing_result_wrapper, {'value': 1}, 'must return `Ok`', id='bare-return'),
        pytest.param(results.extra_field, {'value': 1.0}, 'undeclared outputs', id='extra-field'),
    ],
)
def test_result_task_misuse_fails_task(declaration: t.Any, inputs: dict[str, t.Any], match: str) -> None:
    """Undeclared errors and unwrapped returns fail the task itself."""
    with pytest.raises(GraphValidationError, match=match):
        run_get_node(declaration, **inputs)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_ordinary_task_rejects_unsupported_return_type() -> None:
    """Without a Result annotation, the returned value follows ordinary output conversion."""
    with pytest.raises(TypeError, match=r'Cannot convert value of type .*\.Ok'):
        run_get_node(results.stray_ok, value=1)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_exit_code_as_task_output() -> None:
    """The returned status and message are recorded on the task and published as outputs."""
    assert results.report_exit_code.spec().errors == ()
    outputs, node = run_get_node(results.report_exit_code, value=500)
    assert node.is_failed
    assert node.exit_status == 500
    assert node.exit_code == ExitCode(500, 'Reported status', invalidates_cache=True)
    assert {key: item.value for key, item in outputs.items()} == {
        'status': 500,
        'message': 'Reported status',
        'invalidates_cache': True,
    }


@pytest.mark.usefixtures('aiida_profile_clean')
def test_exit_code_as_success_payload() -> None:
    """`Ok` can carry an exit code, including one with no message."""
    outputs, node = run_get_node(results.report_exit_code_result, value=500)
    assert node.is_finished_ok
    assert {key: item.value for key, item in outputs['value'].items()} == {'status': 500, 'invalidates_cache': False}
    assert set(outputs) == {'value'}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_graph_reads_exit_code_output() -> None:
    """Even with catch=False, downstream steps can use the failed child's returned code."""
    outputs, node = run_get_node(results.reported_status, value=500)
    assert node.is_finished_ok
    assert outputs['result'].value == 501
    assert sorted(child.exit_status for child in node.called) == [0, 500]


@pytest.mark.parametrize(
    'declaration, handle, failures',
    [
        pytest.param(
            results.ratio_signed,
            results.divide_signed,
            {ZeroDenominator, NegativeNumerator},
            id='ratio',
        ),
        pytest.param(
            results.ratio_fallback,
            results.divide_signed,
            {ZeroDenominator, NegativeNumerator},
            id='signed-ratio',
        ),
    ],
)
def test_contract_in_ir(declaration: t.Any, handle: t.Any, failures: set[type[Failure]]) -> None:
    """The failure types and the presence test survive an IR round trip."""
    spec = declaration.build()
    placed = next(entry for entry in spec.steps if isinstance(entry, ProcessTask))
    assert isinstance(placed, ProcessTask)
    assert isinstance(placed.spec, TaskIR)
    assert placed.spec.failure_types == {get_object_loader().identify_object(kind): None for kind in failures}
    branch = next(entry for entry in spec.steps if isinstance(entry, BranchControl))
    assert isinstance(branch, BranchControl)
    assert branch.condition_test in ('is_none', 'is_not_none', 'is_instance')
    assert branch.condition_member is None
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))).to_dict() == spec.to_dict()


def test_elif_captures_failure_without_a_port() -> None:
    graph = results.ratio_signed.build()
    call = graph.step('divide_signed')
    branch = next(step for step in graph.steps if isinstance(step, BranchControl))
    for depth in (1, 2):
        assert 'failure' not in branch.otherwise.input_names
        branch = next(step for step in branch.otherwise.steps if isinstance(step, BranchControl))
        assert branch.predicate == FailureCapture(step=call.id, depth=depth)


@pytest.mark.parametrize(
    'declaration, test',
    [
        pytest.param(results.matched_signed, 'is_instance', id='matched'),
        pytest.param(results.matched_negated, 'is_not_instance', id='negated'),
    ],
)
def test_matched_condition_in_ir(declaration: t.Any, test: str) -> None:
    """A failure test stores an importable type identifier through a round trip."""
    spec = declaration.build()

    def branches(template: t.Any) -> t.Iterator[BranchControl]:
        for entry in template.steps:
            if isinstance(entry, BranchControl):
                yield entry
                yield from branches(entry.body)
                yield from branches(entry.otherwise)

    branch = next(entry for entry in branches(spec) if entry.condition_test in ('is_instance', 'is_not_instance'))
    assert branch.condition_test == test
    assert branch.condition_type is not None
    assert get_object_loader().load_object(branch.condition_type) is ZeroDenominator
    assert GraphIR.from_dict(json.loads(json.dumps(spec.to_dict()))).to_dict() == spec.to_dict()


@pytest.mark.parametrize(
    'declaration, match',
    [
        pytest.param(results.matched_equality, 'an expression operand may be absent', id='equality-test'),
        pytest.param(results.matched_unknown_failure_type, 'Failure type', id='unknown-failure-type'),
    ],
)
def test_matched_condition_rejected(declaration: t.Any, match: str) -> None:
    """Invalid graph conditions fail before execution."""
    with pytest.raises(GraphLanguageError, match=match):
        declaration.build()


@pytest.mark.parametrize(
    ('declaration', 'match'),
    [
        pytest.param(results.catch_without_declared_failures, 'task or graph with declared failures', id='infallible'),
        pytest.param(results.catch_with_extra_arguments, 'at most two positional arguments', id='extra-positional'),
        pytest.param(results.catch_with_conversion, 'requires a literal boolean', id='conversion'),
        pytest.param(results.catch_with_integer, 'requires a literal boolean', id='integer'),
        pytest.param(results.catch_after_invocation, 'before invoking', id='already-invoked'),
        pytest.param(results.caller_reassignment, 'cannot be reassigned', id='reassignment'),
    ],
)
def test_invalid_catch_modifier(declaration: GraphHandle, match: str) -> None:
    with pytest.raises(GraphLanguageError, match=match):
        declaration.build()


def test_caught_call_uses_tuple_arity_check() -> None:
    with pytest.raises(GraphTypeCheckError, match='cannot unpack a 2-element tuple into 3 names'):
        results.unpack_caught_wrong_arity.build()


@pytest.mark.parametrize(
    'declaration, expected',
    [
        (results.select_caught_pair_field, "a value with a 'value' field"),
        (results.pass_caught_pair_as_value, 'int | None'),
    ],
)
def test_caught_call_result_type_mismatch(declaration: GraphHandle, expected: str) -> None:
    with pytest.raises(GraphTypeCheckError) as exception:
        declaration.build()

    assert 'tuple[Float | None, ZeroDenominator | None]' in str(exception.value)
    assert f'expected {expected}' in str(exception.value)


@pytest.mark.parametrize(
    'declaration, error',
    [
        (results.return_failure_as_data, 'cannot return a caught failure'),
        (results.pass_failure_as_data, 'not as a process input'),
        (results.pass_nested_failure_as_data, 'not as a process input'),
    ],
)
def test_outcome_metadata_is_not_port_data(declaration: GraphHandle, error: str) -> None:
    with pytest.raises(GraphTypeCheckError, match=error):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, expected',
    [(results.recover_subgraph, 2.0), (results.recover_by_failure_presence, 4.0), (results.unpack_bound_pair, 4.0)],
)
@pytest.mark.parametrize('denominator', [0.0, 1.0])
def test_recover_from_process_metadata(declaration: GraphHandle, expected: float, denominator: float) -> None:
    outputs, node = run_get_node(declaration, numerator=4.0, denominator=denominator)
    assert node.is_finished_ok
    assert outputs['result'].value == (expected if denominator else 0.0)


def test_catch_can_be_combined_with_alias() -> None:
    spec = results.ratio_fallback.build()
    call = spec.step('signed_ratio')
    assert isinstance(call, ProcessTask)
    assert call.catch
    assert [name for name, _ in call.output_declaration.fields] == ['value']
    assert isinstance(call.result_binding, tuple)
    assert call.result_binding[0].path == 'value'
    assert GraphIR.from_dict(spec.to_dict()) == spec


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('declaration', [results.bare_ratio, results.uncaught_ratio], ids=['default', 'explicit-false'])
def test_uncaught_result_exposes_only_success(declaration: GraphHandle) -> None:
    call = declaration.build().step('divide')
    assert isinstance(call, ProcessTask)
    assert not call.catch
    assert not isinstance(call.result_binding, tuple)
    assert call.result_binding.path == 'value'
    assert [name for name, _ in call.output_declaration.fields] == ['value']

    outputs, success = run_get_node(declaration, numerator=4.0, denominator=2.0)
    assert success.is_finished_ok
    assert outputs['result'].value == 1.0

    outputs, failure = run_get_node(declaration, numerator=4.0, denominator=0.0)
    assert failure.is_failed
    assert outputs == {}
    (child,) = failure.called
    assert child.exit_status == 200
    assert isinstance(child.failure, ZeroDenominator)
    assert failure.failure == child.failure


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected, task_status, branch_child',
    [
        pytest.param(
            results.quotient_ratio,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'recover_zero',
            id='quotient-zero-denominator',
        ),
        pytest.param(
            results.quotient_ratio,
            {'numerator': 1.0, 'denominator': 2.0},
            0.5,
            0,
            'read_quotient',
            id='quotient-ok',
        ),
        pytest.param(
            results.ratio_signed,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'recover_zero',
            id='ratio-zero-denominator',
        ),
        pytest.param(
            results.ratio_signed,
            {'numerator': -1.0, 'denominator': 2.0},
            1.0,
            200,
            'recover_negative',
            id='ratio-negative-numerator',
        ),
        pytest.param(results.ratio_signed, {'numerator': 1.0, 'denominator': 2.0}, 0.5, 0, None, id='ratio-ok'),
        pytest.param(
            results.ratio_fallback,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'union_fallback',
            id='signed-zero-denominator',
        ),
        pytest.param(
            results.ratio_fallback,
            {'numerator': -1.0, 'denominator': 2.0},
            0.0,
            200,
            'union_fallback',
            id='signed-negative-numerator',
        ),
        pytest.param(
            results.ratio_fallback,
            {'numerator': 1.0, 'denominator': 2.0},
            0.5,
            0,
            None,
            id='signed-ok',
        ),
        pytest.param(
            results.matched_signed,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'recover_zero',
            id='matched-zero-denominator',
        ),
        pytest.param(
            results.matched_signed,
            {'numerator': -1.0, 'denominator': 2.0},
            0.0,
            200,
            'union_fallback',
            id='matched-negative-numerator',
        ),
        pytest.param(
            results.matched_signed,
            {'numerator': 1.0, 'denominator': 2.0},
            0.5,
            0,
            None,
            id='matched-ok',
        ),
        pytest.param(
            results.matched_negated,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'recover_zero',
            id='negated-zero-denominator',
        ),
        pytest.param(
            results.matched_negated,
            {'numerator': -1.0, 'denominator': 2.0},
            0.0,
            200,
            'union_fallback',
            id='negated-negative-numerator',
        ),
        pytest.param(
            results.matched_negated,
            {'numerator': 1.0, 'denominator': 2.0},
            0.5,
            0,
            None,
            id='negated-ok',
        ),
        pytest.param(
            results.matched_distinct_type,
            {'numerator': 1.0, 'denominator': 0.0},
            0.0,
            200,
            'recover_zero',
            id='distinct-zero-denominator',
        ),
        pytest.param(
            results.matched_distinct_type,
            {'numerator': 1.0, 'denominator': 2.0},
            0.5,
            0,
            None,
            id='distinct-ok',
        ),
    ],
)
def test_declared_failure_branches(
    declaration: t.Any,
    inputs: dict[str, t.Any],
    expected: float,
    task_status: int,
    branch_child: str | None,
) -> None:
    """Check both the recovery branch and the successful result."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    calls = node.base.links.get_outgoing(node_class=CalculationNode, link_type=LinkType.CALL).nested()
    assert len(calls) == 1
    (fallible,) = calls.values()
    assert fallible.exit_status == task_status
    assert set(fallible.outputs) == ({'value'} if task_status == 0 else set())
    assert (fallible.failure is not None) == (task_status != 0)
    branches = node.base.links.get_outgoing(node_class=WorkflowNode, link_type=LinkType.CALL).nested()
    assert len(branches) == 1
    (branch,) = branches.values()
    assert branch.is_finished_ok
    placed = _placed_call_labels(branch)
    assert placed == ({branch_child} if branch_child is not None else set())


@pytest.mark.usefixtures('aiida_profile_clean')
def test_ok_none_stores_no_arm() -> None:
    """A `None` success stores nothing; the value arm is simply absent."""
    outputs, node = run_get_node(results.noop)
    assert node.is_finished_ok
    assert dict(outputs) == {}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_formatted_error_keeps_message_on_child() -> None:
    """A failure keeps the same message on the child and in the graph output."""
    outputs, node = run_get_node(results.divide_reported, numerator=-2.0, denominator=4.0)
    assert node.exit_status == 200
    assert node.exit_message == 'Negative numerator: -2.0'
    assert not outputs
    assert node.failure == NegativeNumerator('Negative numerator: -2.0')


@pytest.mark.usefixtures('aiida_profile_clean')
def test_nullable_model_field_stores_nothing() -> None:
    """A `None` model field stores nothing; the empty struct reads as an absent arm."""
    outputs, node = run_get_node(results.divide_maybe, numerator=0.0, denominator=2.0)
    assert node.is_finished_ok
    assert dict(outputs) == {}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(results.divide_quotient, id='port-model'),
        pytest.param(results.divide_model, id='pydantic'),
        pytest.param(results.divide_tuple, id='named-tuple'),
    ],
)
def test_structured_success_stores_fields(declaration: t.Any) -> None:
    """Every structured success type stores field by field under `value`."""
    outputs, node = run_get_node(declaration, numerator=1.0, denominator=2.0)
    assert node.is_finished_ok
    assert {name: field.value for name, field in outputs['value'].items()} == {'ratio': 0.5}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'inputs', 'expected', 'present'),
    [
        pytest.param(results.direct_arm, {'numerator': 1.0, 'denominator': 2.0}, 0.5, True, id='present'),
        pytest.param(results.direct_arm, {'numerator': 1.0, 'denominator': 0.0}, None, False, id='absent'),
        pytest.param(results.direct_field, {'numerator': 1.0, 'denominator': 2.0}, 0.5, True, id='field-present'),
        pytest.param(results.direct_field, {'numerator': 1.0, 'denominator': 0.0}, None, False, id='field-absent'),
    ],
)
def test_graph_returns_only_present_arm(
    declaration: t.Any, inputs: dict[str, t.Any], expected: float | None, present: bool
) -> None:
    """A graph output names the success arm or one of its fields; it is missing when the arm is absent."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    if present:
        assert outputs['result'].value == expected
    else:
        assert 'result' not in outputs


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('inputs', 'expected', 'task_status', 'handler'),
    [
        pytest.param({'numerator': 1.0, 'denominator': 2.0}, 0.5, 0, 'read_quotient', id='selected-ok'),
        pytest.param({'numerator': 1.0, 'denominator': 0.0}, 0.0, 200, 'recover_zero', id='selected-zero-denominator'),
    ],
)
def test_failure_presence_selects_structured_result(
    inputs: dict[str, t.Any], expected: float, task_status: int, handler: str
) -> None:
    """An unpacked failure selects whether to consume the structured success value."""
    outputs, node = run_get_node(results.selected_ratio, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    calls = node.base.links.get_outgoing(node_class=CalculationNode, link_type=LinkType.CALL).nested()
    assert len(calls) == 1
    (fallible,) = calls.values()
    assert fallible.exit_status == task_status
    branches = node.base.links.get_outgoing(node_class=WorkflowNode, link_type=LinkType.CALL).nested()
    assert len(branches) == 1
    (branch,) = branches.values()
    assert _placed_call_labels(branch) == {handler}


def _placed_call_labels(node: t.Any) -> set[str]:
    """Return the calc labels placed below a branch, descending into nested branches."""
    labels = set(node.base.links.get_outgoing(node_class=CalculationNode, link_type=LinkType.CALL).nested())
    nested = node.base.links.get_outgoing(node_class=WorkflowNode, link_type=LinkType.CALL).nested()
    for child in nested.values():
        labels.update(_placed_call_labels(child))
    return labels


def test_result_task_handle_call_raises() -> None:
    """A `Result` task handle declares work like any other task, so a direct call raises."""
    with pytest.raises(GraphError, match='declares a task'):
        results.divide(numerator=1.0, denominator=2.0)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(workchains.recover_unproduced, id='mapped-undeclared'),
        pytest.param(workchains.read_absent_arm, id='absent-arm'),
        pytest.param(workchains.recover_static, id='static-mapped'),
        pytest.param(workchains.read_absent_static, id='static-absent'),
    ],
)
@pytest.mark.parametrize(
    'fail, expected',
    [
        pytest.param(True, 'recovered from Unstable chain.', id='mapped-failure'),
        pytest.param(False, 'result:1.0', id='success'),
    ],
)
def test_workchain_mapped_failure_recovers_without_outputs(declaration: t.Any, fail: bool, expected: str) -> None:
    """Mapped failures without declared outputs complete; absent arms read as `None`."""
    outputs, node = run_get_node(declaration, fail=fail)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'numerator, denominator, expected',
    [
        pytest.param(1.0, 2.0, 0.5, id='selected-field'),
        pytest.param(1.0, 0.0, 0.0, id='recovered-field'),
    ],
)
def test_field_selection_arm_merges(numerator: float, denominator: float, expected: float) -> None:
    """A field-select arm merges with a recovery call arm on one wire."""
    outputs, node = run_get_node(results.field_ratio, numerator=numerator, denominator=denominator)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
