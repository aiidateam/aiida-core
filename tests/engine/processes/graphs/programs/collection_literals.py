###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Collection literal declarations shared by the inline collection suite.

Typed nonempty list/dict literals run inside collection expressions
(indexing, slicing, `len`, `sum`, and comprehension sources) without a
graph input. Graphs never return computed values directly: only task
outputs carry provenance.
"""

from aiida.engine.processes.graphs.lowering import graph, task


@task
def echo_int(value: int) -> int:
    """Return one integer, recording the literal selection as task provenance."""
    return value


@task
def echo_str(value: str) -> str:
    """Return one string, recording the literal selection as task provenance."""
    return value


@task
def echo_float(value: float) -> float:
    """Return one float, recording the literal aggregation as task provenance."""
    return value


@task
def sum_list(values: list[int]) -> int:
    """Sum a sliced or mapped list, recording the collection as task provenance."""
    assert type(values) is list
    return sum(values)


@task
def sum_mapping(values: dict[str, int]) -> int:
    """Sum a rebuilt mapping, recording the rebuild as task provenance."""
    assert type(values) is dict
    return sum(values.values())


@graph
def literal_index() -> int:
    """Index a literal list inline."""
    return echo_int(value=[3, 4, 5][1])


@graph
def literal_index_negative() -> int:
    """Index a literal list inline with a negative position."""
    return echo_int(value=[1, 2, 9][-1])


@graph
def literal_index_by_wire(pos: int) -> int:
    """Index a literal list inline through a runtime `int` wire."""
    return echo_int(value=[10, 20, 30][pos])


@graph
def literal_dict_index() -> int:
    """Index a literal mapping inline."""
    return echo_int(value={'one': 1, 'two': 2}['two'])


@graph
def literal_dict_index_by_wire(key: str) -> int:
    """Index a literal mapping inline through a runtime `str` wire."""
    return echo_int(value={'one': 1, 'two': 2}[key])


@graph
def literal_str_index() -> str:
    """Index a literal string list inline."""
    return echo_str(value=['red', 'green'][0])


@graph
def literal_slice() -> int:
    """Slice a literal list inline, keeping its member type."""
    return sum_list(values=[1, 2, 3, 4][1:3])


@graph
def literal_len_list() -> int:
    """Count a literal list inline."""
    return echo_int(value=len([1, 2, 3]))


@graph
def literal_len_dict() -> int:
    """Count a literal mapping inline."""
    return echo_int(value=len({'a': 1, 'b': 2}))


@graph
def literal_sum() -> int:
    """Sum a literal list inline."""
    return echo_int(value=sum([1, 2, 3]))


@graph
def literal_sum_start() -> int:
    """Sum a literal list inline from an explicit start."""
    return echo_int(value=sum([1, 2], 10))


@graph
def literal_sum_float() -> float:
    """Sum a literal float list inline."""
    return echo_float(value=sum([1.5, 2.5]))


@graph
def literal_comprehension() -> int:
    """Map over a literal list inline."""
    return sum_list(values=[x * 2 for x in [1, 2, 3]])


@graph
def literal_dictcomp() -> int:
    """Rebuild a literal mapping inline."""
    return sum_mapping(values={key: value * 2 for key, value in {'a': 1, 'b': 2}.items()})


# Rejected at build time: the message after the colon is matched by the suite.


@graph
def reject_empty() -> int:
    """Collection literals carry their member type, so they cannot be empty."""
    return echo_int(value=len([]))  # type: ignore[arg-type]


@graph
def reject_mixed() -> int:
    """Collection literals hold one scalar type."""
    return echo_int(value=[1, 'a'][0])  # type: ignore[list-item]


@graph
def reject_nested() -> int:
    """Collection literals hold `int`, `float`, `str`, or `bool` constants."""
    return echo_int(value=[[1], [2]][0])  # type: ignore[list-item]


@graph
def reject_unpack(values: list[int]) -> int:
    """Collection literals list every element, so they take no unpacking."""
    return echo_int(value=[*values][0])  # noqa: RUF015 - single-element slice is rejected


@graph
def reject_dict_mixed() -> int:
    """Collection literals hold one scalar type."""
    return echo_int(value={'a': 1, 'b': 'x'}['a'])


@graph
def reject_dict_key() -> int:
    """Mapping literals key on `str` constants."""
    return echo_int(value={1: 2}[1])  # type: ignore[dict-item]


@graph
def reject_dict_index_mismatch() -> int:
    """Indexing a list reads `list` collections, not `dict`."""
    return echo_int(value={'a': 1}[0])


@graph
def reject_list_index_mismatch() -> int:
    """Indexing a dict reads `dict` collections, not `list`."""
    return echo_int(value=[1, 2]['a'])  # noqa: RUF016 - list indexed by `str` is rejected


@graph
def reject_sum_str() -> int:
    """`sum()` aggregates `int` or `float` lists."""
    return echo_int(value=sum(['a', 'b']))  # type: ignore[arg-type]


@graph
def reject_comprehension_str() -> int:
    """Comprehensions map numbers, not `str`."""
    return sum_list(values=[x for x in ['a', 'b']])  # noqa: C416 - string comprehension is rejected


@graph
def reject_bare_literal() -> int:
    """Collections enter as declared inputs."""
    return echo_int(value=[1, 2])  # type: ignore[arg-type]
