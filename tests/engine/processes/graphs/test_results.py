###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Declared task failures with `Ok`/`Err`/`Result` at the task boundary.

Graph call sites (`bind`, `catch`, member branches) need the boundary
compiler and are covered wherever that lands; this suite pins the
contracts, the declarations, and the task runs they stand on.
"""

import typing as t

import pytest

from aiida.common.exceptions import GraphError, GraphTypeCheckError, GraphValidationError
from aiida.engine import Err, ExitCode, ExitCodeEnum, Ok, Result, task
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.results import RestartErrors, _result_contract
from tests.engine.processes.graphs.programs import results
from tests.engine.processes.graphs.programs.results import DivisionErrors, InputErrors

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('skip_source_check')]


@pytest.mark.parametrize(
    'annotation, success, labels',
    [
        pytest.param(Result[float, DivisionErrors], float, {'ZERO_DENOMINATOR'}, id='single-enum'),
        pytest.param(
            Result[float, DivisionErrors | InputErrors],
            float,
            {'DivisionErrors_ZERO_DENOMINATOR', 'InputErrors_NEGATIVE_NUMERATOR'},
            id='union-enums',
        ),
    ],
)
def test_contract_supported(annotation: t.Any, success: t.Any, labels: set[str]) -> None:
    """A `Result` annotation declares its success type and its exit codes."""
    resolved, codes = _result_contract(annotation)
    assert resolved is success
    assert set(codes) == labels


class DuplicateFirst(ExitCodeEnum):
    """First enum with a status shared with `DuplicateSecond`."""

    FAILURE = ExitCode(410, 'first')


class DuplicateSecond(ExitCodeEnum):
    """Second enum with a status shared with `DuplicateFirst`."""

    FAILURE = ExitCode(410, 'second')


class EmptyErrors(ExitCodeEnum):
    """An enum without members declares no failure."""


@pytest.mark.parametrize(
    'annotation, match',
    [
        pytest.param(Result, 'requires a success type', id='bare-result'),
        pytest.param(Result[Result[float, DivisionErrors], DivisionErrors], 'nested Result', id='nested-result'),
        pytest.param(Result[float, DivisionErrors | None], 'non-empty ExitCodeEnum', id='none-alternative'),
        pytest.param(Result[float, EmptyErrors], 'non-empty ExitCodeEnum', id='empty-enum'),
        pytest.param(Result[float, DuplicateFirst | DuplicateSecond], 'duplicate exit status', id='shared-status'),
    ],
)
def test_contract_rejected(annotation: t.Any, match: str) -> None:
    """Error types outside non-empty `ExitCodeEnum` alternatives fail the contract."""
    with pytest.raises(GraphTypeCheckError, match=match):
        _result_contract(annotation)


def test_restart_errors_contract() -> None:
    """The shared machinery vocabulary declares the `BaseRestartWorkChain` statuses."""
    success, codes = _result_contract(Result[float, RestartErrors])
    assert success is float
    assert set(codes) == {
        'SUB_PROCESS_EXCEPTED',
        'SUB_PROCESS_KILLED',
        'MAXIMUM_ITERATIONS_EXCEEDED',
        'UNHANDLED_FAILURE',
    }
    assert codes['UNHANDLED_FAILURE'].status == 402


def test_plain_annotation_has_no_contract() -> None:
    """A task without `Result` declares no failures."""
    assert _result_contract(float) == (float, {})


@pytest.mark.parametrize(
    'value, message',
    [
        pytest.param(400, 'must be `ExitCode` values', id='int'),
        pytest.param(ExitCode(0, 'success'), 'positive exit status', id='zero'),
        pytest.param(ExitCode(400), 'string message', id='missing-message'),
        pytest.param(ExitCode(400, 'ok', invalidates_cache='yes'), 'boolean cache flag', id='cache-flag'),
    ],
)
def test_invalid_error_values_rejected_at_definition(value: object, message: str) -> None:
    """Invalid enum members fail when the enum class is defined."""
    with pytest.raises((TypeError, ValueError), match=message):
        ExitCodeEnum('Errors', {'BAD': value})


def test_ok_err_carry_declared_values() -> None:
    """`Ok` holds outputs and `Err` holds a member or a formatted exit code."""
    assert Ok(0.5).value == 0.5
    assert Err(DivisionErrors.ZERO_DENOMINATOR).error is DivisionErrors.ZERO_DENOMINATOR
    code = DivisionErrors.ZERO_DENOMINATOR.value.format()
    assert Err(code).error == code


@pytest.mark.parametrize(
    'declaration, match',
    [
        pytest.param(results.bare_result, 'requires a success type', id='bare-result'),
        pytest.param(results.nested_result, 'nested Result', id='nested-result'),
        pytest.param(results.tuple_success, 'name multiple task outputs', id='tuple-success'),
    ],
)
def test_result_declaration_rejected(declaration: t.Any, match: str) -> None:
    """Success types outside single leaves fail the contract at decoration."""
    with pytest.raises(GraphTypeCheckError, match=match):
        task(declaration)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, labels',
    [
        pytest.param(results.divide, {'ZERO_DENOMINATOR'}, id='single-enum'),
        pytest.param(
            results.divide_signed,
            {'DivisionErrors_ZERO_DENOMINATOR', 'InputErrors_NEGATIVE_NUMERATOR'},
            id='union-enums',
        ),
    ],
)
def test_result_task_declares_value_and_error_ports(declaration: t.Any, labels: set[str]) -> None:
    """A `Result` task stores its arms under `value` and `error`, registering each exit code."""
    spec = declaration.spec()
    assert set(spec.outputs) == {'value', 'error'}
    assert not spec.outputs['value'].required
    assert not spec.outputs['error'].required
    assert labels <= set(spec.exit_codes)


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
    'declaration, inputs, status, member',
    [
        pytest.param(
            results.divide,
            {'numerator': 1.0, 'denominator': 0.0},
            410,
            DivisionErrors.ZERO_DENOMINATOR,
            id='declared-member',
        ),
        pytest.param(
            results.divide_signed,
            {'numerator': -1.0, 'denominator': 2.0},
            411,
            InputErrors.NEGATIVE_NUMERATOR,
            id='union-member',
        ),
    ],
)
def test_err_result_stores_error_arm(
    declaration: t.Any, inputs: dict[str, t.Any], status: int, member: ExitCodeEnum
) -> None:
    """A declared failure exits with its status and stores the error member."""
    outputs, node = run_get_node(declaration, **inputs)
    assert node.exit_status == status
    assert node.exit_message == member.value.message
    assert outputs['error'].get_member() is member
    assert set(node.outputs) == {'error'}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_error_member_feeds_recovery_input() -> None:
    """The stored error member arrives at the recovery task unwrapped."""
    outputs, node = run_get_node(results.recover_zero, error=DivisionErrors.ZERO_DENOMINATOR)
    assert node.is_finished_ok
    assert t.cast(t.Any, outputs).value == 0.0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_error_member_carries_member_label() -> None:
    """The stored error member is labeled with its dotted enum name."""
    outputs, node = run_get_node(results.divide, numerator=1.0, denominator=0.0)
    assert node.exit_status == 410
    assert outputs['error'].label == 'DivisionErrors.ZERO_DENOMINATOR'


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, match',
    [
        pytest.param(results.undeclared_error, {'value': 1}, 'undeclared exit code', id='undeclared-enum'),
        pytest.param(results.missing_result_wrapper, {'value': 1}, 'must return `Ok`', id='bare-return'),
        pytest.param(results.stray_ok, {'value': 1}, 'must be declared', id='stray-ok'),
    ],
)
def test_result_task_misuse_fails_task(declaration: t.Any, inputs: dict[str, t.Any], match: str) -> None:
    """Undeclared errors and unwrapped returns fail the task itself."""
    with pytest.raises(GraphValidationError, match=match):
        run_get_node(declaration, **inputs)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_legacy_exit_code_preserved() -> None:
    """A task without `Result` keeps exiting with a returned `ExitCode`."""
    _, node = run_get_node(results.legacy_exit, value=1)
    assert node.exit_status == 500


@pytest.mark.usefixtures('aiida_profile_clean')
def test_ok_none_stores_no_arm() -> None:
    """A `None` success stores nothing; the value arm is simply absent."""
    outputs, node = run_get_node(results.noop)
    assert node.is_finished_ok
    assert dict(outputs) == {}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_formatted_error_keeps_message_on_child() -> None:
    """A formatted `ExitCode` keeps its message on the child; the member stays canonical."""
    outputs, node = run_get_node(results.divide_reported, numerator=-2.0, denominator=4.0)
    assert node.exit_status == 411
    assert node.exit_message == 'Negative numerator: -2.0'
    assert outputs['error'].get_member() is InputErrors.NEGATIVE_NUMERATOR


@pytest.mark.parametrize(
    ('declaration', 'match'),
    [
        pytest.param(results.engine_clash_status, 'conflicts with an engine exit code', id='reserved-status'),
        pytest.param(results.engine_clash_label, 'conflicts with an engine exit code', id='reserved-label'),
    ],
)
def test_engine_exit_code_conflicts(declaration: t.Any, match: str) -> None:
    """Error codes clashing with engine codes fail at decoration."""
    with pytest.raises(GraphTypeCheckError, match=match):
        task(declaration)


def test_result_task_handle_call_raises() -> None:
    """A `Result` task handle declares work like any other task, so a direct call raises."""
    with pytest.raises(GraphError, match='declares a task'):
        results.divide(numerator=1.0, denominator=2.0)
