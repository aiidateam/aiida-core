###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Restart-loop programs: a fallible step retried until it succeeds."""

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.engine.processes.graphs.results import Err, Failure, Ok, Result
from aiida.orm import StructureData


class UnstableStep(Failure): ...


class UnhandledFailure(Failure): ...


@task
def zero() -> int:
    """Seed the attempt counter."""
    return 0


@task
def step(attempt: int) -> int:
    """Count one further attempt."""
    return attempt + 1


@task
def should_restart(value: float | None, attempt: int, max_attempts: int) -> bool:
    """Decide whether another attempt remains after a declared failure."""
    return value is None and attempt < max_attempts


@task
def run_step(structure: StructureData, attempt: int) -> Result[float, UnstableStep]:
    """Fail the first two attempts, then succeed."""
    if attempt < 2:
        return Err(UnstableStep('Unstable step.'))
    return Ok(1.5)


@task
def ensure(value: float | None) -> float:
    """Read the recovered value, failing loudly when none remains."""
    if value is None:
        raise ValueError('the step never succeeded.')
    return value


@task
def flip_step(attempt: int) -> Result[float, UnstableStep]:
    """Return a declared failure on the second iteration."""
    if attempt == 1:
        return Err(UnstableStep('Unstable step.'))
    return Ok(float(attempt))


@task
def keep_going(attempt: int) -> bool:
    """Iterate twice."""
    return attempt < 2


@task
def mark_absent() -> str:
    """Record that the previous iteration left no value arm."""
    return 'absent'


@task
def mark_present(value: float) -> str:
    """Record that the previous iteration left a value arm."""
    return f'present:{value}'


@task
def check_recovered(marker: str, value: float | None) -> str:
    """Return the marker, requiring the final iteration to have succeeded."""
    if value is None:
        raise ValueError('the final iteration never succeeded.')
    return marker


@graph
def absent_arm_resets() -> str:
    """Check that a caught failure clears the previous iteration's value."""
    attempt = zero()
    marker = mark_absent()
    value, _ = flip_step.bind(catch=True)(attempt=attempt)
    retry = keep_going(attempt=attempt)
    while retry:
        attempt = step(attempt=attempt)
        if value is None:
            marker = mark_absent()
        else:
            marker = mark_present(value=value)
        value, _ = flip_step.bind(catch=True)(attempt=attempt)
        retry = keep_going(attempt=attempt)
    return check_recovered(marker=marker, value=value)


@task
def read_last(value: float | None) -> float:
    """Return the value arm of the final iteration."""
    if value is None:
        raise ValueError('the final iteration never succeeded.')
    return value


@graph
def discarded_arm() -> float:
    """Use `_` to keep process metadata out of the loop state."""
    attempt = zero()
    value, _ = flip_step.bind(catch=True)(attempt=attempt)
    retry = keep_going(attempt=attempt)
    while retry:
        attempt = step(attempt=attempt)
        value, _ = flip_step.bind(catch=True)(attempt=attempt)
        retry = keep_going(attempt=attempt)
    return read_last(value=value)


@task
def report_unhandled(value: float | None) -> Result[float, UnhandledFailure]:
    """Translate an unrecovered failure into the shared machinery vocabulary."""
    if value is None:
        return Err(UnhandledFailure('The process failed with an unhandled failure.'))
    return Ok(value)


@graph
def restartable(structure: StructureData, max_attempts: int) -> float:
    """Retry a fallible step until it succeeds or attempts run out."""
    attempt = zero()
    value, _ = run_step.bind(catch=True)(structure=structure, attempt=attempt)
    retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
    while retry:
        attempt = step(attempt=attempt)
        value, _ = run_step.bind(catch=True)(structure=structure, attempt=attempt)
        retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
    return ensure(value=value)


class OutOfWalltime(Failure): ...


class ComputingCholesky(Failure): ...


@task
def mock_step(attempt: int) -> Result[float, OutOfWalltime | ComputingCholesky]:
    """Return two declared failures, then succeed."""
    if attempt == 0:
        return Err(OutOfWalltime())
    if attempt == 1:
        return Err(ComputingCholesky())
    return Ok(1.0)


@task
def handle_walltime(parameters: dict) -> dict:
    """Update the restart mode after a walltime failure."""
    return {**parameters, 'restart_mode': 'restart'}


@task
def handle_diagonalization(parameters: dict) -> dict:
    """Try the next diagonalization algorithm."""
    tried = parameters.get('tried', [])
    remaining = [value for value in ['david', 'cg'] if value not in tried]
    return {**parameters, 'diagonalization': remaining[-1], 'tried': [*tried, remaining[-1]]}


@graph
def attempt_with_recovery(attempt: int, parameters: dict) -> dict:
    """Apply the handler selected by this attempt's outcome."""
    result = mock_step.bind(catch=True)(attempt=attempt)
    fixed = parameters
    if isinstance(result.failure, OutOfWalltime):
        fixed = handle_walltime(parameters=fixed)
    if isinstance(result.failure, ComputingCholesky):
        fixed = handle_diagonalization(parameters=fixed)
    return {'value': result.value, 'parameters': fixed}


@graph
def chained_retry(parameters: dict, max_attempts: int) -> float:
    """Retry with the appropriate handler until the step succeeds."""
    attempt = zero()
    value, fixed = attempt_with_recovery(attempt=attempt, parameters=parameters)
    retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
    while retry:
        attempt = step(attempt=attempt)
        value, fixed = attempt_with_recovery(attempt=attempt, parameters=fixed)
        retry = should_restart(value=value, attempt=attempt, max_attempts=max_attempts)
    return ensure(value=value)
