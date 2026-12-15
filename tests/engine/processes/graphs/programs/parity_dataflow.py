###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Sequential and dataflow declarations for scheduling contracts."""

from aiida.engine import dataflow, graph
from tests.engine.processes.graphs.programs.calls import chain, failed
from tests.engine.processes.graphs.programs.tasks import add, is_positive


@graph
def sequential(value: int) -> int:
    first = chain(x=value, y=1)
    second = chain(x=value, y=2)
    result = add(x=first, y=second)
    return result


@graph
def parallel(value: int) -> int:
    with dataflow():
        first = chain(x=value, y=1)
        second = chain(x=value, y=2)
    result = add(x=first, y=second)
    return result


@graph
def fences(value: int) -> int:
    initial = add(x=value, y=0)
    with dataflow():
        first = chain(x=value, y=1)
        second = chain(x=value, y=2)
        dependent = add(x=first, y=initial)
    result = add(x=dependent, y=second)
    return result


@graph
def empty(value: int) -> int:
    with dataflow():
        alias = value
    result = add(x=alias, y=1)
    return result


@graph
def loop(value: int, running: bool) -> int:
    while running:
        with dataflow():
            value = add(x=value, y=-1)
            running = is_positive(value=value)
    return value


@graph
def branch_in_block(value: int, flag: bool) -> int:
    with dataflow():
        if flag:
            result = add(x=value, y=1)
        else:
            result = add(x=value, y=2)
        other = add(x=value, y=3)
    result_2 = add(x=result, y=other)
    return result_2


@graph
def loop_in_block(value: int, count: int, start: int, running: bool) -> int:
    with dataflow():
        while running:
            value = add(x=value, y=-1)
            count = add(x=count, y=1)
            running = is_positive(value=value)
        other = add(x=start, y=10)
    result = add(x=value, y=other)
    return result


@graph
def loop_in_branch_in_block(value: int, start: int, flag: bool) -> int:
    with dataflow():
        if flag:
            running = is_positive(value=value)
            while running:
                value = add(x=value, y=-1)
                running = is_positive(value=value)
        else:
            value = add(x=value, y=1)
        other = add(x=start, y=10)
    result = add(x=value, y=other)
    return result


@graph
def invalid_arguments(value: int) -> int:
    with dataflow(value):
        result = add(x=value, y=1)
    return result


@graph
def invalid_binding(value: int) -> int:
    with dataflow() as _scope:
        result = add(x=value, y=1)
    return result


@graph
def invalid_return(value: int) -> int:
    with dataflow():
        result = add(x=value, y=1)
        return result
    return value


@graph
def nested_block(value: int) -> int:
    with dataflow():
        first = add(x=value, y=1)
        with dataflow():
            second = add(x=value, y=2)
    result = add(x=first, y=second)
    return result


@graph
def nested_block_in_loop(value: int, running: bool) -> int:
    with dataflow():
        while running:
            with dataflow():
                value = add(x=value, y=-1)
                running = is_positive(value=value)
    return value


@graph
def nested_block_in_loop_arm(value: int, flag: bool) -> int:
    with dataflow():
        if flag:
            while is_positive(value=value):
                with dataflow():
                    value = add(x=value, y=-1)
        else:
            value = add(x=value, y=1)
    return value


@graph
def graph_in_block(value: int) -> int:
    with dataflow():
        first = parallel_tasks(value=value)
        second = add(x=value, y=1)
    result = add(x=first, y=second)
    return result


@graph
def sequential_failure(value: int) -> int:
    _ = failed(x=value)
    result = chain(x=value, y=1)
    return result


@graph
def sequential_tasks(value: int) -> int:
    first = add(x=value, y=1)
    second = add(x=value, y=2)
    result = add(x=first, y=second)
    return result


@graph
def parallel_tasks(value: int) -> int:
    with dataflow():
        first = add(x=value, y=1)
        second = add(x=value, y=2)
    result = add(x=first, y=second)
    return result


@graph
def block_in_arm(value: int, flag: bool) -> int:
    if flag:
        with dataflow():
            first = add(x=value, y=1)
            second = add(x=value, y=2)
        result = add(x=first, y=second)
    else:
        result = add(x=value, y=3)
    return result


@graph
def arm_in_block(value: int, flag: bool) -> int:
    with dataflow():
        if flag:
            first = add(x=value, y=1)
            result = add(x=first, y=1)
        else:
            result = add(x=value, y=2)
        other = add(x=value, y=3)
    result_2 = add(x=result, y=other)
    return result_2


@graph
def nested_block_in_arm(value: int, flag: bool) -> int:
    with dataflow():
        if flag:
            with dataflow():
                value = add(x=value, y=1)
        else:
            value = add(x=value, y=2)
    return value
