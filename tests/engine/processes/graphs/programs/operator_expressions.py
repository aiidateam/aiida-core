###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Scalar operator and comparison declarations shared by the graph behavior suites.

Covers eager evaluation of ``+,-,*,//,%,/`` on finite numerics, ``+`` between strings,
``bool + int`` in either order (never ``bool + bool``), unary ``+,-`` on finite
``int``/``float``, integer-only ``**``, ``&``, ``|``, ``^``, ``<<``, ``>>``, numeric
ordering and equality, boolean equality, string equality, and ``is``/``is not``
against ``None``. Every graph feeds its expression result into a task so the graph
returns a stored node; expression results never cross the boundary directly. The
remaining declarations use operators outside that set; they run as ordinary Python
inside a block, so valid operations return their Python value and invalid operand
types raise Python's own `TypeError` at runtime.
"""

from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.tasks import add


@task
def consume_int(value: int) -> int:
    """Store an integer expression's result."""
    return value


@task
def consume_float(value: float) -> float:
    """Store a floating-point expression's result."""
    return value


@task
def consume_bool(flag: bool) -> bool:
    """Store a boolean expression's result."""
    return flag


@task
def consume_str(label: str) -> str:
    """Store a string expression's result."""
    return label


@task
def is_ready(label: str) -> bool:
    """Decide whether a label already reads as ready."""
    return label == 'ready'


@task
def flag_ready(flag: bool) -> bool:
    """Store the result of a boolean expression."""
    return flag


@graph
def unary_signs(value: int) -> int:
    """Apply unary signs to a wire before wiring into a task."""
    result = add(x=-value, y=+value)
    return result


@graph
def unary_float(value: float) -> float:
    """Apply a unary sign to a float wire."""
    result = consume_float(value=-value)
    return result


@graph
def add_sub_mul(value: int) -> int:
    """Combine addition, subtraction, and multiplication eagerly."""
    result = add(x=value + 1 - 2, y=value * 3)
    return result


@graph
def floor_mod(value: int) -> int:
    """Compute floor division and modulo eagerly."""
    result = add(x=value // 3, y=value % 3)
    return result


@graph
def true_divide(value: int) -> float:
    """Divide integers; the result is always a float."""
    result = consume_float(value=value / 2)
    return result


@graph
def string_concat(first: str, second: str) -> str:
    """Concatenate two strings."""
    result = consume_str(label=first + second)
    return result


@graph
def bool_int_add(flag: bool, count: int) -> int:
    """Add a boolean flag and an integer in both orders."""
    combined: int = flag + count
    result = add(x=combined, y=count + flag)
    return result


@graph
def task_operand(value: int) -> int:
    """Use a task result as an operand without speculative execution."""
    first = add(x=value, y=1)
    combined: int = first + 1
    result = add(x=combined, y=2)
    return result


@graph
def bitwise_ops(value: int) -> int:
    """Combine bitwise and, or, and xor eagerly."""
    result = add(x=(value & 6) | (value ^ 1), y=0)
    return result


@graph
def shift_ops(value: int) -> int:
    """Shift a wire left and right, then combine the results."""
    result = add(x=(value << 1) + (value >> 1), y=0)
    return result


@graph
def power_op(value: int) -> int:
    """Raise a wire to a nonnegative literal power."""
    result = add(x=value**2, y=0)
    return result


@graph
def numeric_order(value: int) -> bool:
    """Compare an integer wire against a literal bound."""
    result = consume_bool(flag=value > 0)
    return result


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
    """Compare two booleans for equality."""
    result = consume_bool(flag=first == second)
    return result


@graph
def string_equality(first: str, second: str) -> bool:
    """Compare two strings for equality."""
    result = consume_bool(flag=first == second)
    return result


@graph
def is_none_check(value: int | None) -> bool:
    """Test a nullable wire against `None`."""
    result = consume_bool(flag=value is None)
    return result


@graph
def is_not_none_check(value: int | None) -> bool:
    """Test a nullable wire for presence."""
    result = consume_bool(flag=value is not None)
    return result


@graph
def branch_on_comparison(value: int) -> int:
    """Branch on a numeric comparison."""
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
    """Add two booleans natively; Python promotes them to `int`."""
    result = add(x=first + second, y=0)
    return result


@graph
def bool_float_add(flag: bool, value: float) -> float:
    """Add a boolean and a float natively."""
    result = consume_float(value=flag + value)
    return result


@graph
def bool_subtract(flag: bool, count: int) -> int:
    """Subtract from a boolean natively."""
    result = add(x=flag - count, y=0)
    return result


@graph
def str_int_add(label: str) -> int:
    """Add an integer to a string; Python raises `TypeError` at runtime."""
    result = add(x=label + 1, y=0)  # type: ignore[operator]
    return result


@graph
def str_subtract(first: str, second: str) -> str:
    """Subtract strings; Python raises `TypeError` at runtime."""
    result = consume_str(label=first - second)  # type: ignore[operator]
    return result


@graph
def float_power(value: float) -> float:
    """Raise a float to an integer power natively."""
    result = consume_float(value=value**2)
    return result


@graph
def float_bitwise(value: float) -> int:
    """Apply a bitwise operator to a float; Python raises `TypeError` at runtime."""
    result = add(x=value & 1, y=0)  # type: ignore[operator]
    return result


@graph
def int_str_compare(value: int) -> bool:
    """Compare a number with a string natively."""
    result = consume_bool(flag=value == 'two')
    return result


@graph
def int_bool_compare(value: int, flag: bool) -> bool:
    """Compare a number with a boolean natively."""
    result = consume_bool(flag=value == flag)
    return result


@graph
def matrix_multiply(value: int) -> int:
    """Apply matrix multiplication to an integer; Python raises `TypeError` at runtime."""
    result = add(x=value @ 2, y=0)  # type: ignore[operator]
    return result


@graph
def chained_compare(value: int) -> bool:
    """Evaluate a chained comparison natively."""
    result = consume_bool(flag=0 < value < 10)
    return result


@graph
def boolean_and(first: bool, second: bool) -> bool:
    """Evaluate short-circuit `and` natively."""
    result = consume_bool(flag=first and second)
    return result


@graph
def boolean_or(first: bool, second: bool) -> bool:
    """Evaluate short-circuit `or` natively."""
    result = consume_bool(flag=first or second)
    return result


@graph
def identity_member(value: int, other: int) -> bool:
    """Evaluate `is` between two values natively."""
    result = consume_bool(flag=value is other)
    return result
