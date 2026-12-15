###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Expressions declarations shared by the graph behavior suites."""

from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.tasks import add, generic_add


@graph
def arithmetic_expression(value: int) -> int:
    """Compute a task argument with an expression."""
    argument: int = value + 1
    result = add(x=argument, y=2)
    return result


@graph
def mixed_expression(value: int) -> int:
    """Compose nested Python operations with declared task calls in both directions."""
    inner = add(x=value, y=2)
    computed: int = 1 + 3 * inner
    tail = add(x=1, y=2)
    result = add(x=computed - 2, y=tail)
    return result


@graph
def repeated_expression_input(value: int) -> int:
    """Read the same graph input on either side of a nested task call."""
    return add(x=value + add(x=value, y=1) * value, y=0)


@graph
def generic_expression(value: int) -> int:
    """Solve the generic return type from an argument containing a placement."""
    inner = add(x=value, y=2)
    argument: int = 1 + inner
    result = generic_add(a=argument, b=2)
    return result


@graph
def member_expression(value: int) -> int:
    """Keep arithmetic and nested member calls around a task in one expression step."""
    inner = add(x=value, y=1)
    counted: int = (inner + 1).bit_count().bit_length()
    width: int = value.bit_count()
    result = add(x=counted, y=width)
    return result


@graph
def encode_integer(value: int) -> int:
    """Use positional and keyword arguments in a member call."""
    encoded: bytes = value.to_bytes(2, byteorder='little', signed=True)
    size: int = len(encoded)
    result = add(x=size, y=0)
    return result


@graph
def integer_properties(value: int) -> int:
    """Read scalar properties on an integer wire, a call result and a literal."""
    real: int = value.real
    inner = add(x=value, y=1)
    conjugated: int = inner.conjugate().numerator
    offset: int = (0).imag + value.denominator
    result = add(x=real + conjugated, y=offset)
    return result


@graph
def integer_ratio(value: int) -> int:
    """Compute a native tuple without returning it as a graph output."""
    _ratio = value.as_integer_ratio()
    return value


@graph
def integer_from_bytes(value: int) -> int:
    """Round-trip bytes inside a block, passing only integers to the task."""
    encoded = value.to_bytes(1, byteorder='little')
    converted: int = int.from_bytes(encoded)
    result = add(x=converted, y=int.from_bytes([2]))
    return result


@graph
def integer_is_integer(value: int) -> int:
    """Use the integer predicate when Python provides it."""
    _predicate = value.is_integer()
    return value


@graph
def plain_output(value: int) -> int:
    """Reject a graph output that would require a new provenance node."""
    return value + 1


@graph
def ordered_operand(value: int, divisor: int) -> int:
    """Divide before dispatching the nested call, in Python evaluation order."""
    quotient: int = value // divisor
    inner = add(x=value, y=1)
    result = add(x=quotient + inner, y=0)
    return result


@graph
def ordered_argument(value: int, divisor: int) -> int:
    """Dispatch the nested call for the second argument after dividing."""
    quotient: int = value // divisor
    inner = add(x=value, y=1)
    result = add(x=quotient, y=inner)
    return result


@graph
def two_dispatch_boundaries(value: int, divisor: int) -> int:
    """Multiply two dispatched results after dividing, in evaluation order."""
    quotient: int = value // divisor
    first = add(x=value, y=1)
    second = add(x=value, y=2)
    combined: int = quotient + first
    scaled: int = combined * second
    result = add(x=scaled, y=0)
    return result


@graph
def waiting_operand(value: int, divisor: int) -> int:
    """Divide a dispatched result before adding the second dispatch."""
    first = add(x=value, y=0)
    quotient: int = first // divisor
    second = add(x=value, y=1)
    result = add(x=quotient + second, y=0)
    return result


@graph
def ordered_conditional(value: int, divisor: int, flag: bool) -> int:
    """Skip the division when the flag selects the literal arm."""
    guarded: int = value // divisor if flag else 0
    inner = add(x=value, y=1)
    result = add(x=guarded + inner, y=0)
    return result


@graph
def independent_nested_calls(value: int) -> int:
    """Dispatch two sibling calls before combining their results."""
    first = add(x=value, y=1)
    second = add(x=value, y=2)
    combined: int = first + second
    result = add(x=combined, y=0)
    return result


@task
def expression_2(value: int) -> int:
    return value


@graph
def expression_name_collision(value: int) -> int:
    """Keep a block local beside a task whose name shares the value."""
    previous: int = value + 1
    other = expression_2(value=value)
    result = add(x=previous + other, y=0)
    return result


@graph
def reversed_keywords(value: int, zero: int, values: list[int]) -> int:
    encoded = value.to_bytes(signed=value // zero == 0, byteorder='little', length=values[9])
    return add(x=int.from_bytes(encoded), y=0)


@graph
def unsupported_member(value: int) -> int:
    """Call a dunder method that A did not register; it runs natively."""
    result = add(x=value.__int__(), y=0)
    return result
