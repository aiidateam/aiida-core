###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Divide/recover programs for declared task failures with a plain float arm."""

import typing as t

import pydantic

from aiida.engine import PortModel
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.graphs.lowering import graph, task
from aiida.engine.processes.graphs.results import Err, Failure, Ok, Result
from tests.engine.processes.graphs.programs.structured_outputs import Quotient, read_quotient


class ZeroDenominator(Failure): ...


class NegativeNumerator(Failure): ...


@task
def divide(numerator: float, denominator: float) -> Result[float, ZeroDenominator]:
    """Divide, declaring the zero-denominator failure instead of raising it."""
    if denominator == 0:
        return Err(ZeroDenominator('The denominator is zero.', invalidates_cache=True))
    return Ok(numerator / denominator)


@task
def recover_zero() -> float:
    """Recover from a zero denominator with a neutral fallback."""
    return 0.0


@task
def recover_negative(numerator: float) -> float:
    """Recover from a negative numerator with its absolute value."""
    return abs(numerator)


@task
def divide_signed(numerator: float, denominator: float) -> Result[float, ZeroDenominator | NegativeNumerator]:
    """Divide, declaring failures from two failure types."""
    if denominator == 0:
        return Err(ZeroDenominator('The denominator is zero.', invalidates_cache=True))
    if numerator < 0:
        return Err(NegativeNumerator('Negative numerator.'))
    return Ok(numerator / denominator)


@task
def union_fallback() -> float:
    """Recover from a failure declared by either failure type."""
    return 0.0


# rejected at runtime: Ok cannot be stored as an ordinary task output.
@task
def stray_ok(value: int) -> int:
    """Return `Ok` without a `Result` annotation."""
    return Ok(value)  # type: ignore[return-value] - misuse: Ok without Result


@task
def report_exit_code(value: int) -> ExitCode:
    """Publish a status for the graph to use even when the task fails."""
    return ExitCode(value, 'Reported status', invalidates_cache=True)


@task
def report_exit_code_result(value: int) -> Result[ExitCode, ZeroDenominator]:
    """Return an exit code as a successful Result payload."""
    return Ok(ExitCode(value))


@task
def increment_status(status: int | None) -> int:
    """Consume the status produced by an earlier task."""
    assert status is not None
    return status + 1


@graph
def reported_status(value: int) -> int:
    code = report_exit_code.bind(catch=False)(value=value)
    return increment_status(status=code.status)


# rejected at runtime: the failure type must be declared in the Result annotation.
@task
def undeclared_error(value: int) -> Result[int, ZeroDenominator]:
    """Return an undeclared failure type."""
    return Err(NegativeNumerator('Not declared'))  # type: ignore[arg-type] - misuse: undeclared type


# rejected at runtime: Result tasks return Ok outputs or Err errors.
@task
def missing_result_wrapper(value: int) -> Result[int, ZeroDenominator]:
    """Return bare outputs where a `Result` wrapper is required."""
    return value  # type: ignore[return-value] - misuse: bare Result return


@graph
def ratio_signed(numerator: float, denominator: float) -> float:
    """Divide, routing each declared failure to its own handler."""
    value, failure = divide_signed.bind(catch=True)(numerator=numerator, denominator=denominator)
    if failure is None:
        selected = value
    elif isinstance(failure, ZeroDenominator):
        selected = recover_zero()
    elif isinstance(failure, NegativeNumerator):
        selected = recover_negative(numerator=numerator)
    else:
        selected = value
    return selected


@graph
def ratio_fallback(numerator: float, denominator: float) -> float:
    """Divide, recovering failures from either failure type."""
    configured = partial(divide_signed, denominator=denominator).bind('signed_ratio', True)  # noqa: F821
    value, failure = configured(numerator=numerator)
    if isinstance(failure, Failure):
        selected = union_fallback()
    else:
        selected = value
    return selected


@graph
def bare_ratio(numerator: float, denominator: float) -> float:
    value = divide(numerator=numerator, denominator=denominator)
    return divide(numerator=value, denominator=2.0)


@graph
def uncaught_ratio(numerator: float, denominator: float) -> float:
    value = divide.bind(catch=True).bind(catch=False)(numerator=numerator, denominator=denominator)
    return divide(numerator=value, denominator=2.0)


@graph
def recover_subgraph(numerator: float, denominator: float) -> float:
    """Catch the failure propagated to a called graph's process node."""
    value, failure = bare_ratio.bind(catch=True)(numerator=numerator, denominator=denominator)
    if isinstance(failure, ZeroDenominator):
        selected = recover_zero()
    else:
        selected = value
    return selected


@graph
def recover_by_failure_presence(numerator: float, denominator: float) -> float:
    """Check whether the call produced a failure."""
    value, failure = divide.bind(catch=True)(numerator=numerator, denominator=denominator)
    if failure is None:
        selected = value
    else:
        selected = recover_zero()
    return selected


@graph
def unpack_bound_pair(numerator: float, denominator: float) -> float:
    pair = divide.bind(catch=True)(numerator=numerator, denominator=denominator)
    value, failure = pair
    if failure is None:
        selected = value
    else:
        selected = recover_zero()
    return selected


@graph
def unpack_caught_wrong_arity(value: float) -> float:
    success, _, _ = divide.bind(catch=True)(numerator=value, denominator=1)
    return success


@graph
def select_caught_pair_field(value: float) -> float:
    pair = divide.bind(catch=True)(numerator=value, denominator=1)
    return pair.value


@graph
def pass_caught_pair_as_value(value: float) -> int:
    pair = divide.bind(catch=True)(numerator=value, denominator=1)
    return increment_status(status=pair)


@graph
def return_failure_as_data(value: float) -> Failure | None:
    """Reject returning a caught failure as a provenance output."""
    _, failure = divide.bind(catch=True)(numerator=value, denominator=0)
    return failure


@graph
def pass_failure_as_data(value: float) -> int:
    """Reject wiring a caught failure to a process input."""
    _, failure = divide.bind(catch=True)(numerator=value, denominator=0)
    return increment_status(status=failure)


@graph
def pass_nested_failure_as_data(value: float) -> int:
    """Reject passing a failure from an enclosing region to a task."""
    _, failure = divide.bind(catch=True)(numerator=value, denominator=0)
    if failure is None:
        result = increment_status(status=0)
    else:
        result = increment_status(status=failure)
    return result


@graph
def catch_without_declared_failures(value: int) -> ExitCode:
    return report_exit_code.bind(catch=True)(value=value)


@graph
def catch_with_extra_arguments(value: float) -> float | None:
    result, _ = divide.bind('quotient', True, False)(numerator=value, denominator=1)
    return result


@graph
def catch_with_conversion(value: float) -> float | None:
    result, _ = divide.bind('quotient', bool(5))(numerator=value, denominator=1)
    return result


@graph
def catch_with_integer(value: float) -> float | None:
    result, _ = divide.bind(catch=1)(numerator=value, denominator=1)
    return result


@graph
def catch_after_invocation(value: float) -> float | None:
    result, _ = divide(numerator=value, denominator=1).bind(catch=True)(numerator=value, denominator=1)
    return result


@graph
def caller_reassignment(value: float) -> float | None:
    configured = divide.bind(catch=True)
    configured = divide.bind(catch=False)
    return configured(numerator=value, denominator=1).value


@graph
def matched_signed(numerator: float, denominator: float) -> float:
    """Recover from a zero denominator and use a fallback for other failures."""
    value, failure = divide_signed.bind(catch=True)(numerator=numerator, denominator=denominator)
    if isinstance(failure, ZeroDenominator):
        if value is None:
            selected = recover_zero()
        else:
            selected = value
    elif value is None:
        selected = union_fallback()
    else:
        selected = value
    return selected


@graph
def matched_negated(numerator: float, denominator: float) -> float:
    """Use a negated type check to select recovery."""
    value, failure = divide_signed.bind(catch=True)(numerator=numerator, denominator=denominator)
    if not isinstance(failure, ZeroDenominator):
        if value is None:
            selected = union_fallback()
        else:
            selected = value
    elif value is None:
        selected = recover_zero()
    else:
        selected = value
    return selected


class AlsoZero(Failure): ...


@task
def recover_other_type() -> float:
    """Return a distinct value if the other failure type matches."""
    return -1.0


@graph
def matched_distinct_type(numerator: float, denominator: float) -> float:
    """Check that a different failure class does not match."""
    value, failure = divide.bind(catch=True)(numerator=numerator, denominator=denominator)
    if isinstance(failure, AlsoZero):
        if value is None:
            selected = recover_other_type()
        else:
            selected = value
    elif value is None:
        selected = recover_zero()
    else:
        selected = value
    return selected


# rejected at lowering: failure metadata is not a scalar operand.
@graph
def matched_equality(value: float) -> float:
    """Compare failure metadata as a number."""
    success, failure = divide.bind(catch=True)(numerator=value, denominator=0.0)
    if failure == 1:
        selected = recover_zero()
    else:
        selected = success
    return selected


# rejected at lowering: a failure type test needs a resolvable Failure subclass.
@graph
def matched_unknown_failure_type(value: float) -> float:
    """Test against a failure type that does not exist."""
    success, failure = divide.bind(catch=True)(numerator=value, denominator=0.0)
    if isinstance(failure, UnknownFailure):  # noqa: F821
        selected = recover_zero()
    else:
        selected = success
    return selected


@task
def divide_quotient(numerator: float, denominator: float) -> Result[Quotient, ZeroDenominator]:
    """Divide, declaring a structured success instead of a leaf."""
    if denominator == 0:
        return Err(ZeroDenominator('The denominator is zero.', invalidates_cache=True))
    return Ok(Quotient(ratio=numerator / denominator))


@graph
def selected_ratio(numerator: float, denominator: float) -> float:
    """Pass a structured success value to a task."""
    value, failure = divide_quotient.bind(catch=True)(numerator=numerator, denominator=denominator)
    if failure is None:
        selected = read_quotient(value=value)
    else:
        selected = recover_zero()
    return selected


class ModelQuotient(pydantic.BaseModel):
    """A pydantic success type, adapted to a namespace like a `PortModel`."""

    ratio: float


class TupleQuotient(t.NamedTuple):
    """A named-tuple success type, adapted to a namespace like a `PortModel`."""

    ratio: float


@task
def divide_model(numerator: float, denominator: float) -> Result[ModelQuotient, ZeroDenominator]:
    """Divide, declaring a pydantic success."""
    return Ok(ModelQuotient(ratio=numerator / denominator))


@task
def divide_tuple(numerator: float, denominator: float) -> Result[TupleQuotient, ZeroDenominator]:
    """Divide, declaring a named-tuple success."""
    return Ok(TupleQuotient(ratio=numerator / denominator))


@graph
def field_ratio(numerator: float, denominator: float) -> float:
    """Select a structured field without a call on one arm; recover on the other."""
    value, failure = divide_quotient.bind(catch=True)(numerator=numerator, denominator=denominator)
    if failure is None:
        selected = value.ratio
    else:
        selected = recover_zero()
    return selected


@task
def noop() -> Result[None, ZeroDenominator]:
    """Validate without producing a value; the success arm stays empty."""
    return Ok(None)


# rejected at runtime: structured successes reject undeclared fields.
@task
def extra_field(value: float) -> Result[Quotient, ZeroDenominator]:
    """Return a structured success with an undeclared field."""
    return Ok({'ratio': value, 'typo': value})  # type: ignore[arg-type] - misuse: field outside Quotient


@graph
def quotient_ratio(numerator: float, denominator: float) -> float:
    """Divide, recovering with zero on any declared failure."""
    value, failure = divide_quotient.bind(catch=True)(numerator=numerator, denominator=denominator)
    if isinstance(failure, Failure):
        selected = recover_zero()
    else:
        selected = read_quotient(value=value)
    return selected


@task
def divide_reported(numerator: float, denominator: float) -> Result[float, NegativeNumerator]:
    """Divide, formatting the declared message with the offending input."""
    if numerator < 0:
        return Err(NegativeNumerator(f'Negative numerator: {numerator}'))
    return Ok(numerator / denominator)


class MaybeQuotient(PortModel):
    """A structured success with a nullable field."""

    ratio: float | None = None


@task
def divide_maybe(numerator: float, denominator: float) -> Result[MaybeQuotient, ZeroDenominator]:
    """Divide, leaving the ratio empty when there is nothing to report."""
    if denominator == 0:
        return Err(ZeroDenominator('The denominator is zero.', invalidates_cache=True))
    if numerator == 0:
        return Ok(MaybeQuotient(ratio=None))
    return Ok(MaybeQuotient(ratio=numerator / denominator))


@graph
def direct_arm(numerator: float, denominator: float) -> float:
    """Return the success arm itself; the graph output is absent on failure."""
    value, _ = divide.bind(catch=True)(numerator=numerator, denominator=denominator)
    return value


@graph
def direct_field(numerator: float, denominator: float) -> float:
    """Return a field of the structured success; the graph output is absent on failure."""
    value, _ = divide_quotient.bind(catch=True)(numerator=numerator, denominator=denominator)
    return value.ratio


# rejected at decoration: Result requires a success type.
def bare_result(value: int) -> Result:
    """Reject an unparameterized `Result` at decoration."""
    return value  # type: ignore[return-value] - misuse: bare Result


# rejected at decoration: task results do not nest.
def nested_result(value: int) -> Result[Result[int, ZeroDenominator], ZeroDenominator]:
    """Reject a nested `Result` success type at decoration."""
    return Ok(Ok(value))


def structured_success(value: int) -> Result[Quotient, ZeroDenominator]:
    """Accept a structured success type at decoration."""
    return Ok(Quotient(ratio=value))


# rejected at decoration: name multiple task outputs instead of a tuple.
def tuple_success(value: int) -> Result[tuple[int, int], ZeroDenominator]:
    """Reject a tuple success type at decoration."""
    return Ok((value, value))
