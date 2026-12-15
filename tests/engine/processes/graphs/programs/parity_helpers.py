###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Helper task declarations and the graphs that call them."""

import typing as t

from aiida import orm
from aiida.engine import dataflow, graph, task
from tests.engine.processes.graphs.programs.tasks import add, is_positive


@task(helper=True)
def double(value: int) -> int:
    """Return twice the value."""
    return 2 * value


@task(helper=True)
def halve(value: int) -> int:
    """Return half the value, rounded down."""
    return value // 2


@task(helper=True)
def is_even(value: int) -> bool:
    """Return whether the value is even."""
    return value % 2 == 0


@task
def double_task(value: int) -> int:
    """Return twice the value, as a function task."""
    return 2 * value


@graph
def doubled(value: int) -> int:
    """Pass the result of two chained helpers to a task."""
    first: int = double(value=value)
    second: int = double(value=first)
    result = add(x=second, y=1)
    return result


@graph
def doubled_by_tasks(value: int) -> int:
    """Chain function tasks in place of the helpers of `doubled`."""
    first = double_task(value=value)
    second = double_task(value=first)
    result = add(x=second, y=1)
    return result


@graph
def doubled_after_task(value: int) -> int:
    """Call a helper between two function tasks."""
    first = add(x=value, y=1)
    second: int = double(value=first)
    result = add(x=second, y=1)
    return result


@graph
def halving(value: int, condition: bool) -> int:
    """Halve the value in a loop body until it reaches zero; a task stores each half as carried state."""
    while condition:
        value = add(x=halve(value=value), y=0)
        condition = is_positive(value=value)
    return value


@graph
def branch_on_helper(value: int) -> int:
    """Select a branch arm on a helper result."""
    if is_even(value=value):
        result = add(x=value, y=1)
    else:
        result = add(x=value, y=10)
    return result


@graph
def returns_helper_result(value: int) -> int:
    """Return a helper result as a graph output."""
    result: int = double(value=value)
    return result


@graph
def sequential_helpers(value: int) -> int:
    """Call a helper outside `dataflow()`."""
    first: int = double(value=value)
    result = add(x=first, y=value)
    return result


@graph
def parallel_helpers(value: int) -> int:
    """Call a helper inside `dataflow()`."""
    with dataflow():
        first: int = double(value=value)
        second = add(x=value, y=1)
    result = add(x=first, y=second)
    return result


@graph
def branch_on_number(value: int) -> int:
    """Select a branch arm on a helper result that is a number."""
    if double(value=value):
        result = add(x=value, y=1)
    else:
        result = add(x=value, y=10)
    return result


@task(helper=True)
def collection_value(value: int) -> list[int] | dict[str, list[int]] | int:
    """Return each supported plain collection alternative."""
    if value == 0:
        return [2, 3]
    if value == 1:
        return {'values': [2, 3]}
    return 5


@task
def total(value: list[int] | dict[str, list[int]] | int) -> int:
    """Consume a plain collection union."""
    if isinstance(value, list):
        result = sum(value)
        return result
    if isinstance(value, dict):
        result_2 = sum(value['values'])
        return result_2
    return value


@graph
def collection_checkpoint(value: int) -> int:
    """Keep a plain helper collection across the checkpoint after a function task."""
    collection: list[int] | dict[str, list[int]] | int = collection_value(value=value)
    first = add(x=1, y=1)
    collection_total = total(value=collection)
    result = add(x=collection_total, y=first)
    return result


@task(helper=True)
def hidden_node(value: int) -> t.Any:
    """Hide a node at different depths of untyped collections."""
    if value < 4:
        node = orm.Int(1)
        return (node, [node], {'nested': [node]}, (0, {'nested': node}))[value]
    if value == 7:
        cyclic: list[t.Any] = []
        cyclic.append(cyclic)
        cyclic.append(orm.Int(1))
        return cyclic
    # Numeric Data subclasses are unhashable, but ordinary Data can be a set member or mapping key.
    hashable_node = orm.Data()
    return ({hashable_node}, frozenset({hashable_node}), {hashable_node: 1})[value - 4]


@task(helper=True)
def hidden_node_list(value: int) -> list:  # pyright: ignore[reportMissingTypeArgument] - deliberately bare
    return [{'nested': orm.Int(value)}]


@task(helper=True)
def hidden_node_dict(value: int) -> dict:  # pyright: ignore[reportMissingTypeArgument] - deliberately bare
    return {'nested': [orm.Int(value)]}


@task
def ignore(value: t.Any) -> int:
    return 0


@graph
def consumes_hidden_node(value: int) -> int:
    result = ignore(value=hidden_node(value=value))
    return result


@graph
def consumes_hidden_node_list(value: int) -> int:
    result = ignore(value=hidden_node_list(value=value))
    return result


@graph
def consumes_hidden_node_dict(value: int) -> int:
    result = ignore(value=hidden_node_dict(value=value))
    return result


Number = t.TypeVar('Number', int, float)


@task(helper=True)
def identity(value: Number) -> Number:
    return value


@task(helper=True)
def choose(first: Number, second: Number) -> Number:
    return first


@task
def number(value: int | float) -> int | float:
    return value


@graph
def narrowed_identity(value: int) -> int:
    result = add(x=identity(value=value), y=1)
    return result


Plain = t.TypeVar('Plain')


@task(helper=True)
def unbounded_identity(value: Plain) -> Plain:
    return value


@graph
def narrowed_unbounded_identity(value: int) -> int:
    result = add(x=unbounded_identity(value=value), y=1)
    return result


@graph
def node_typed_unbounded_identity(value: orm.Int) -> int:
    result = add(x=unbounded_identity(value=value), y=1)
    return result


@graph
def node_typed_constrained_identity(value: orm.Int) -> int:
    result = add(x=identity(value=value), y=1)
    return result


@graph
def task_result_constrained_identity(value: int) -> int:
    initial = add(x=value, y=0)
    result = add(x=identity(value=initial), y=1)
    return result


@task(helper=True)
def plain_kind(value: Plain) -> str:
    """Return the class name of the value the generic parameter receives."""
    return type(value).__name__


@task
def echo(value: str) -> str:
    return value


@graph
def native_kind(value: orm.Bool | orm.Int | orm.Float | orm.Str | orm.List | orm.Dict) -> str:
    result = echo(value=plain_kind(value=value))
    return result


@graph
def structure_identity(value: orm.StructureData) -> int:
    result = ignore(value=unbounded_identity(value=value))
    return result


@graph
def nested_node_identity(value: list[orm.Int]) -> int:
    result = ignore(value=unbounded_identity(value=value))
    return result


@graph
def untyped_identity(value: t.Any) -> int:
    result = ignore(value=unbounded_identity(value=value))
    return result


@task(helper=True)
def atom_count(structure: orm.StructureData) -> int:
    """Count the sites of a structure node passed through its node annotation."""
    result = len(structure.sites)
    return result


@graph
def counts_atoms(structure: orm.StructureData) -> int:
    result = add(x=atom_count(structure=structure), y=0)
    return result


@graph
def unwrapped_checkpoint(value: orm.Int) -> int:
    """Keep an unwrapped generic helper result across the checkpoint after a function task."""
    plain: int = unbounded_identity(value=value)
    first = add(x=1, y=1)
    result = add(x=plain, y=first)
    return result


@graph
def broad_identity(value: int | float) -> int | float:
    result = number(value=identity(value=value))
    return result


@graph
def mixed_identity(first: int, second: float) -> int | float:
    result = number(value=choose(first=first, second=second))
    return result
