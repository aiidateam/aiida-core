###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fan-out maps over owned containers with provenance-safe aggregation.

A ``@graph`` body calls :func:`parallel_map` with a unary task or graph and a
:class:`~aiida.orm.DataList` or :class:`~aiida.orm.DataDict` wire. The lowering
expands the call to a static map placement; the scheduler dispatches one child
per element and then a collector calculation that *creates* the result
container. Graphs only ever return that existing container, so they never
create result containers themselves.
"""

from __future__ import annotations

import typing as t
from collections.abc import Callable

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.processes.functions import process_function
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.orm import DataDict, DataList, TaskNode
from aiida.orm.nodes.data.data import Data

__all__ = ('parallel_map',)

_Input = t.TypeVar('_Input', bound=Data)
_Output = t.TypeVar('_Output', bound=Data)


@t.overload
def parallel_map(
    func: Callable[[_Input], _Output], values: DataList[_Input], *, after: object = None
) -> DataList[_Output]: ...


@t.overload
def parallel_map(
    func: Callable[[_Input], _Output], values: DataDict[_Input], *, after: object = None
) -> DataDict[_Output]: ...


@t.overload
def parallel_map(func: Callable[..., object], values: DataList, *, after: object = None) -> DataList: ...


@t.overload
def parallel_map(func: Callable[..., object], values: DataDict, *, after: object = None) -> DataDict: ...


def parallel_map(
    func: Callable[..., object], values: DataList | DataDict, *, after: object = None
) -> DataList | DataDict:
    """Map a unary task or graph over an owned container.

    This is an authoring operation, not a runtime function: call it inside a
    ``@graph`` body and the graph compiler expands it to a fan-out placement.
    Calling it anywhere else fails loudly.

    :param func: a unary ``@task`` or ``@graph`` with exactly one input and one output.
    :param values: a :class:`~aiida.orm.DataList` or :class:`~aiida.orm.DataDict` wire;
        lists iterate elements in order, mappings iterate values keeping keys.
    :param after: ordering dependency on earlier placements, like task calls.
    :return: a container of the same kind holding a copy of each child output.
    """
    msg = (
        '`parallel_map` declares a fan-out inside a `@graph` body and never runs directly; '
        'call it with a unary `@task` or `@graph` and a `DataList`/`DataDict` wire on one line, '
        'for example `mapped = parallel_map(increment, values)`.'
    )
    raise GraphLanguageError(msg)


# Collectors must be checkpointable to run on daemon workers.
@process_function(node_class=TaskNode, base_class=TaskProcess)
def _collect_list(**items: Data) -> DataList:
    """Create the result list from one child output per element, in order."""
    return DataList([items[f'item_{index}'].clone() for index in range(len(items))])


@process_function(node_class=TaskNode, base_class=TaskProcess)
def _collect_dict(keys: list[str], **items: Data) -> DataDict:
    """Create the result mapping from one child output per value, keeping keys."""
    return DataDict({key: items[f'item_{index}'].clone() for index, key in enumerate(keys)})
