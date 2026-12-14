###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Expressions declarations shared by the graph behavior suites."""

from aiida.engine.processes.graphs.lowering import graph, task
from aiida.orm import SinglefileData, StructureData
from tests.engine.processes.graphs.programs.string_expressions import echo_text
from tests.engine.processes.graphs.programs.tasks import add, generic_add


@graph
def arithmetic_expression(value: int = 4) -> int:
    """Compute a task argument with an expression."""
    return add(x=value + 1, y=2)


@graph
def mixed_expression(value: int) -> int:
    """Compose nested Python operations with declared task calls in both directions."""
    computed = 1 + 3 * add(x=value, y=2)
    return add(x=computed - 2, y=add(x=1, y=2))


@graph
def repeated_expression_input(value: int) -> int:
    """Read the same graph input on either side of a nested task call."""
    return add(x=value + add(x=value, y=1) * value, y=0)


@graph
def generic_expression(value: int) -> int:
    """Solve the generic return type from an argument containing a placement."""
    return generic_add(a=1 + add(x=value, y=2), b=2)


@graph
def member_expression(value: int) -> int:
    """Keep arithmetic and nested member calls around a task in one expression step."""
    return add(x=(add(x=value, y=1) + 1).bit_count().bit_length(), y=value.bit_count())


@graph
def encode_integer(value: int) -> int:
    """Use positional and keyword arguments in a member call."""
    _encoded = value.to_bytes(2, byteorder='little', signed=True)
    return value


@graph
def integer_properties(value: int) -> int:
    """Read scalar properties on an integer wire, a call result and a literal."""
    return add(x=value.real + add(x=value, y=1).conjugate().numerator, y=(0).imag + value.denominator)


@graph
def structure_cell_component(structure: StructureData) -> float:
    """Use the nested collection type declared by the cell getter."""
    return generic_add(a=structure.cell[0][0], b=0.0)


@graph
def singlefile_name(file: SinglefileData) -> str:
    """Combine a subclass property and an inherited property in one expression."""
    return echo_text(text=f'{file.label}:{file.filename}')


@graph
def untyped_data_property(structure: StructureData) -> float:
    _sites = structure.sites
    return generic_add(a=1.0, b=0.0)


@graph
def data_method_as_attribute(structure: StructureData) -> float:
    _method = structure.get_cell_volume
    return generic_add(a=1.0, b=0.0)


@graph
def nullable_data_property(structure: StructureData | None) -> float:
    _cell = structure.cell
    return generic_add(a=1.0, b=0.0)


@graph
def integer_ratio(value: int) -> int:
    """Compute a native tuple without returning it as a graph output."""
    _ratio = value.as_integer_ratio()
    return value


@graph
def integer_from_bytes(value: int) -> int:
    """Recapture bytes from another expression step and use a byte literal."""
    encoded = value.to_bytes()
    return add(x=int.from_bytes(encoded), y=int.from_bytes([2]))


@graph
def integer_is_integer(value: int) -> int:
    """Use the integer predicate when Python provides it."""
    _predicate = value.is_integer()
    return value


@graph
def unsupported_member(value: int) -> int:
    """Reject methods absent from the member registry."""
    return add(x=value.__int__(), y=0)


@graph
def invalid_property_receiver(value: str) -> int:
    """Reject integer properties on a non-integer wire."""
    return add(x=value.real, y=0)


@graph
def invalid_class_member() -> int:
    """Require an instance for an instance-only method."""
    return add(x=int.bit_length(), y=0)


@graph
def invalid_from_bytes_argument(value: str) -> int:
    """Do not let the class method dispatch through arbitrary byte protocols."""
    return add(x=int.from_bytes(value), y=0)


@graph
def invalid_member_arguments(value: int) -> int:
    """Reject extra arguments before running the graph."""
    return add(x=value.bit_count(1), y=0)


@graph
def invalid_member_argument_type(value: int, length: str) -> int:
    """Reject a member argument that has the wrong declared type."""
    _encoded = value.to_bytes(length)
    return value


@graph
def plain_output(value: int) -> int:
    """Reject a graph output that would require a new provenance node."""
    return value + 1


@graph
def invalid_operand(value: str) -> int:
    """Reject unsupported operands during lowering, not after dispatch."""
    return add(x=value + 1, y=2)


# rejected at lowering: formatting has no expression operation yet.
@graph
def fstring_argument(value: int) -> int:
    """Format a string in a graph expression."""
    return add(x=value, y=f'{value}')


# rejected at lowering: literals must be finite JSON.
@graph
def nonfinite_literal(value: int) -> int:
    """Numeric literals in graph expressions must be finite; compute non-finite values in tasks instead."""
    return add(x=1e999, y=value)


@graph
def ordered_operand(value: int, divisor: int) -> int:
    return add(x=(value // divisor) + add(x=value, y=1), y=0)


@graph
def ordered_argument(value: int, divisor: int) -> int:
    return add(x=value // divisor, y=add(x=value, y=1))


@graph
def two_dispatch_boundaries(value: int, divisor: int) -> int:
    return add(x=((value // divisor) + add(x=value, y=1)) * add(x=value, y=2), y=0)


@graph
def waiting_operand(value: int, divisor: int) -> int:
    return add(x=(add(x=value, y=0) // divisor) + add(x=value, y=1), y=0)


@graph
def ordered_conditional(value: int, divisor: int, flag: bool) -> int:
    return add(x=(value // divisor if flag else 0) + add(x=value, y=1), y=0)


@graph
def independent_nested_calls(value: int) -> int:
    return add(x=add(x=value, y=1) + add(x=value, y=2), y=0)


@graph
def expression_result_attribute(value: int) -> int:
    return add(x=(value + 1).result, y=0)


@task
def expression_2(value: int) -> int:
    return value


@graph
def expression_name_collision(value: int) -> int:
    previous = value + 1
    return add(x=previous + expression_2(value=value), y=0)


@graph
def reversed_keywords(value: int, zero: int, values: list[int]) -> int:
    encoded = value.to_bytes(signed=value // zero == 0, byteorder='little', length=values[9])
    return add(x=int.from_bytes(encoded), y=0)
