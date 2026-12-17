###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""`CalcJob` tasks shared by the graph behavior suites."""

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.engine import dataflow
from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import Code
from tests.engine.processes.graphs.programs.calls import chain
from tests.engine.processes.graphs.programs.tasks import add, decrement, is_positive
from tests.engine.processes.graphs.programs.workchains import add_chain

add_calc = task(ArithmeticAddCalculation)


@graph
def add_single(x: int, y: int, code: Code) -> int | float:
    """Add two numbers through a single `CalcJob` call."""
    total = add_calc(x=x, y=y, code=code)
    return total.sum


@graph
def add_named(x: int, y: int, code: Code) -> int | float:
    """Use the explicit call-site name for scheduler options."""
    total = add_calc.bind(alias='sum_values')(x=x, y=y, code=code)
    return total.sum


@graph
def add_independent(x: int, y: int, code: Code) -> int | float:
    """Add two numbers through two independent `CalcJob` calls in a dataflow block, then add their sums."""
    with dataflow():
        first = add_calc(x=x, y=y, code=code)
        second = add_calc(x=y, y=x, code=code)
    total = add_calc(x=first.sum, y=second.sum, code=code)
    return total.sum


@graph
def add_nested(x: int, y: int, code: Code) -> int | float:
    """Add two numbers through a nested graph holding the `CalcJob` call."""
    return add_inner(x=x, y=y, code=code)


@graph
def add_inner(x: int, y: int, code: Code) -> int | float:
    """Add two numbers through a single `CalcJob` call."""
    total = add_calc(x=x, y=y, code=code)
    return total.sum


@graph
def add_twice(x: int, y: int, code: Code) -> int | float:
    """Add two numbers through two chained `CalcJob` calls."""
    first = add_calc(x=x, y=y, code=code)
    second = add_calc(x=first.sum, y=y, code=code)
    return second.sum


@graph
def calls_in_loop(value: int, rounds: int, code: Code) -> int | float:
    """Call a `CalcJob`, a `WorkChain`, and a nested graph in every loop iteration."""
    count = add(x=rounds, y=0)
    total = add_calc(x=value, y=0, code=code)
    while is_positive(value=count):
        total = add_calc(x=value, y=1, code=code)
        value = chain(x=add_chain(x=value, y=1).result, y=0)
        count = decrement(value=count)
    return total.sum


@graph
def add_calc_in_loop(value: int, rounds: int, code: Code) -> int | float:
    """Seed a `CalcJob` result under an alias, then call the `CalcJob` once per loop iteration."""
    total = add_calc.bind('seed')(x=value, y=0, code=code)
    while is_positive(value=rounds):
        total = add_calc(x=value, y=rounds, code=code)
        rounds = decrement(value=rounds)
    return total.sum
