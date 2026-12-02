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
