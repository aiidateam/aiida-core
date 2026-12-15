###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Deliberately ill-typed graph declarations, built only through the `isolated_graph` fixture.

The block compiler type-checks the whole file that declares a graph, so these declarations
live apart from the valid programs; each test copies one into its own temporary module.
"""

from aiida.engine import graph
from tests.engine.processes.graphs.programs.boolean_expressions import consume_logic, consume_number
from tests.engine.processes.graphs.programs.collection_expressions import produce, string_collection, total
from tests.engine.processes.graphs.programs.string_expressions import flag_ready, is_ready, read_label
from tests.engine.processes.graphs.programs.tasks import add

# boolean expressions


@graph
def ternary_mismatch(flag: bool, count: int, label: str) -> int:
    """Pass ternary arms without a common type to an integer port."""
    result = consume_number(value=count if flag else label)
    return result


@graph
def nonbool_and(flag: bool, value: int) -> bool:
    """Pass an `and` with an integer side to a boolean port."""
    result = consume_logic(value=flag and value)
    return result


@graph
def chained_mismatch(value: int) -> bool:
    """Chain a comparison mixing numeric and string bounds."""
    result = consume_logic(value=0 < value < 'ten')
    return result


# string expressions


@graph
def lower_with_argument() -> bool:
    """Pass an argument to the nullary `lower` member."""
    label = read_label()
    result = is_ready(label=label.lower('x'))
    return result


@graph
def startswith_missing_prefix() -> bool:
    """Call `startswith` without its required prefix."""
    label = read_label()
    result = flag_ready(flag=label.startswith())
    return result


@graph
def startswith_keyword_prefix() -> bool:
    """Pass the positional-only `prefix` by keyword."""
    label = read_label()
    result = flag_ready(flag=label.startswith(prefix='Re'))
    return result


@graph
def startswith_wrong_prefix_type(value: int) -> bool:
    """Pass an integer `prefix`."""
    label = read_label()
    result = flag_ready(flag=label.startswith(value))
    return result


# expressions


@graph
def invalid_property_receiver(value: str) -> int:
    """Reject integer properties on a non-integer wire."""
    result = add(x=value.real, y=0)
    return result


@graph
def invalid_class_member() -> int:
    """Require an instance for an instance-only method."""
    result = add(x=int.bit_length(), y=0)
    return result


@graph
def invalid_from_bytes_argument(value: str) -> int:
    """Do not let the class method dispatch through arbitrary byte protocols."""
    result = add(x=int.from_bytes(value), y=0)
    return result


@graph
def invalid_member_arguments(value: int) -> int:
    """Reject extra arguments before running the graph."""
    result = add(x=value.bit_count(1), y=0)
    return result


@graph
def invalid_member_argument_type(value: int, length: str) -> int:
    """Reject a member argument that has the wrong declared type."""
    _encoded = value.to_bytes(length)
    return value


@graph
def invalid_operand(value: str) -> int:
    """Reject unsupported operands during lowering, not after dispatch."""
    result = add(x=value + 1, y=2)
    return result


@graph
def fstring_argument(value: int) -> int:
    """Format a string in a graph expression."""
    result = add(x=value, y=f'{value}')
    return result


@graph
def nonfinite_literal(value: int) -> int:
    """Numeric literals in graph expressions must be finite; compute non-finite values in tasks instead."""
    result = add(x=1e999, y=value)
    return result


@graph
def expression_result_attribute(value: int) -> int:
    result = add(x=(value + 1).result, y=0)
    return result


# collection expressions


@graph
def wrong_index(values: list[int], key: str) -> int:
    """Check list indices before execution."""
    result = add(x=values[key], y=0)
    return result


@graph
def bad_builtin(value: str) -> int:
    """The abs overload only admits integers."""
    result = add(x=abs(value), y=0)
    return result


@graph
def shadowed_len(values: list[int], len: int) -> int:
    """A wire binding shadows the builtin."""
    result = add(x=len(values), y=0)
    return result


@graph
def mismatched_branch(flag: bool, values: list[int]) -> int:
    """Both arms have the same outer node type, but different member types."""
    if flag:
        selected = produce(values=values)
    else:
        selected = string_collection()
    result = add(x=selected[0], y=0)
    return result


@graph
def join_collection_implicit_else(flag: bool, values: list[int]) -> int:
    """The untaken arm keeps the actual type of the pre-branch binding."""
    if flag:
        values = string_collection()
    result = add(x=len(values), y=0)
    return result


@graph
def mismatched_loop(flag: bool, value: str) -> int:
    """A never-entered loop would return the initial string as an integer."""
    while flag:
        value = add(x=1, y=0)
        flag = flag_ready(flag=False)
    result = add(x=value, y=0)
    return result


@graph
def mismatched_loop_members(flag: bool, values: list[int]) -> int:
    """An expression must accept collection members from the previous iteration."""
    while flag:
        flag = flag_ready(flag=values[0] + 1 > 0)
        values = string_collection()
    result = add(x=len(values), y=0)
    return result


# calls


@graph
def list_argument(value: int) -> int:
    """Try passing a collection to a scalar input."""
    result = add(x=[1, 2], y=value)
    return result


@graph
def wrong_collection_member(text: str) -> int:
    """Pass a list of strings to an integer collection port."""
    result = total(values=[text])
    return result


@graph
def unpack_scalar() -> int:
    """Unpack integers from a range."""
    result = total(values=[item for (item,) in range(2)])
    return result
