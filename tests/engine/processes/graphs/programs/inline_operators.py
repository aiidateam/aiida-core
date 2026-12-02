###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar operator and comparison declarations shared by the graph behavior suites.

Covers eager inline ``+,-,*,//,%,/`` on finite numerics, ``+`` between strings,
``bool + int`` in either order (never ``bool + bool``), unary ``+,-`` on finite
``int``/``float``, integer-only ``**``, ``&``, ``|``, ``^``, ``<<``, ``>>``, numeric
ordering and equality, boolean equality, string equality, and ``is``/``is not``
against ``None``. Every graph feeds its inline result into a task so the graph
returns a stored node; inline results never cross the boundary directly. The
remaining declarations are rejected at build time: general ``bool`` arithmetic,
mismatched operand categories, matrix multiplication, chained comparisons,
short-circuit ``and``/``or``, and non-``None`` identity tests.
"""

from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs.tasks import add


@task
def consume_int(value: int) -> int:
    """Forward an inline integer through a stored node."""
    return value


@task
def consume_float(value: float) -> float:
    """Forward an inline float through a stored node."""
    return value


@task
def consume_bool(flag: bool) -> bool:
    """Forward an inline boolean through a stored node."""
    return flag


@task
def consume_str(label: str) -> str:
    """Forward an inline string through a stored node."""
    return label


@task
def is_ready(label: str) -> bool:
    """Decide whether a label already reads as ready."""
    return label == 'ready'


@task
def flag_ready(flag: bool) -> bool:
    """Forward an inline boolean decision."""
    return flag


@graph
def unary_signs(value: int) -> int:
    """Apply unary signs to a wire before wiring into a task."""
    return add(x=-value, y=+value)


@graph
def unary_float(value: float) -> float:
    """Apply a unary sign to a float wire."""
    return consume_float(value=-value)


@graph
def add_sub_mul(value: int) -> int:
    """Combine addition, subtraction, and multiplication eagerly."""
    return add(x=value + 1 - 2, y=value * 3)


@graph
def floor_mod(value: int) -> int:
    """Compute floor division and modulo eagerly."""
    return add(x=value // 3, y=value % 3)


@graph
def true_divide(value: int) -> float:
    """Divide integers inline; the result is always a float."""
    return consume_float(value=value / 2)


@graph
def string_concat(first: str, second: str) -> str:
    """Concatenate two string wires inline."""
    return consume_str(label=first + second)


@graph
def bool_int_add(flag: bool, count: int) -> int:
    """Add a boolean flag and an integer in both orders."""
    combined = flag + count
    return add(x=combined, y=count + flag)


@graph
def task_operand(value: int) -> int:
    """Use a task result as an inline operand without speculative execution."""
    return add(x=add(x=value, y=1) + 1, y=2)


@graph
def bitwise_ops(value: int) -> int:
    """Combine bitwise and, or, and xor eagerly."""
    return add(x=(value & 6) | (value ^ 1), y=0)


@graph
def shift_ops(value: int) -> int:
    """Shift a wire left and right, then combine the results."""
    return add(x=(value << 1) + (value >> 1), y=0)


@graph
def power_op(value: int) -> int:
    """Raise a wire to a nonnegative literal power."""
    return add(x=value**2, y=0)


@graph
def numeric_order(value: int) -> bool:
    """Compare an integer wire against a literal bound."""
    return consume_bool(flag=value > 0)


@graph
def float_order(value: float) -> bool:
    """Compare a float wire with mixed numeric literals."""
    return consume_bool(flag=value <= 1.5)


@graph
def numeric_equality(value: int) -> bool:
    """Test numeric equality across int and float literals."""
    return consume_bool(flag=value == 2)


@graph
def numeric_inequality(value: float) -> bool:
    """Test numeric inequality against a float literal."""
    return consume_bool(flag=value != 0.5)


@graph
def bool_equality(first: bool, second: bool) -> bool:
    """Test boolean equality inline."""
    return consume_bool(flag=first == second)


@graph
def string_equality(first: str, second: str) -> bool:
    """Test string equality inline."""
    return consume_bool(flag=first == second)


@graph
def is_none_check(value: int | None) -> bool:
    """Test a nullable wire against `None`."""
    return consume_bool(flag=value is None)


@graph
def is_not_none_check(value: int | None) -> bool:
    """Test a nullable wire for presence."""
    return consume_bool(flag=value is not None)


@graph
def branch_on_comparison(value: int) -> int:
    """Branch on an inline numeric comparison."""
    if value > 0:
        chosen = add(x=value, y=1)
    else:
        chosen = add(x=value, y=2)
    return chosen


@graph
def add_wire(value: int) -> int:
    """Add a literal to a graph input so checkpoints can hold the native result."""
    return add(x=value + 1, y=2)


@graph
def bool_bool_add(first: bool, second: bool) -> int:
    """Reject boolean with boolean addition."""
    return add(x=first + second, y=0)


@graph
def bool_float_add(flag: bool, value: float) -> float:
    """Reject boolean with float addition: only `bool + int` is supported."""
    return consume_float(value=flag + value)  # type: ignore[operator]


@graph
def bool_subtract(flag: bool, count: int) -> int:
    """Reject boolean operands outside `+`."""
    return add(x=flag - count, y=0)  # type: ignore[operator]


@graph
def str_int_add(label: str) -> int:
    """Reject string with integer addition."""
    return add(x=label + 1, y=0)  # type: ignore[operator]


@graph
def str_subtract(first: str, second: str) -> str:
    """Reject subtraction on strings."""
    return consume_str(label=first - second)  # type: ignore[operator]


@graph
def float_power(value: float) -> float:
    """Reject powers with float operands: powers are integer-only."""
    return consume_float(value=value**2)  # type: ignore[operator]


@graph
def float_bitwise(value: float) -> int:
    """Reject bitwise operators on floats."""
    return add(x=value & 1, y=0)  # type: ignore[operator]


@graph
def int_str_compare(value: int) -> bool:
    """Reject equality across numeric and string operands."""
    return consume_bool(flag=value == 'two')  # type: ignore[comparison-overlap]


@graph
def int_bool_compare(value: int, flag: bool) -> bool:
    """Reject equality across numeric and boolean operands."""
    return consume_bool(flag=value == flag)  # type: ignore[comparison-overlap]


@graph
def matrix_multiply(value: int) -> int:
    """Reject matrix multiplication without an inline contract."""
    return add(x=value @ 2, y=0)  # type: ignore[operator]


@graph
def chained_compare(value: int) -> bool:
    """Reject chained comparisons that would need deferred operands."""
    return consume_bool(flag=0 < value < 10)  # type: ignore[comparison-overlap]


@graph
def boolean_and(first: bool, second: bool) -> bool:
    """Reject short-circuit `and`: operands decide whether they run."""
    return consume_bool(flag=first and second)


@graph
def boolean_or(first: bool, second: bool) -> bool:
    """Reject short-circuit `or`: operands decide whether they run."""
    return consume_bool(flag=first or second)


@graph
def identity_member(value: int, other: int) -> bool:
    """Reject `is` against a non-`None` operand outside branch conditions."""
    return consume_bool(flag=value is other)
