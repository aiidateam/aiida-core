###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Declarations for synchronous helper execution tests."""

import typing as t

from aiida.engine import PortField, PortModel, graph, task

Scratch = t.Annotated[int, PortField(durable=False)]


@task(helper=True)
def increment(value: t.Annotated[int, PortField(durable=True)]) -> t.Annotated[int, PortField(durable=True)]:
    return value + 1


@graph(helper=True)
def twice(value: int) -> int:
    first = increment(value=value)
    return increment(value=first)


@task
def store(value: Scratch) -> int:
    return value * 2


@graph
def parent(value: int) -> int:
    result = twice(value=value)
    return store(value=result)


@graph
def direct(value: int) -> int:
    result = increment(value=value)
    return store(value=result)


@graph
def nested(value: int) -> int:
    return direct(value=value)


@graph
def twin(value: int) -> int:
    first = increment(value=value)
    second = increment(value=first)
    return store(value=second)


@task(helper=True)
def scratch(value: Scratch) -> Scratch:
    return value + 1


@graph
def transient(value: int) -> int:
    result = scratch(value=value)
    return store(value=result)


class Pair(PortModel):
    number: Scratch
    blob: bytes


@task(helper=True)
def make_pair(value: int) -> Pair:
    return Pair(number=value, blob=b'payload')


@graph(helper=True)
def pair(value: int) -> Pair:
    return make_pair(value=value)


@task
def size(pair: Pair) -> int:
    return pair.number + len(pair.blob)


@graph
def structured(value: int) -> int:
    result = pair(value=value)
    return size(pair=result)


@graph(helper=True)
def invalid(value: int) -> int:
    return store(value=value)


@graph(helper=True)
def invalid_flow(value: int) -> int:
    if value:
        result = increment(value=value)
    else:
        result = increment(value=value)
    return result
