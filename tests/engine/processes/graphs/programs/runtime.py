###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Graphs with execution inputs supplied through `runtime_config`."""

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.engine import WorkChain, graph, parallel_map, task
from aiida.orm import InstalledCode, Int
from tests.engine.processes.graphs.programs.tasks import decrement, is_positive


@task
def plain_add(x: int, y: int) -> int:
    """A plain function task classifies no execution inputs."""
    return x + y


add_calc = task(ArithmeticAddCalculation)


class ConfiguredChain(WorkChain):
    """Record an executable while returning an existing scientific input."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.input('executable', valid_type=InstalledCode)
        spec.output('result', valid_type=Int)
        spec.outline(cls.finish)

    def finish(self):
        self.out('result', self.inputs.x)


class ExposedChain(WorkChain):
    """Expose both scientific and execution inputs under the same namespace."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.expose_inputs(ConfiguredChain, namespace='child', namespace_options={'dynamic': False, 'valid_type': None})


configured_chain = task(ConfiguredChain)


@graph
def configured(x: int) -> int:
    """Call a task with an unwired executable supplied at launch."""
    result = configured_chain(x=x)
    return result.result


@graph
def wired(x: int, code: InstalledCode) -> int:
    """Wire the executable explicitly; configuration must not repeat it."""
    result = configured_chain(x=x, executable=code)
    return result.result


@graph
def inner_configured(x: int) -> int:
    """Hold the configured call inside a nested graph."""
    result = configured_chain(x=x)
    return result.result


@graph
def nested(x: int) -> int:
    """Reach a nested placement through one configuration level."""
    first = inner_configured(x=x)
    return inner_configured(x=first)


@graph
def branch(x: int, flag: bool) -> int:
    """Use the same static placement in either branch arm."""
    if flag:
        result = configured_chain(x=x)
    else:
        result = configured_chain(x=x)
    return result.result


@graph
def unconfigured_add(x: int, y: int) -> int | float:
    """Add through a `CalcJob` whose executable arrives at launch."""
    total = add_calc(x=x, y=y)
    return total.sum


@graph
def add_to_self(x: int) -> int | float:
    """Double a value through a `CalcJob` whose code arrives at launch."""
    total = add_calc(x=x, y=x)
    return total.sum


@graph
def map_add_to_self(values: list[int]) -> list[int | float]:
    """Map a graph holding an unconfigured `CalcJob` call."""
    return parallel_map(add_to_self, values)


@graph
def map_of_calcjob_maps(nested: list[list[int]]) -> list[list[int | float]]:
    """Map a graph that itself maps an unconfigured `CalcJob` call."""
    return parallel_map(map_add_to_self, nested)


@graph
def calcjob_map_in_loop(values: list[int], rounds: int) -> list[int | float]:
    """Map an unconfigured `CalcJob` call before a loop and in every iteration."""
    mapped = parallel_map(add_to_self, values)
    while is_positive(value=rounds):
        mapped = parallel_map(add_to_self, values)
        rounds = decrement(value=rounds)
    return mapped


@graph
def map_inner_configured(values: list[int]) -> list[int]:
    """Map a graph holding a `WorkChain` whose executable arrives at launch."""
    return parallel_map(inner_configured, values)
