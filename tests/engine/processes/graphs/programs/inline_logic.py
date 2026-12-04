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
never runs. Rejected declarations exercise the source errors: non-boolean
predicates, mismatched ternary arms, and calls hiding in deferred positions.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs.tasks import add, is_positive


@task
def consume_logic(value: bool) -> bool:
    """Forward an inline boolean through a stored node."""
    return value


@task
def consume_number(value: int) -> int:
    """Forward an inline integer through a stored node."""
    return value


@task
def consume_ratio(value: float) -> float:
    """Forward an inline float through a stored node."""
    return value


@graph
def logic_not(flag: bool) -> bool:
    """Negate a boolean wire inline."""
    return consume_logic(value=not flag)


@graph
def logic_not_comparison(value: int) -> bool:
    """Negate an inline comparison without a task predicate."""
    return consume_logic(value=not (value > 0))


@graph
def logic_and(first: bool, second: bool) -> bool:
    """Conjoin two boolean wires with short-circuit evaluation."""
    return consume_logic(value=first and second)


@graph
def logic_or(first: bool, second: bool) -> bool:
    """Disjoin two boolean wires with short-circuit evaluation."""
    return consume_logic(value=first or second)


@graph
def logic_multi_and(first: bool, second: bool, third: bool) -> bool:
    """Conjoin three boolean wires left-associatively."""
    return consume_logic(value=first and second and third)


@graph
def ternary_int(flag: bool, first: int, second: int) -> int:
    """Select between two integer wires on a boolean flag."""
    return consume_number(value=first if flag else second)


@graph
def ternary_promote(flag: bool, first: float, second: float) -> float:
    """Select between two float wires on a boolean flag."""
    return consume_ratio(value=first if flag else second)


@graph
def chained_range(value: int) -> bool:
    """Test a wire against an interval with one chained comparison."""
    return consume_logic(value=0 < value < 10)


@graph
def short_and(flag: bool, value: int) -> bool:
    """Skip a divide-by-zero comparison while the flag stays false."""
    return consume_logic(value=flag and (value // 0 == 0))


@graph
def short_or(flag: bool, value: int) -> bool:
    """Skip a divide-by-zero comparison while the flag stays true."""
    return consume_logic(value=flag or (value // 0 == 0))


@graph
def short_ternary(flag: bool, value: int) -> int:
    """Skip a divide-by-zero arm of a ternary while the flag stays true."""
    return consume_number(value=(value + 1) if flag else (value // 0))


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
    return consume_logic(value=flag and is_positive(value=value))


@graph
def deferred_member_receiver(flag: bool, value: int) -> bool:
    """Reject a task call inside the receiver of a deferred member call."""
    return consume_logic(value=flag and add(x=value, y=1).bit_length() > 0)


@graph
def deferred_or_call(flag: bool, value: int) -> bool:
    """Reject a task call hiding in the deferred side of `or`."""
    return consume_logic(value=flag or is_positive(value=value))


@graph
def deferred_ternary_call(flag: bool, value: int) -> int:
    """Reject task calls hiding in ternary branches."""
    return consume_number(value=add(x=value, y=1) if flag else value)


@graph
def ternary_mismatch(flag: bool, count: int, label: str) -> int:
    """Reject ternary arms without a common scalar type."""
    return consume_number(value=count if flag else label)  # type: ignore[assignment]


@graph
def nonbool_and(flag: bool, value: int) -> bool:
    """Reject `and` with a non-boolean side."""
    return consume_logic(value=flag and value)  # type: ignore[operator]


@graph
def nonbool_not(value: int) -> bool:
    """Reject `not` on a non-boolean operand."""
    return consume_logic(value=not value)  # type: ignore[operator]


@graph
def nonbool_ternary(value: int, first: int, second: int) -> int:
    """Reject a ternary guarded by a non-boolean condition."""
    return consume_number(value=first if value else second)  # type: ignore[assignment]


@graph
def chained_mismatch(value: int) -> bool:
    """Reject a chained comparison mixing numeric and string bounds."""
    return consume_logic(value=0 < value < 'ten')  # type: ignore[comparison-overlap]
