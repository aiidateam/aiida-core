###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Lazy boolean and ternary declarations shared by the graph behavior suites.

Covers ``not``, short-circuit ``and``/``or`` over strict booleans, ternaries
over a common non-nullable scalar type, and chained ordering comparisons.
Every deferred arm stays pure: it may read already-bound wires but never
dispatch a child process, so a skipped arm (for example one dividing by zero)
never runs. Non-boolean predicates run natively with Python truthiness; calls
hiding in deferred positions are rejected because tracked calls are top-level
assignments. Ill-typed declarations live in `ill_typed`.
"""

from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.tasks import add, is_positive


@task
def consume_logic(value: bool) -> bool:
    """Store a boolean expression's result."""
    return value


@task
def consume_number(value: int) -> int:
    """Store an integer expression's result."""
    return value


@task
def consume_ratio(value: float) -> float:
    """Store a floating-point expression's result."""
    return value


@graph
def logic_not(flag: bool) -> bool:
    """Negate a boolean input."""
    result = consume_logic(value=not flag)
    return result


@graph
def logic_not_comparison(value: int) -> bool:
    """Negate a comparison without a task predicate."""
    result = consume_logic(value=not (value > 0))
    return result


@graph
def logic_and(first: bool, second: bool) -> bool:
    """Conjoin two boolean wires with short-circuit evaluation."""
    result = consume_logic(value=first and second)
    return result


@graph
def logic_or(first: bool, second: bool) -> bool:
    """Disjoin two boolean wires with short-circuit evaluation."""
    result = consume_logic(value=first or second)
    return result


@graph
def logic_multi_and(first: bool, second: bool, third: bool) -> bool:
    """Conjoin three boolean wires left-associatively."""
    result = consume_logic(value=first and second and third)
    return result


@graph
def ternary_int(flag: bool, first: int, second: int) -> int:
    """Select between two integer wires on a boolean flag."""
    result = consume_number(value=first if flag else second)
    return result


@graph
def ternary_promote(flag: bool, first: float, second: float) -> float:
    """Select between two float wires on a boolean flag."""
    result = consume_ratio(value=first if flag else second)
    return result


@graph
def chained_range(value: int) -> bool:
    """Test a wire against an interval with one chained comparison."""
    result = consume_logic(value=0 < value < 10)
    return result


@graph
def short_and(flag: bool, value: int) -> bool:
    """Skip a divide-by-zero comparison while the flag stays false."""
    result = consume_logic(value=flag and (value // 0 == 0))
    return result


@graph
def short_or(flag: bool, value: int) -> bool:
    """Skip a divide-by-zero comparison while the flag stays true."""
    result = consume_logic(value=flag or (value // 0 == 0))
    return result


@graph
def short_ternary(flag: bool, value: int) -> int:
    """Skip a divide-by-zero arm of a ternary while the flag stays true."""
    result = consume_number(value=(value + 1) if flag else (value // 0))
    return result


@graph
def branch_on_logic(value: int, first: bool, second: bool) -> int:
    """Branch on a conjunction without a task predicate."""
    if first and second:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def branch_on_not(value: int, flag: bool) -> int:
    """Branch on a negation without a task predicate."""
    if not flag:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def deferred_and_call(flag: bool, value: int) -> bool:
    """Reject a task call hiding in the deferred side of `and`."""
    result = consume_logic(value=flag and is_positive(value=value))
    return result


@graph
def deferred_member_receiver(flag: bool, value: int) -> bool:
    """Reject a task call inside the receiver of a deferred member call."""
    result = consume_logic(value=flag and add(x=value, y=1).bit_length() > 0)
    return result


@graph
def deferred_or_call(flag: bool, value: int) -> bool:
    """Reject a task call hiding in the deferred side of `or`."""
    result = consume_logic(value=flag or is_positive(value=value))
    return result


@graph
def deferred_ternary_call(flag: bool, value: int) -> int:
    """Reject task calls hiding in ternary branches."""
    result = consume_number(value=add(x=value, y=1) if flag else value)
    return result


@graph
def nonbool_not(value: int) -> bool:
    """Negate an integer operand natively."""
    result = consume_logic(value=not value)
    return result


@graph
def nonbool_ternary(value: int, first: int, second: int) -> int:
    """Guard a ternary by an integer's truth value natively."""
    result = consume_number(value=first if value else second)
    return result
