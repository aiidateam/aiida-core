###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Divide/recover tasks declaring failures with `Result`; graph call sites stay out.

Call-site syntax (`bind`, `catch`, member branches) belongs to the boundary
compiler, so graph programs using declared failures live wherever that lands.
"""

from aiida.engine import task
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.graphs.results import Err, Ok, Result


class DivisionErrors(ExitCodeEnum):
    """Declared failures of the `divide` task."""

    ZERO_DENOMINATOR = ExitCode(410, 'The denominator is zero.', invalidates_cache=True)


class InputErrors(ExitCodeEnum):
    """A second error enum for union contracts."""

    NEGATIVE_NUMERATOR = ExitCode(411, 'Negative numerator: {value}')


@task
def divide(numerator: float, denominator: float) -> Result[float, DivisionErrors]:
    """Divide, declaring the zero-denominator failure instead of raising it."""
    if denominator == 0:
        return Err(DivisionErrors.ZERO_DENOMINATOR)
    return Ok(numerator / denominator)


@task
def recover_zero(error: DivisionErrors) -> float:
    """Recover from a zero denominator with a neutral fallback."""
    return 0.0


@task
def recover_negative(numerator: float, error: InputErrors) -> float:
    """Recover from a negative numerator with its absolute value."""
    return abs(numerator)


@task
def divide_signed(numerator: float, denominator: float) -> Result[float, DivisionErrors | InputErrors]:
    """Divide, declaring failures from two error enums."""
    if denominator == 0:
        return Err(DivisionErrors.ZERO_DENOMINATOR)
    if numerator < 0:
        return Err(InputErrors.NEGATIVE_NUMERATOR)
    return Ok(numerator / denominator)


# rejected at runtime: task exit codes must be declared in a Result return annotation.
@task
def stray_ok(value: int) -> int:
    """Return `Ok` without a `Result` annotation."""
    return Ok(value)  # type: ignore[return-value] - misuse: Ok without Result


@task
def legacy_exit(value: int) -> ExitCode:
    """Return a bare `ExitCode`, preserved from before `Result` existed."""
    return ExitCode(500, 'Legacy failure.')


# rejected at runtime: task errors must come from the declared exit-code enum.
@task
def undeclared_error(value: int) -> Result[int, DivisionErrors]:
    """Return an exit code outside the declared enum."""
    return Err(ExitCode(999, 'Not declared'))  # type: ignore[arg-type] - misuse: code outside the enum


# rejected at runtime: Result tasks return Ok outputs or Err errors.
@task
def missing_result_wrapper(value: int) -> Result[int, DivisionErrors]:
    """Return bare outputs where a `Result` wrapper is required."""
    return value  # type: ignore[return-value] - misuse: bare Result return


@task
def noop() -> Result[None, DivisionErrors]:
    """Validate without producing a value; the success arm stays empty."""
    return Ok(None)


@task
def divide_reported(numerator: float, denominator: float) -> Result[float, InputErrors]:
    """Divide, formatting the declared message with the offending input."""
    if numerator < 0:
        return Err(InputErrors.NEGATIVE_NUMERATOR.value.format(value=str(numerator)))
    return Ok(numerator / denominator)


# rejected at decoration: Result requires a success type.
def bare_result(value: int) -> Result:
    """Reject an unparameterized `Result` at decoration."""
    return value  # type: ignore[return-value] - misuse: bare Result


# rejected at decoration: task results do not nest.
def nested_result(value: int) -> Result[Result[int, DivisionErrors], DivisionErrors]:
    """Reject a nested `Result` success type at decoration."""
    return Ok(Ok(value))


# rejected at decoration: name multiple task outputs instead of a tuple.
def tuple_success(value: int) -> Result[tuple[int, int], DivisionErrors]:
    """Reject a tuple success type at decoration."""
    return Ok((value, value))


class ClashStatus(ExitCodeEnum):
    """An error enum reusing a reserved engine status."""

    CUSTOM = ExitCode(1, 'reserved status')


class ClashLabel(ExitCodeEnum):
    """An error enum reusing a reserved engine label."""

    ERROR_UNSPECIFIED = ExitCode(410, 'reserved label')


# rejected at decoration: error codes must not clash with engine codes.
def engine_clash_status() -> Result[int, ClashStatus]:
    """Reject a declared status that collides with an engine exit status."""
    raise AssertionError('building must not execute the body')


# rejected at decoration: error codes must not clash with engine codes.
def engine_clash_label() -> Result[int, ClashLabel]:
    """Reject a declared label that collides with an engine exit code."""
    raise AssertionError('building must not execute the body')
