###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Source programs for typed collection expressions."""

import builtins

from aiida import orm
from aiida.engine import graph, task
from tests.engine.processes.graphs.programs.inline_strings import flag_ready
from tests.engine.processes.graphs.programs.results import DivisionErrors
from tests.engine.processes.graphs.programs.tasks import add

absolute = abs


@graph
def aggregate(values: list[int], mapping: dict[str, int], text: str) -> int:
    """Compose slicing, indexing and registered builtins."""
    return add(x=sum(values[1:]) + absolute(mapping['x']), y=builtins.len(text[::2]))


@graph
def displays(value: int) -> int:
    """Infer display types once and use them in later expressions."""
    mapping = {'x': value + 1}
    values = [mapping['x'], 3]
    return add(x=sum(values), y=len(mapping))


@graph
def encoded(text: str, encoding: str) -> int:
    """Pass the bytes result directly to a registered integer member."""
    return add(x=int.from_bytes(bytes(text, encoding)), y=0)


@graph
def reverse(values: list[int]) -> int:
    """Keep a native collection live past one consumer dispatch."""
    reverse_order = values[::-1]
    prefix = add(x=reverse_order[0], y=0)
    return add(x=prefix, y=reverse_order[1])


@graph
def untyped(values: list) -> int:
    """An unparameterized collection does not declare member types."""
    return add(x=values[0], y=0)


@graph
def wrong_index(values: list[int], key: str) -> int:
    """Check list indices before execution."""
    return add(x=values[key], y=0)


@graph
def bad_builtin(value: str) -> int:
    """The abs overload only admits integers."""
    return add(x=abs(value), y=0)


@graph
def shadowed_len(values: list[int], len: int) -> int:
    """A wire binding shadows the builtin."""
    return add(x=len(values), y=0)


@graph
def mapped(values: list[int], factor: int) -> int:
    """Type the local element and a captured value using the same binder."""
    scaled = [value * factor for value in values if value > 0]
    return add(x=sum(scaled), y=len(scaled))


@graph
def rebuilt(mapping: dict[str, int]) -> int:
    """Rebuild a dict via the registered items snapshot."""
    items = mapping.items()
    scaled = {key.lower(): value * 2 for key, value in items if key.startswith('X')}
    return add(x=scaled['x'], y=len(scaled))


@graph
def scoped(values: list[int], value: int, flag: bool) -> int:
    """Check that a comprehension target does not shadow the region capture."""
    if flag:
        result = add(x=sum([value for value in values if value > 0]), y=value)
    else:
        result = add(x=0, y=0)
    return result


@graph
def ranged(size: int) -> int:
    """Map a pure range without workflow loops or child dispatch."""
    return add(x=sum([item * item for item in range(size)]), y=0)


@graph
def non_boolean_filter(values: list[int]) -> int:
    """Require a bool result from a comprehension filter."""
    return add(x=sum([item for item in values if item]), y=0)


@graph
def member_test(values: list[int], value: int) -> bool:
    """Use typed membership and boolean composition in one expression."""
    return flag_ready(flag=value in values and 0 not in values)


@graph
def wrong_member(values: list[int], value: str) -> bool:
    """Do not compare incompatible membership types."""
    return flag_ready(flag=value in values)


@graph
def scalar_node(value: orm.Int) -> int:
    """Project the value of a declared scalar node."""
    offset = 1
    return add(x=value.value, y=offset)


@graph
def enum_match(value: orm.EnumData) -> bool:
    """Compare a declared enum member as an inline task argument."""
    return flag_ready(flag=value is DivisionErrors.ZERO_DENOMINATOR)


@task
def produce(values: list[int]) -> list[int]:
    """Store a collection with its element contract."""
    return values


@graph
def subgraph_collection(values: list[int]) -> list[int]:
    """Pass the produced collection through a named graph boundary."""
    return produce(values=values)


@graph
def graph_collection(values: list[int]) -> int:
    """Index the result of a declared graph producing a collection."""
    source = subgraph_collection(values=values)
    return add(x=source[0], y=1)


@graph
def node_members(values: orm.DataList[orm.DataDict[orm.Int]]) -> orm.Int:
    """Read a nested node collection supplied at launch."""
    return add(x=values[0]['x'].value, y=0)


@task
def node_collection(value: orm.Int) -> orm.DataList[orm.Int]:
    """Declare a parameterized node collection output."""
    return orm.DataList([orm.Int(value.value)])


@graph
def node_output(value: orm.Int) -> orm.Int:
    """Index the parameterized output of a task."""
    return add(x=node_collection(value=value)[0].value, y=0)


@task
def string_collection() -> list[str]:
    """Produce string members for an incompatible branch."""
    return ['bad']


@task
def invalid_collection() -> list[int]:
    """Violate the declared member contract while returning the right outer type."""
    return ['bad']  # type: ignore[list-item]


@graph
def invalid_collection_output() -> int:
    """The producer must fail before an expression consumes its output."""
    return add(x=invalid_collection()[0], y=0)


@graph
def mismatched_branch(flag: bool, values: list[int]) -> int:
    """Both arms have the same outer node type, but different member types."""
    if flag:
        selected = produce(values=values)
    else:
        selected = string_collection()
    return add(x=selected[0], y=0)


@graph
def mismatched_implicit_else(flag: bool, values: list[int]) -> int:
    """The untaken arm keeps the actual type of the pre-branch binding."""
    if flag:
        values = string_collection()
    return add(x=len(values), y=0)


@graph
def mismatched_loop(flag: bool, value: str) -> int:
    """A never-entered loop would return the initial string as an integer."""
    while flag:
        value = add(x=1, y=0)
        flag = flag_ready(flag=False)
    return add(x=value, y=0)


@graph
def mismatched_loop_members(flag: bool, values: list[int]) -> int:
    """A carried collection must retain its member type after each iteration."""
    while flag:
        values = string_collection()
        flag = flag_ready(flag=False)
    return add(x=len(values), y=0)


@graph
def select_in_branch(flag: bool, values: orm.DataList[orm.Int], result: orm.Int) -> orm.Int:
    """Select the actual member, rather than forwarding the index node."""
    if flag:
        chosen = values[result]
    else:
        chosen = result
    return chosen
