###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar batch 1 declarations: numeric ordering comparisons running inline.

Each graph computes `<`, `<=`, `>`, or `>=` inline and passes the boolean to an
explicit task argument or branch test. Graphs never return computed values directly:
only task outputs carry provenance.
"""

from aiida.engine.processes.exit_code import ExitCode, ExitCodeEnum
from aiida.engine.processes.graphs.lowering import graph, task
from aiida.engine.processes.graphs.results import Err, Ok, Result
from aiida.orm import Float, Int
from tests.engine.processes.graphs.programs.tasks import add, decrement, is_positive


@task
def echo_bool(value: bool) -> bool:
    """Return one boolean, recording the inline comparison as task provenance."""
    return value


@task
def echo_float(value: float) -> float:
    """Return one float, recording an inline division as task provenance."""
    return value


@graph
def gt_flag(x: int, y: int) -> bool:
    """Inline `>` passed to an explicit task."""
    flag = x > y
    return echo_bool(value=flag)


@graph
def lt_flag(x: int, y: int) -> bool:
    """Inline `<` passed to an explicit task."""
    return echo_bool(value=x < y)


@graph
def le_flag(x: int, y: int) -> bool:
    """Inline `<=` passed to an explicit task."""
    return echo_bool(value=x <= y)


@graph
def ge_flag(x: int, y: int) -> bool:
    """Inline `>=` passed to an explicit task."""
    return echo_bool(value=x >= y)


@graph
def nested_ordering(x: int, y: int, z: float) -> bool:
    """Nested arithmetic inside a comparison, promoting to `float` for the check."""
    return echo_bool(value=(x + y) * 1.0 >= z)


@graph
def orm_ordering(x: Int, y: Float) -> bool:
    """Mixed `Int`/`Float` operands comparing inline."""
    return echo_bool(value=x < y)


@graph
def choose_by_sign(x: int) -> int:
    """Branch directly on an inline comparison."""
    if x > 0:
        chosen = add(x=x, y=1)
    else:
        chosen = add(x=x, y=2)
    return chosen


@graph
def count_down(n: int) -> int:
    """Exercise ordering inside restartable loop state without carrying inline values."""
    total = add(x=n, y=0)
    while is_positive(value=total):
        if total > 2:
            total = decrement(value=total)
        else:
            total = decrement(value=total)
    return total


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_bool_ordering(flag: bool) -> bool:
    """Booleans do not support ordering."""
    return echo_bool(value=flag > True)  # type: ignore[operator]


@graph
def reject_str_ordering(name: str) -> bool:
    """Strings do not support ordering."""
    return echo_bool(value=name > 'a')  # type: ignore[operator]


@graph
def reject_nullable_ordering(value: int | None) -> bool:
    """Nullable inputs may be absent, so ordering cannot use them."""
    return echo_bool(value=value > 0)  # type: ignore[operator]


@graph
def reject_chained(x: int, y: int, z: int) -> bool:
    """Only one comparison per line runs inline."""
    return echo_bool(value=x < y < z)  # type: ignore[operator]


@graph
def reject_direct(x: int) -> bool:
    """Computed values are not stored nodes, so graphs cannot return them directly."""
    return x > 0  # type: ignore[return-value]


@graph
def eq_flag(x: int, y: int) -> bool:
    """Inline `==` over numbers passed to an explicit task."""
    return echo_bool(value=x == y)


@graph
def ne_flag(x: int, y: int) -> bool:
    """Inline `!=` over numbers passed to an explicit task."""
    flag = x != y
    return echo_bool(value=flag)


@graph
def eq_bool_flag(a: bool, b: bool) -> bool:
    """Inline `==` over booleans passed to an explicit task."""
    return echo_bool(value=a == b)


@graph
def eq_mixed_promotes(x: int, y: float) -> bool:
    """Inline `==` mixing `int` and `float` operands."""
    return echo_bool(value=x == y)


@graph
def choose_by_equality(x: int, y: int) -> int:
    """Branch directly on an inline equality."""
    if x == y:
        chosen = add(x=x, y=1)
    else:
        chosen = add(x=x, y=2)
    return chosen


# Rejected at build time for equality: the message after the colon is matched by the suite.


@graph
def reject_mixed_eq(x: int, flag: bool) -> bool:
    """Numbers and booleans never compare equal inline."""
    return echo_bool(value=x == flag)  # type: ignore[operator]


@graph
def reject_eq_none(x: int) -> bool:
    """`== None` never runs; test presence with `is None` instead."""
    return echo_bool(value=x == None)  # type: ignore[operator]  # noqa: E711 - the rejected form is the test


@graph
def not_flag(flag: bool) -> bool:
    """Inline `not` over a boolean wire."""
    return echo_bool(value=not flag)


@graph
def not_comparison(x: int, y: int) -> bool:
    """Inline `not` over a comparison."""
    return echo_bool(value=not (x > y))


@graph
def double_negation(flag: bool) -> bool:
    """Nested `not` still reads as a boolean."""
    negated = not flag
    return echo_bool(value=not negated)


@graph
def choose_by_negation(x: int) -> int:
    """Branch directly on an inline negation."""
    if not (x > 0):
        chosen = add(x=x, y=1)
    else:
        chosen = add(x=x, y=2)
    return chosen


# Rejected at build time for `not`: the message after the colon is matched by the suite.


@graph
def reject_not_int(x: int) -> bool:
    """`not` reads booleans, not numbers."""
    return echo_bool(value=not x)  # type: ignore[operator]


@graph
def is_none_flag(value: int | None) -> bool:
    """Inline `is None` over a nullable wire."""
    return echo_bool(value=value is None)


@graph
def is_not_none_flag(value: int | None) -> bool:
    """Inline `is not None` over a nullable wire."""
    flag = value is not None
    return echo_bool(value=flag)


@graph
def negated_presence(value: int | None) -> bool:
    """Inline `not` over a presence test."""
    return echo_bool(value=not (value is None))  # noqa: E714 - the negation form is the regression


@graph
def choose_by_presence(value: int | None) -> int:
    """Branch directly on an inline presence test."""
    if value is None:
        chosen = add(x=1, y=1)
    else:
        chosen = add(x=1, y=2)
    return chosen


@graph
def presence_as_condition(value: int | None, fallback: int) -> int:
    """Bind presence once, then branch on the named wire."""
    present = value is not None
    if present:
        chosen = add(x=fallback, y=1)
    else:
        chosen = add(x=fallback, y=2)
    return chosen


class ParityErrors(ExitCodeEnum):
    """Declared failures of the parity check."""

    ODD = ExitCode(410, 'Odd value.')


@task
def check_even(value: int) -> Result[int, ParityErrors]:
    """Return the value when even, or the declared odd failure."""
    if value % 2:
        return Err(ParityErrors.ODD)
    return Ok(value)


@graph
def member_flag(value: int) -> bool:
    """Inline `is` against a declared error member."""
    _, error = check_even(value=value)
    return echo_bool(value=error is ParityErrors.ODD)


@graph
def member_not_flag(value: int) -> bool:
    """Inline `is not` against a declared error member."""
    _, error = check_even(value=value)
    failed = error is not ParityErrors.ODD
    return echo_bool(value=failed)


@graph
def negated_member(value: int) -> bool:
    """Inline `not` over a member test."""
    _, error = check_even(value=value)
    return echo_bool(value=not (error is ParityErrors.ODD))  # noqa: E714 - the negation form is the regression


@graph
def choose_by_member(value: int, fallback: int) -> int:
    """Branch directly on an inline member test."""
    _, error = check_even(value=value)
    if error is ParityErrors.ODD:
        chosen = add(x=fallback, y=1)
    else:
        chosen = add(x=fallback, y=0)
    return chosen


# Rejected at build time for member tests: the message after the colon is matched by the suite.


@graph
def reject_arbitrary_identity(x: int, y: int) -> bool:
    """Arbitrary `is` identities never run."""
    return echo_bool(value=x is y)  # type: ignore[operator]


@graph
def guarded_divisor(value: int, divisor: int) -> int:
    """Skip a zero divisor before dividing; the guarded side never runs when skipped."""
    if divisor != 0 and value % divisor == 0:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def lazy_rhs(value: int, flag: bool) -> int:
    """Evaluate the right-hand task only when the left-hand flag selects it."""
    if flag and is_positive(value=value):
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def lazy_or(value: int, flag: bool) -> int:
    """Skip the right-hand task when the left-hand flag already selects the side."""
    if flag or is_positive(value=value):
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def chained_guards(value: int, flag: bool, other: bool) -> int:
    """Fold three operands left to right, skipping every unselected task."""
    if flag and other and is_positive(value=value):
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def bounded_count(value: int, target: int, max_steps: int) -> int:
    """Step toward a target until it matches or the attempt budget runs out."""
    attempts = add(x=0, y=0)
    while value != target and attempts < max_steps:
        value = add(x=value, y=-1)
        attempts = add(x=attempts, y=1)
    return add(x=value, y=attempts)


# Rejected at build time for boolean combinations.


@graph
def reject_int_operands(value: int, flag: bool) -> int:
    """Combine an integer with a flag; operands must read as booleans."""
    if value and flag:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def choose_value(value: int, flag: bool) -> int:
    """Select between two task calls; only the taken call runs."""
    chosen = add(x=value, y=1) if flag else add(x=value, y=2)
    return chosen


@graph
def const_arms(value: int, flag: bool) -> int:
    """Select between two scalar constants feeding one task."""
    # Constants cannot bind directly, so route them through tasks: use inline arithmetic
    # producing the constants (`value*0+1` is `1`) to keep the arms task-free yet traceable.
    # Simpler: select between two existing wires computed inline from the flag.
    one = value * 0 + 1
    two = value * 0 + 2
    chosen = one if flag else two
    return add(x=value, y=chosen)


@graph
def ref_arms(value: int, other: int, flag: bool) -> int:
    """Select between two existing wires without running any task in the arms."""
    chosen = value if flag else other
    return add(x=chosen, y=1)


@graph
def expr_arms(value: int, flag: bool) -> int:
    """Select between two inline expressions computed in the taken arm."""
    chosen = (value + 1) if flag else (value - 1)
    return add(x=chosen, y=0)


@graph
def arg_conditional(value: int, other: int, flag: bool) -> int:
    """Select one task argument inline; the arm decision feeds the call."""
    return add(x=value if flag else other, y=1)


@graph
def nested_conditional(value: int, flag: bool, flip: bool) -> int:
    """Nest one selection inside another; each level selects its own side."""
    chosen = (add(x=value, y=1) if flip else add(x=value, y=2)) if flag else add(x=value, y=3)
    return chosen


@graph
def loop_conditional(value: int, flag: bool) -> int:
    """Re-evaluate one task-checked selection before every iteration."""
    total = add(x=value, y=0)
    while is_positive(value=total) if flag else False:
        total = decrement(value=total)
    return total


@graph
def truediv_op(x: int, y: int) -> float:
    """Inline `/` promoting `int` operands to `float` for an explicit task."""
    return echo_float(value=x / y)


@graph
def truediv_mixed(x: int, y: float) -> float:
    """Inline `/` mixing `int` and `float` operands."""
    total = x / y
    return echo_float(value=total)


@graph
def div_by_zero(x: int) -> float:
    """Division by zero builds but fails at runtime with a task hint."""
    return echo_float(value=x / 0)
