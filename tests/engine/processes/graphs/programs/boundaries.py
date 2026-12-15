###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Task and graph boundaries of block-compiled graphs: process classes and module-qualified callees."""

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.engine import WorkChain, calcfunction, graph, task
from aiida.orm import Int
from tests.engine.processes.graphs.programs import python_blocks


@calcfunction
def add(x: Int, y: Int) -> Int:
    """Add two integers; creating nodes belongs in a `calcfunction`, not the `WorkChain` body."""
    return Int(x.value + y.value)


class AddWorkChain(WorkChain):
    """Add two integers through a single outline step."""

    @classmethod
    def define(cls, spec) -> None:  # type: ignore[override]
        super().define(spec)
        spec.input('x', valid_type=Int)
        spec.input('y', valid_type=Int)
        spec.output('result', valid_type=Int)
        spec.outline(cls.add_numbers)

    def add_numbers(self) -> None:
        """Store the sum of the two inputs."""
        self.out('result', add(self.inputs.x, self.inputs.y))


add_chain = task(AddWorkChain)
add_calc = task(ArithmeticAddCalculation)


@graph
def workchain_sum(x: int, y: int) -> int:
    offset: int = y * 2
    total = add_chain(x=x, y=offset)
    return total


@graph
def calcjob_recognized(x: int, y: int) -> int:
    """Compile a `CalcJob` call to a task call; its code arrives through `runtime_config`."""
    added = add_calc(x=x, y=y)  # noqa: F841 - compiled for its step only
    total = add_chain(x=x, y=y)
    return total


@graph
def module_qualified(value: int) -> int:
    result = python_blocks.increment(value=value)
    return result


@graph
def nested_qualified(value: int) -> int:
    result = python_blocks.increment(value=python_blocks.increment(value=value))
    return result


@graph
def aliased_handle(value: int) -> int:
    alias = python_blocks.increment  # noqa: F841 - rejected reference
    result = add_chain(x=value, y=value)
    return result


@graph
def handle_method(value: int) -> int:
    prepared: int = python_blocks.increment.run(value=value)
    result = add_chain(x=prepared, y=value)
    return result


@graph
def positional_process(value: int) -> int:
    result = add_chain(value, value)
    return result


@graph
def unknown_process_input(value: int) -> int:
    result = add_chain(x=value, z=value)
    return result


@graph
def missing_process_input(value: int) -> int:
    result = add_chain(x=value)
    return result


@graph
def calcjob_in_condition(value: int) -> int:
    result = add_chain(x=value, y=value)
    if add_calc(x=value, y=value):
        result = add_chain(x=value, y=value)
    return result
