###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Importable Python-block examples, including deliberately unsupported declarations."""

import typing as t

from aiida.engine import task
from aiida.engine.processes.graphs.python_blocks import python_block_graph

EVENTS: list[str] = []


def prepare(value: int) -> int:
    """An arbitrary typed helper, not an expression DSL operation."""
    EVENTS.append('prepare')
    return sum(number * number for number in range(value))


@task
def increment(value: int) -> int:
    return value + 1


@python_block_graph
def straight(value: int) -> int:
    temporary: t.Callable[[int], int] = lambda number: number * 2  # noqa: E731 - deliberately unserializable block local
    prepared: int = prepare(value)
    for index in range(2):
        prepared += temporary(index)
    result = increment(value=prepared)
    EVENTS.append(f'final:{result}:{prepared}')
    return result


@python_block_graph
def nested(value: int) -> int:
    result = increment(value=increment(value=value))
    return result


@python_block_graph
def crossing_loop(value: int) -> int:
    while value < 5:
        value = increment(value=value)
    return value


def hidden(value: int) -> int:
    return increment(value=value)


@python_block_graph
def hidden_call(value: int) -> int:
    prepared: int = hidden(value)
    result = increment(value=prepared)
    return result


@python_block_graph
def several_blocks(value: int) -> int:
    prepared: int = prepare(value)
    first = increment(value=prepared)
    prepared += first
    while prepared < 40:
        prepared += 3
    if prepared % 2:
        prepared += 1
    second = increment(value=prepared)
    EVENTS.append(f'second:{second}')
    return second


@python_block_graph
def exploding(value: int) -> int:
    prepared: int = value + 1
    if prepared > 0:
        raise ValueError('block boom')
    result = increment(value=prepared)
    return result


def hidden_launch(value: int, mode: str) -> int:
    from aiida.engine import run, submit

    if mode == 'task_run':
        increment.run(value=value)
    elif mode == 'engine_run':
        run(increment, value=value)
    else:
        submit(increment, value=value)
    return value


@python_block_graph
def launch_in_helper(value: int, mode: str) -> int:
    prepared: int = hidden_launch(value, mode)
    result = increment(value=prepared)
    return result


def broken_helper(value: int) -> int:
    import typing as t

    incorrect: object = str(value)
    return t.cast(int, incorrect)


@python_block_graph
def broken_live_value(value: int) -> int:
    prepared: int = broken_helper(value)
    result = increment(value=prepared)
    return result


@python_block_graph
def missing_local_annotation(value: int) -> int:
    prepared = prepare(value)
    result = increment(value=prepared)
    return result


@python_block_graph
def fresh_return(value: int) -> int:
    prepared: int = prepare(value)
    return prepared


@python_block_graph
def expression_argument(value: int) -> int:
    result = increment(value=value + 1)
    return result


@python_block_graph
def crossing_if(value: int) -> int:
    if value < 5:
        value = increment(value=value)
    return value


@python_block_graph
def crossing_for(value: int) -> int:
    for _ in range(2):
        value = increment(value=value)
    return value


@python_block_graph
def crossing_try(value: int) -> int:
    try:
        value = increment(value=value)
    finally:
        pass
    return value


@python_block_graph
def concealed(value: int) -> int:
    result = increment(value=value)
    return result


def hidden_graph(value: int) -> int:
    return concealed(value=value)


@python_block_graph
def hidden_graph_call(value: int) -> int:
    prepared: int = hidden_graph(value)
    result = increment(value=prepared)
    return result


@python_block_graph
def mutable_alias(value: int) -> int:
    values: list[int] = [value]
    alias = values
    first = increment(value=value)
    values.append(first)
    prepared: int = sum(alias)
    result = increment(value=prepared)
    return result


def check(value: int, limit: int) -> bool:
    EVENTS.append(f'check:{value}:{limit}')
    return value < limit


@python_block_graph
def mixed(value: int, limit: int) -> int:
    while check(value, limit):
        if value % 2:
            value = increment(value=value)
        else:
            inner: int = 0
            while inner < 2:
                value = increment(value=value)
                inner += 1
        EVENTS.append(f'iteration:{value}')
    result = increment(value=value)
    return result


@python_block_graph
def two_arms(value: int) -> int:
    if value > 0:
        prepared: int = value * 2
        result = increment(value=prepared)
    else:
        result = increment(value=value)
    return result


@python_block_graph
def one_arm(value: int) -> int:
    if value > 0:
        value = increment(value=value)
    else:
        value += 2
    result = increment(value=value)
    return result


@python_block_graph
def child(value: int) -> int:
    prepared: int = value * 2
    EVENTS.append(f'child:{value}')
    result = increment(value=prepared)
    return result


@python_block_graph
def parent(value: int) -> int:
    index: int = 0
    while index < 2:
        if value % 2:
            value = child(value=value)
        else:
            value = increment(value=value)
        index += 1
        EVENTS.append(f'parent:{index}:{value}')
    return value


@python_block_graph
def grandparent(value: int) -> int:
    result = parent(value=value)
    return result


@python_block_graph
def recursive(value: int) -> int:
    result = recursive(value=value)
    return result


def emit(path: str, message: str) -> None:
    from pathlib import Path

    with Path(path).open('a') as stream:
        stream.write(f'{message}\n')


@python_block_graph
def durable_child(value: int, path: str) -> int:
    emit(path, 'child-start')
    prepared: int = value * 2
    result = increment(value=prepared)
    emit(path, 'child-end')
    return result


@python_block_graph
def durable_parent(value: int, path: str) -> int:
    index: int = 0
    while index < 2:
        if value % 2:
            value = durable_child(value=value, path=path)
        else:
            value = increment(value=value)
        index += 1
        emit(path, 'iteration-end')
    return value


@task
def add_default(value: int, amount: int = 3) -> int:
    return value + amount


def argument(value: int, name: str) -> int:
    EVENTS.append(name)
    return value


@python_block_graph
def call_arguments(value: int) -> int:
    first = add_default(argument(value, 'first'), amount=argument(2, 'second'))
    second = add_default(first)
    if second > 0:
        result = child(second + 1)
    else:
        result = increment(second - 1)
    return result


def worker_event(path: str, kind: str, value: int) -> None:
    import os
    import time

    emit(path, f'{kind}:{value}:{os.getpid()}')
    # Deliberate cooperative test pacing, not blocking-code isolation.
    time.sleep(0.04)


@python_block_graph
def worker_child(value: int, path: str) -> int:
    result = increment(value=value)
    worker_event(path, 'child', result)
    return result


@python_block_graph
def worker_loop(value: int, limit: int, path: str) -> int:
    while value < limit:
        if value % 2:
            value = worker_child(value=value, path=path)
        else:
            value = increment(value=value)
        worker_event(path, 'root', value)
    return value


def blocking_helper(value: int) -> int:
    import time

    time.sleep(0.2)
    return value


@python_block_graph
def blocks_event_loop(value: int) -> int:
    prepared: int = blocking_helper(value)
    result = increment(value=prepared)
    return result


@task
def less_than(value: int, limit: int) -> bool:
    return value < limit


@python_block_graph
def condition_from_task(value: int, limit: int) -> int:
    condition = less_than(value=value, limit=limit)
    while condition:
        value = increment(value=value)
        if value % 2:
            value += 1
        condition = less_than(value=value, limit=limit)
    result = increment(value=value)
    return result


@python_block_graph
def mutable_state(value: int) -> int:
    values: list[int] = [value]
    alias: list[int] = values
    captured: dict[str, list[int]] = {'values': values}
    current: int = value
    while current < 3:
        if current % 2 == 0:
            values.append(current)
            current = child(value=current)
        else:
            captured['values'].append(current)
            current = increment(value=current)
        assert values is alias
        assert captured['values'] is alias
    prepared: int = sum(alias)
    result = increment(value=prepared)
    return result


def unsafe_state(kind: str) -> list[list[int]]:
    if kind == 'cycle':
        cyclic: list[object] = []
        cyclic.append(cyclic)
        return t.cast(list[list[int]], cyclic)
    if kind == 'subclass':

        class UnsafeList(list[list[int]]):
            pass

        return UnsafeList([[1]])
    wrong: list[list[str]] = [['wrong']]
    return t.cast(list[list[int]], wrong)


@python_block_graph
def invalid_mutable_state(kind: str) -> int:
    values: list[list[int]] = unsafe_state(kind)
    first = increment(value=1)
    prepared: int = len(values) + first
    result = increment(value=prepared)
    return result


def corrupt(values: list[int]) -> None:
    t.cast(list[object], values).append('wrong')


@python_block_graph
def invalid_mutation(value: int) -> int:
    values: list[int] = [value]
    first = increment(value=value)
    corrupt(values)
    second = increment(value=first)
    prepared: int = len(values) + second
    result = increment(value=prepared)
    return result


@python_block_graph
def mutable_worker(value: int, limit: int, path: str) -> int:
    values: list[int] = [value]
    alias: list[int] = values
    captured: dict[str, list[int]] = {'values': values}
    while value < limit:
        if value % 2:
            value = worker_child(value=value, path=path)
        else:
            value = increment(value=value)
        captured['values'].append(value)
        assert values is alias
        assert captured['values'] is alias
        worker_event(path, 'root', value)
    prepared: int = sum(alias)
    result = increment(value=prepared)
    return result


@python_block_graph
def pure_python(value: int) -> int:
    prepared: int = value
    values: list[int] = []
    for index in range(3):
        if index:
            values.append(index)
        else:
            prepared += 1
    while prepared < 5:
        prepared += sum(values)
    return prepared


@python_block_graph
def pure_invalid_runtime(value: int) -> int:
    prepared: int = broken_helper(value)
    return prepared


@python_block_graph
def pure_exception(value: int) -> int:
    prepared: int = value
    raise ValueError('native helper failed')
    return prepared  # type: ignore[unreachable]


@python_block_graph
def pure_worker(value: int, path: str) -> int:
    worker_event(path, 'pure', value)
    prepared: int = value + 1
    return prepared


@python_block_graph
def pure_hidden_launch(value: int) -> int:
    prepared: int = hidden_launch(value, 'engine_run')
    return prepared


@python_block_graph
def pure_constant() -> int:
    result: int = 42
    return result
