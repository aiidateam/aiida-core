###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Restart policy tasks: the shared vocabulary without the retry loop.

The retry loop (`restartable`, `chained_retry`) binds task failures with
`catch`, which belongs to the boundary compiler; only the policy tasks
that the loop consults live here, launched directly.
"""

from aiida.engine import task
from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.graphs.results import Err, Ok, RestartErrors, Result


class StepErrors(ExitCodeEnum):
    """Declared failures of the retried step."""

    UNSTABLE = ExitCode(410, 'Unstable step.')


@task
def report_unhandled(value: float | None, error: StepErrors | None) -> Result[float, RestartErrors]:
    """Translate an unrecovered failure into the shared machinery vocabulary."""
    if error is not None or value is None:
        return Err(RestartErrors.UNHANDLED_FAILURE)
    return Ok(value)


class MockWorkflowErrors(ExitCodeEnum):
    """Workflow failures of the mock calculation."""

    KNOWN_UNRECOVERABLE_FAILURE = ExitCode(310, 'The calculation failed with a known unrecoverable error.')


class MockScientificCodeErrors(ExitCodeEnum):
    """Calculation failures the handlers match."""

    OUT_OF_WALLTIME = ExitCode(400, 'The calculation stopped prematurely because it ran out of walltime.')
    COMPUTING_CHOLESKY = ExitCode(462, 'The code failed during the cholesky factorization.')
    DIAGONALIZATION_TOO_MANY_BANDS_NOT_CONVERGED = ExitCode(
        463, 'Too many bands failed to converge during the diagonalization.'
    )


CalculationFailure = MockWorkflowErrors | MockScientificCodeErrors | RestartErrors
"""Every failure the chain handles, as one union."""


@task
def handle_walltime(error: CalculationFailure | None, parameters: dict) -> dict:
    """Claim walltime failures, passing anything else through unchanged."""
    if error is not MockScientificCodeErrors.OUT_OF_WALLTIME:
        return parameters
    updated = dict(parameters)
    updated['restart_mode'] = 'restart'
    return updated


@task
def handle_diagonalization(error: CalculationFailure | None, parameters: dict) -> dict:
    """Claim diagonalization failures, passing anything else through unchanged."""
    if error not in (
        MockScientificCodeErrors.COMPUTING_CHOLESKY,
        MockScientificCodeErrors.DIAGONALIZATION_TOO_MANY_BANDS_NOT_CONVERGED,
    ):
        return parameters
    tried = parameters.get('tried', [])
    remaining = [value for value in ['david', 'cg'] if value not in tried]
    updated = dict(parameters)
    updated['diagonalization'] = remaining[-1]
    updated['tried'] = [*tried, remaining[-1]]
    return updated
