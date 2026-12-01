###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fan-out maps over owned containers with provenance-safe aggregation.

A ``@graph`` body calls :func:`par_map` with a unary task or graph and an
:func:`~aiida.orm.DataList` or :func:`~aiida.orm.DataDict` wire. The lowering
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
from aiida.orm import CalcFunctionNode, DataDict, DataList
from aiida.orm.nodes.data.data import Data

__all__ = (
    '_collect_dict',
    '_collect_list',
    'par_map',
)

T = t.TypeVar('T')
R = t.TypeVar('R')


@t.overload
def par_map(func: Callable[[T], R], values: DataList, *, after: t.Any = None) -> DataList: ...


@t.overload
def par_map(func: Callable[[T], R], values: DataDict, *, after: t.Any = None) -> DataDict: ...


def par_map(func: t.Any, values: t.Any, *, after: t.Any = None) -> t.Any:
    """Map a unary task or graph over an owned container.

    This is an authoring operation, not a runtime function: call it inside a
    ``@graph`` body and the graph compiler expands it to a fan-out placement.
    Calling it anywhere else fails loudly.

    :param func: a unary ``@task`` or ``@graph`` with exactly one input and one output.
    :param values: a :class:`~aiida.orm.DataList` or :class:`~aiida.orm.DataDict` wire;
        lists iterate elements in order, mappings iterate values keeping keys.
    :param after: ordering dependency on earlier placements, like task calls.
    :return: a container of the same kind holding one child output per element.
    """
    msg = (
        '`par_map` declares a fan-out inside a `@graph` body and never runs directly; '
        'call it with a unary `@task` or `@graph` and a `DataList`/`DataDict` wire on one line, '
        'for example `mapped = par_map(increment, values)`.'
    )
    raise GraphLanguageError(msg)


def _owned(member: Data) -> Data:
    """Return an unstored owned copy of one item output for the result container.

    Item outputs are stored nodes owned by their item processes; a calculation
    output container cannot reference stored nodes, so the collector clones each
    member and owns the copies instead of relinking the originals.
    """
    if member.is_stored:
        return member.clone()
    return member


# Use checkpointable task processes so daemon workers can submit these collectors.
@process_function(node_class=CalcFunctionNode, base_class=TaskProcess)
def _collect_list(**items: Data) -> DataList:
    """Create the result list from one child output per element, in order."""
    return DataList([_owned(items[f'item_{index}']) for index in range(len(items))])


# Use checkpointable task processes so daemon workers can submit these collectors.
@process_function(node_class=CalcFunctionNode, base_class=TaskProcess)
def _collect_dict(keys: list[str], **items: Data) -> DataDict:
    """Create the result mapping from one child output per value, keeping keys."""
    return DataDict(dict(zip(keys, [_owned(items[f'item_{index}']) for index in range(len(keys))], strict=True)))
