###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fan-out maps over collections with provenance-safe aggregation.

A ``@graph`` body calls :func:`parallel_map` with a unary task or graph and a
``list[T]`` or :class:`~aiida.orm.DataList` wire, or a ``dict[str, T]`` or
:class:`~aiida.orm.DataDict` wire. The lowering
expands the call to a static map placement; the scheduler dispatches one child
per element and then a collector calculation that *creates* the result
container. Graphs only ever return that existing container, so they never
create result containers themselves. A native collection mapped to a native
return exposes a native result wire, stored as an ``orm.List`` or ``orm.Dict``;
owned inputs and ORM-valued returns expose the owned container.
"""

from __future__ import annotations

import typing as t
from collections.abc import Callable, Mapping, Sequence

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.processes.functions import process_function
from aiida.engine.processes.graphs.ir import MapContainer
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.engine.processes.process import Process
from aiida.orm import DataDict, DataList, Dict, List, TaskNode, from_aiida_type
from aiida.orm.nodes.data.data import Data

__all__ = ('parallel_map',)

_Input = t.TypeVar('_Input', bound=Data)
_Output = t.TypeVar('_Output', bound=Data)
_Member = t.TypeVar('_Member')
_Result = t.TypeVar('_Result')


@t.overload
def parallel_map(func: Callable[[_Input], _Output], values: DataList[_Input]) -> DataList[_Output]: ...


@t.overload
def parallel_map(func: Callable[[_Input], _Output], values: DataDict[_Input]) -> DataDict[_Output]: ...


# The ORM-return overloads below take precedence for node returns; they therefore overlap
# the native-result overloads that follow them deliberately.
@t.overload
def parallel_map(func: Callable[[_Member], _Output], values: list[_Member]) -> DataList[_Output]: ...  # type: ignore[overload-overlap]


@t.overload
def parallel_map(func: Callable[[_Member], _Output], values: dict[str, _Member]) -> DataDict[_Output]: ...  # type: ignore[overload-overlap]


@t.overload
def parallel_map(func: Callable[[_Member], _Result], values: list[_Member]) -> list[_Result]: ...


@t.overload
def parallel_map(func: Callable[[_Member], _Result], values: dict[str, _Member]) -> dict[str, _Result]: ...


# Native members are checked statically only through positional signatures. A keyword-only input binds by name, which
# no `Callable` type separates from a positional input of the wrong type, so mapping it over `list[T]` or `dict[str, T]`
# needs `# type: ignore[arg-type]`; the member check still rejects a mismatch when the graph is built.
@t.overload
def parallel_map(func: Callable[[_Member], object], values: list[_Member]) -> list[t.Any]: ...


@t.overload
def parallel_map(func: Callable[[_Member], object], values: dict[str, _Member]) -> dict[str, t.Any]: ...


@t.overload
def parallel_map(func: Callable[..., object], values: DataList[Data]) -> DataList[Data]: ...


@t.overload
def parallel_map(func: Callable[..., object], values: DataDict[Data]) -> DataDict[Data]: ...


def parallel_map(
    func: Callable[..., object], values: DataList[t.Any] | DataDict[t.Any] | Sequence[object] | Mapping[str, object]
) -> DataList[t.Any] | DataDict[t.Any] | list[t.Any] | dict[str, t.Any]:
    """Map a unary task or graph over every member of a collection.

    This is an authoring operation, not a runtime function: call it inside a
    ``@graph`` body and the graph compiler expands it to a fan-out placement.
    Calling it anywhere else fails loudly.

    :param func: a unary ``@task`` or ``@graph`` with exactly one input, which may be
        keyword-only, and one output. Type checkers reject a keyword-only input over a
        native collection, which needs ``# type: ignore[arg-type]``.
    :param values: a ``list[T]``, ``dict[str, T]``, :class:`~aiida.orm.DataList`, or
        :class:`~aiida.orm.DataDict` wire; lists iterate elements in order, mappings iterate
        values keeping keys. The callable input must accept the declared member type ``T``.
    :return: a container of the same kind holding each child output: a plain ``list[U]`` or
        ``dict[str, U]`` for a native collection whose callable returns a native ``U``, otherwise
        an owned container holding a copy of each child output.
    """
    msg = (
        '`parallel_map` declares a fan-out inside a `@graph` body and never runs directly; '
        'call it with a unary `@task` or `@graph` and a collection wire on one line, '
        'for example `mapped = parallel_map(increment, values)`.'
    )
    raise GraphLanguageError(msg)


# Collectors must be checkpointable to run on daemon workers.
@process_function(node_class=TaskNode, base_class=TaskProcess)
def collect_list(**items: Data) -> DataList:
    """Create the result list from one child output per element, in order."""
    return DataList([items[f'item_{index}'].clone() for index in range(len(items))])


@process_function(node_class=TaskNode, base_class=TaskProcess)
def collect_dict(keys: list[str], **items: Data) -> DataDict:
    """Create the result mapping from one child output per value, keeping keys."""
    return DataDict({key: items[f'item_{index}'].clone() for index, key in enumerate(keys)})


@process_function(node_class=TaskNode, base_class=TaskProcess)
def collect_native_list(**items: Data) -> List:
    """Create a native result list from the plain value of one child output per element, in order."""
    return List([from_aiida_type(items[f'item_{index}']) for index in range(len(items))])


@process_function(node_class=TaskNode, base_class=TaskProcess)
def collect_native_dict(keys: list[str], **items: Data) -> Dict:
    """Create a native result mapping from the plain values of the child outputs, keeping keys."""
    return Dict({key: from_aiida_type(items[f'item_{index}']) for index, key in enumerate(keys)})


def collector_inputs(outputs: Sequence[Data], keys: Sequence[str] | None) -> dict[str, t.Any]:
    """Return the collector inputs for the item outputs of a map, in item order, with the keys of a mapping."""
    inputs: dict[str, t.Any] = {f'item_{index}': output for index, output in enumerate(outputs)}
    if keys is not None:
        inputs['keys'] = list(keys)
    return inputs


def map_collector(container: MapContainer, native_result: bool = False) -> type[Process]:
    """Return the process class that collects the item outputs of a map over one container kind."""
    collectors: dict[tuple[MapContainer, bool], type[Process]] = {
        (MapContainer.LIST, False): collect_list.process_class,
        (MapContainer.DICT, False): collect_dict.process_class,
        (MapContainer.LIST, True): collect_native_list.process_class,
        (MapContainer.DICT, True): collect_native_dict.process_class,
    }
    return collectors[container, native_result]
