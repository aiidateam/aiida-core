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
import typing as t

from aiida import orm
from aiida.engine import Forward, graph, task
from tests.engine.processes.graphs.programs.parity_results import DivisionErrors
from tests.engine.processes.graphs.programs.string_expressions import flag_ready
from tests.engine.processes.graphs.programs.tasks import add

absolute = abs


@graph
def aggregate(values: list[int], mapping: dict[str, int], text: str) -> int:
    """Compose slicing, indexing and registered builtins."""
    return add(x=sum(values[1:]) + absolute(mapping['x']), y=builtins.len(text[::2]))


@graph
def displays(value: int) -> int:
    """Infer display types once and use them in later expressions."""
    mapping: dict[str, int] = {'x': value + 1}
    values: list[int] = [mapping['x'], 3]
    result = add(x=sum(values), y=len(mapping))
    return result


@graph
def encoded(text: str, encoding: str) -> int:
    """Pass the bytes result directly to a registered integer member."""
    result = add(x=int.from_bytes(bytes(text, encoding)), y=0)
    return result


@graph
def reverse(values: list[int]) -> int:
    """Keep a native collection live past one consumer dispatch."""
    reverse_order = values[::-1]
    prefix = add(x=reverse_order[0], y=0)
    return add(x=prefix, y=reverse_order[1])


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
    result = add(x=sum([item * item for item in range(size)]), y=0)
    return result


@graph
def member_test(values: list[int], value: int) -> bool:
    """Use typed membership and boolean composition in one expression."""
    return flag_ready(flag=value in values and 0 not in values)


@graph
def scalar_node(value: orm.Int) -> int:
    """Project the value of a declared scalar node."""
    offset = 1
    return add(x=value.value, y=offset)


@graph
def enum_match(value: orm.EnumData) -> bool:
    """Compare a declared enum member as a task argument."""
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
def nested_members(values: list[dict[str, int]]) -> int:
    """Read a nested collection supplied at launch."""
    return add(x=values[0]['x'], y=0)


@task
def string_collection() -> list[str]:
    """Produce string members for a branch whose other path supplies integers."""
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
def select_in_branch(flag: bool, values: list[int], result: int) -> int:
    """Select the actual member, rather than forwarding its index."""
    if flag:
        chosen = add(x=values[result], y=0)
    else:
        chosen = add(x=result, y=0)
    return chosen


@graph
def untyped(values: list) -> int:
    """Read an unparameterized collection natively."""
    result = add(x=values[0], y=0)
    return result


@graph
def non_boolean_filter(values: list[int]) -> int:
    """Filter a comprehension by integer truthiness natively."""
    result = add(x=sum([item for item in values if item]), y=0)
    return result


@graph
def wrong_member(values: list[int], value: str) -> bool:
    """Test membership of a string in an integer list natively."""
    result = flag_ready(flag=value in values)
    return result


@graph
def mapping_keys(mapping: dict[str, int]) -> int:
    """Count mapping keys natively."""
    result = add(x=len(mapping.keys()), y=0)
    return result


@graph
def mapping_values(mapping: dict[str, int]) -> int:
    """Sum mapping values natively."""
    result = add(x=sum(mapping.values()), y=0)
    return result


@task
def total(values: list[int]) -> int:
    """Sum a collection of integers."""
    return sum(values)


@task
def lookup(values: dict[str, int]) -> int:
    """Read the `x` entry of a mapping."""
    return values['x']


@graph
def forwarded(bundle: t.Annotated[t.Any, Forward(total)]) -> int:
    """Forward a collection input into a task."""
    return total(**bundle)


@graph
def direct(value: int) -> int:
    """Bind a computed dict directly to a mapping port."""
    return lookup(values={'x': value + 1})


@graph
def bind_mapping_item(mapping: dict[str, int]) -> int:
    """Bind each mapping item to one name in a comprehension."""
    result = total(values=[item[1] for item in mapping.items()])
    return result


@graph
def unpack_nested_item(mapping: dict[str, list[int]]) -> int:
    """Unpack a nested item target in a comprehension."""
    result = total(values=[value for _key, (value,) in mapping.items()])
    return result


@graph
def unpack_starred_item(mapping: dict[str, int]) -> int:
    """Unpack a starred item target in a comprehension."""
    result = total(values=[values[0] for _key, *values in mapping.items()])
    return result


@graph
def unpack_list_target(mapping: dict[str, int]) -> int:
    """Unpack mapping items through a flat list target."""
    return total(values=[value for [_key, value] in mapping.items()])
