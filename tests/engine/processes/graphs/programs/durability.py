###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Durability declarations shared by the graph behavior suites."""

import typing as t

from aiida import orm
from aiida.engine import PortField, PortModel, graph, task
from aiida.engine.processes.graphs.results import Ok, Result
from tests.engine.processes.graphs.programs.results import DivisionErrors

Scratch = t.Annotated[float, PortField(durable=False)]


@task
def estimate(seed: float) -> Scratch:
    return 2 * seed


@graph
def prepare(seed: float) -> Scratch:
    return estimate(seed=seed)


@task
def normalize(estimate: Scratch) -> float:
    return estimate / 10


class Report(PortModel):
    score: float


@graph
def report(seed: float) -> Report:
    scratch = prepare(seed=seed)
    score = normalize(estimate=scratch)
    return {'score': score}


@task
def durable_consumer(value: float) -> float:
    return value


@graph
def implicit_promotion(seed: float) -> float:
    scratch = prepare(seed=seed)
    return durable_consumer(value=scratch)


class CheckpointInputs(PortModel):
    estimate: Scratch


@graph
def launch_scratch(bundle: CheckpointInputs) -> float:
    return normalize(estimate=bundle.estimate)


class MixedOutputs(PortModel):
    buffer: t.Annotated[bytes, PortField(durable=False)]
    length: int


@task
def make_buffer() -> MixedOutputs:
    return MixedOutputs(buffer=b'checkpoint', length=10)


@task
def buffer_length(buffer: t.Annotated[bytes, PortField(durable=False)]) -> int:
    return len(buffer)


@graph
def measure_buffer() -> int:
    prepared = make_buffer()
    return buffer_length(buffer=prepared.buffer)


@task
def invalid_estimate() -> t.Annotated[orm.Float, PortField(durable=False)]:
    return orm.Float(6.0)


@graph
def invalid_checkpoint() -> float:
    scratch = invalid_estimate()
    return normalize(estimate=scratch)


@task
def fail_after_reading(value: Scratch) -> float:
    msg = f'cannot normalize {value}'
    raise RuntimeError(msg)


@graph
def failing_workflow(seed: float) -> float:
    scratch = estimate(seed=seed)
    return fail_after_reading(value=scratch)


def scalar_success() -> Result[Scratch, DivisionErrors]:
    return Ok(6.0)


scalar_result = task(scalar_success)


@graph
def scalar_result_workflow() -> float:
    value, _error = scalar_result()
    return normalize(estimate=value)


@task
def decrease(value: Scratch) -> Scratch:
    return value - 1


@task
def scratch_positive(value: Scratch) -> t.Annotated[bool, PortField(durable=False)]:
    return value > 0


@graph
def checkpoint_loop(value: Scratch) -> float:
    while scratch_positive(value=value):
        value = decrease(value=value)
    return normalize(estimate=value)


@task
def scratch_failure() -> Result[MixedOutputs, DivisionErrors]:
    from aiida.engine.processes.graphs.results import Err

    return Err(DivisionErrors.ZERO_DENOMINATOR)


@graph
def recover_checkpoint_error() -> float:
    _value, error = scratch_failure()
    if error is DivisionErrors.ZERO_DENOMINATOR:
        result = durable_consumer(value=1.0)
    else:
        result = durable_consumer(value=0.0)
    return result


@task
def omitted_checkpoint_field() -> MixedOutputs:
    return {'length': 10}  # type: ignore[return-value]


@graph
def missing_checkpoint_output() -> int:
    value = omitted_checkpoint_field()
    return value.length


@graph
def checkpoint_forward(seed: float) -> Scratch:
    return durable_consumer(value=seed)


@graph
def forwarded_workflow(seed: float) -> float:
    value = checkpoint_forward(seed=seed)
    return normalize(estimate=value)
