###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execution contracts for `parallel_map` fan-out maps over collections.

Covers list/dict mapping with order and key preservation, empty and computed
collections, nested graph callables, downstream chaining, serialized IR
execution, provenance (graphs never `CREATE` result containers), failure
propagation, scheduler fan-out, checkpoint restoration, and explicit
rejections of unsupported declarations.
"""

import inspect
import json
import re
import typing as t

import pytest

from aiida import orm
from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError, GraphValidationError
from aiida.common.links import LinkType
from aiida.engine import parallel_map
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import GraphCall, GraphIR, MapCall, TaskCall, TaskIR
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.maps import map_collector
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun, _Start, _Step
from aiida.engine.processes.ports import InputPort
from aiida.engine.processes.process import Process, _PreparedProcess
from aiida.orm import DataDict, DataList, Log, Str, TaskNode
from aiida.orm.nodes.data.int import Int
from aiida.orm.nodes.process.process import ProcessNode
from tests.engine.processes.graphs.programs import map_regions, parallel_maps

pytestmark = pytest.mark.presto

# Runs a test on the declared graph and on its serialized round trip.
_BOTH_FORMS = pytest.mark.parametrize(
    'serialized', [pytest.param(False, id='declaration'), pytest.param(True, id='serialized')]
)


def _launch(
    declaration: GraphHandle, inputs: dict[str, t.Any], serialized: bool
) -> tuple[dict[str, t.Any], ProcessNode]:
    """Run a graph declaration directly or from its serialized IR."""
    if serialized:
        spec = GraphIR.from_dict(json.loads(json.dumps(declaration.build().to_dict())))
        return run_get_node(GraphProcess, **GraphProcess._launch_inputs(spec, inputs))
    return run_get_node(declaration, **inputs)


def _collector_key_pairing(node: ProcessNode, result: orm.Dict) -> tuple[dict[str, int], dict[str, int]]:
    """Return item inputs and outputs paired by the keys the native dict collector persisted.

    A stored `orm.Dict` does not keep the caller's insertion order on every backend, so native dict
    results pair keys with the item that produced each value through the collector instead.
    """
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    collector = next(child for child in calls.values() if child.outputs.result.uuid == result.uuid)
    keys: list[str] = collector.inputs.keys.get_list()
    items_by_output = {child.outputs.result.uuid: child for child in calls.values() if child.uuid != collector.uuid}
    paired_inputs: dict[str, int] = {}
    paired_outputs: dict[str, int] = {}
    for index, key in enumerate(keys):
        item = items_by_output[collector.inputs[f'item_{index}'].uuid]
        paired_inputs[key] = item.inputs.x.value
        paired_outputs[key] = item.outputs.result.value
    return paired_inputs, paired_outputs


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_list_executes(serialized: bool) -> None:
    """A task mapped over a list increments every element in order."""
    original: DataList[Int] = DataList([Int(1), Int(2), Int(3)])
    outputs, node = _launch(parallel_maps.map_list, {'values': original}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert [member.value for member in result] == [2, 3, 4]


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_mapping_executes(serialized: bool) -> None:
    """A task mapped over a mapping increments values while keeping keys and order."""
    original: DataDict[Int] = DataDict({'zeta': Int(1), 'alpha': Int(2), 'mid': Int(3)})
    outputs, node = _launch(parallel_maps.map_mapping, {'values': original}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataDict)
    assert list(result) == ['zeta', 'alpha', 'mid']
    assert {key: member.value for key, member in result.items()} == {'zeta': 2, 'alpha': 3, 'mid': 4}


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [pytest.param(parallel_maps.map_empty_list, id='list'), pytest.param(parallel_maps.map_empty_mapping, id='dict')],
)
@_BOTH_FORMS
def test_map_empty_collection_executes(declaration: GraphHandle, serialized: bool) -> None:
    """Maps over task-produced empty containers return empty stored containers."""
    outputs, node = _launch(declaration, {}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert len(result) == 0
    assert result.is_stored


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_empty_input_executes() -> None:
    """A map over an empty list graph input returns an empty stored list."""
    outputs, node = run_get_node(parallel_maps.map_empty_input, values=DataList())
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert len(result) == 0


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_nested_graph_executes(serialized: bool) -> None:
    """A nested graph mapped over a list applies per element."""
    original: DataList[Int] = DataList([Int(1), Int(2)])
    outputs, node = _launch(parallel_maps.map_nested, {'values': original}, serialized)
    assert node.is_finished_ok
    assert [member.value for member in outputs['result']] == [2, 3]


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_multi_step_graph_executes(serialized: bool) -> None:
    """A two-step graph mapped over a list applies both steps to every element in order."""
    original: DataList[Int] = DataList([Int(1), Int(2), Int(3)])
    outputs, node = _launch(parallel_maps.map_two_step, {'values': original}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert [member.value for member in result] == [4, 6, 8]


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_of_maps_executes(serialized: bool) -> None:
    """A graph that itself maps can be the callable of an outer map over a list of lists."""
    nested: DataList[DataList[Int]] = DataList([DataList([Int(1), Int(2)]), DataList([Int(3)])])
    outputs, node = _launch(parallel_maps.map_of_maps, {'nested': nested}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert [type(inner) for inner in result] == [DataList, DataList]
    assert [[member.value for member in inner] for inner in result] == [[2, 3], [4]]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_computed_collection_executes() -> None:
    """A map over a task-produced list consumes that existing container."""
    outputs, node = run_get_node(parallel_maps.map_computed, a=1, b=2, c=3)
    assert node.is_finished_ok
    assert [member.value for member in outputs['result']] == [2, 4, 6]


@pytest.mark.requires_broker
@pytest.mark.parametrize(
    'declaration, values, expected',
    [
        pytest.param(parallel_maps.map_list, lambda: DataList([Int(1), Int(2)]), [(0, 2), (1, 3)], id='list'),
        pytest.param(
            parallel_maps.map_mapping,
            lambda: DataDict({'b': Int(1), 'a': Int(2)}),
            [('b', 2), ('a', 3)],
            id='dict',
        ),
        pytest.param(parallel_maps.map_nested, lambda: DataList([Int(1), Int(2)]), [(0, 2), (1, 3)], id='nested-graph'),
    ],
)
def test_map_runs_on_daemon(
    submit_and_await,
    declaration: GraphHandle,
    values: t.Callable[[], DataList | DataDict],
    expected: list[tuple[int | str, int]],
) -> None:
    """Prepared items and collectors of both container kinds run on a daemon worker."""
    node = submit_and_await(GraphProcess, **declaration.get_launch_inputs(values=values()))
    assert node.is_finished_ok
    result = node.outputs.result
    members = result.items() if isinstance(result, DataDict) else enumerate(result)
    assert (type(result), [(key, member.value) for key, member in members]) == (type(values()), expected)


@pytest.mark.requires_broker
@pytest.mark.parametrize(
    'declaration, values, expected',
    [
        pytest.param(parallel_maps.map_typed_list, [1, 2], [2, 3], id='list'),
        pytest.param(parallel_maps.map_typed_mapping, {'b': 1, 'a': 2}, {'b': 2, 'a': 3}, id='dict'),
    ],
)
def test_map_typed_runs_on_daemon(
    submit_and_await, declaration: GraphHandle, values: list[int] | dict[str, int], expected: list[int] | dict[str, int]
) -> None:
    """Native maps and their native collectors run on a daemon worker."""
    node = submit_and_await(GraphProcess, **declaration.get_launch_inputs(values=values))
    assert node.is_finished_ok
    result = node.outputs.result
    plain = result.get_dict() if isinstance(result, orm.Dict) else result.get_list()
    assert plain == expected
    if isinstance(result, orm.Dict):
        assert isinstance(values, dict)
        paired_inputs, paired_outputs = _collector_key_pairing(node, result)
        assert paired_inputs == values
        assert paired_outputs == expected
    else:
        assert list(plain) == list(expected)


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
@pytest.mark.parametrize(
    'values, expected',
    [pytest.param([1, 2, 3], [2, 3, 4], id='non-empty'), pytest.param([], [], id='empty')],
)
def test_map_typed_list_executes(serialized: bool, values: list[int], expected: list[int]) -> None:
    """A `list[int]` graph input maps member by member into a native `list[int]` result."""
    outputs, node = _launch(parallel_maps.map_typed_list, {'values': values}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, orm.List)
    assert result.get_list() == expected
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert {label: child.inputs.x.value for label, child in calls.items() if label != 'map_increment_collect'} == {
        f'map_increment_{index}': value for index, value in enumerate(values)
    }


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
@pytest.mark.parametrize(
    'values, expected',
    [
        pytest.param({'b': 1, 'a': 2}, {'b': 2, 'a': 3}, id='non-empty'),
        pytest.param({}, {}, id='empty'),
    ],
)
def test_map_typed_mapping_executes(serialized: bool, values: dict[str, int], expected: dict[str, int]) -> None:
    """A `dict[str, int]` graph input maps its values into a native `dict[str, int]`, keeping its keys."""
    outputs, node = _launch(parallel_maps.map_typed_mapping, {'values': values}, serialized)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, orm.Dict)
    assert result.get_dict() == expected
    paired_inputs, paired_outputs = _collector_key_pairing(node, result)
    assert paired_inputs == values
    assert paired_outputs == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_typed_to_text_executes(serialized: bool) -> None:
    """A native list mapped by a type-changing callable exposes `list[str]`."""
    outputs, node = _launch(parallel_maps.map_typed_to_text, {'values': [1, 2]}, serialized)
    assert node.is_finished_ok
    assert outputs['result'].get_list() == ['1', '2']


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_typed_then_sum_executes(serialized: bool) -> None:
    """A native map result feeds a downstream task declared over a native list."""
    outputs, node = _launch(parallel_maps.map_typed_then_sum, {'values': [1, 2, 3]}, serialized)
    assert node.is_finished_ok
    assert outputs['result'].value == 9
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert calls['sum_values'].inputs.values.get_list() == [2, 3, 4]
    assert calls['sum_values'].inputs.values.uuid == calls['map_increment_collect'].outputs.result.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_typed_in_loop_executes(serialized: bool) -> None:
    """A native map result rebound in a loop body stays a native result at the boundary."""
    outputs, node = _launch(parallel_maps.map_typed_in_loop, {'values': [1, 2], 'rounds': 2}, serialized)
    assert node.is_finished_ok
    assert outputs['result'].get_list() == [2, 3]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_native_to_owned_executes() -> None:
    """A native list mapped to ORM nodes keeps an owned `DataList` result."""
    outputs, node = run_get_node(parallel_maps.map_native_to_owned, values=[1, 2])
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert [member.value for member in result] == [2, 3]


@pytest.mark.usefixtures('aiida_profile_clean')
@_BOTH_FORMS
def test_map_of_typed_maps_executes(serialized: bool) -> None:
    """A native-mapping graph mapped over native lists exposes nested plain lists."""
    outputs, node = _launch(parallel_maps.map_of_typed_maps, {'nested': [[1, 2], [3]]}, serialized)
    assert node.is_finished_ok
    assert outputs['result'].get_list() == [[2, 3], [4]]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, values, collector_label, expected',
    [
        pytest.param(parallel_maps.map_typed_list, [1, 2], 'collect_native_list', [2, 3], id='list'),
        pytest.param(
            parallel_maps.map_typed_mapping, {'b': 1, 'a': 2}, 'collect_native_dict', {'b': 2, 'a': 3}, id='dict'
        ),
    ],
)
def test_map_typed_provenance(
    declaration: GraphHandle,
    values: list[int] | dict[str, int],
    collector_label: str,
    expected: list[int] | dict[str, int],
) -> None:
    """A native collector creates the stored result from the linked child outputs."""
    outputs, node = run_get_node(declaration, values=values)
    assert node.is_finished_ok
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    collector = calls['map_increment_collect']
    assert collector.process_label == collector_label
    assert isinstance(collector, TaskNode)
    collected = collector.outputs.result
    assert outputs['result'].uuid == collected.uuid
    assert collected.creator == collector
    plain = collected.get_dict() if isinstance(collected, orm.Dict) else collected.get_list()
    assert plain == expected
    if isinstance(collected, orm.Dict):
        assert isinstance(values, dict) and isinstance(expected, dict)
        paired_inputs, paired_outputs = _collector_key_pairing(node, collected)
        assert paired_inputs == values
        assert paired_outputs == expected
    for index in range(len(expected)):
        assert collector.inputs[f'item_{index}'].uuid == calls[f'map_increment_{index}'].outputs.result.uuid


@pytest.mark.parametrize(
    'declaration, source',
    [
        pytest.param(parallel_maps.map_mistyped_members, 'graph input `values`', id='graph-input'),
        pytest.param(parallel_maps.map_mistyped_task_members, 'dependency `words`', id='task-output'),
    ],
)
def test_map_mistyped_members_rejected(declaration: GraphHandle, source: str) -> None:
    """Collection members that cannot feed the mapped input fail when the graph is built, naming the map."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        declaration.build()
    assert str(excinfo.value) == (
        f'each member of {source} to map `map_increment` input `x` has incompatible types: `str` cannot feed `int`.'
    )


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(
            parallel_maps.map_typed_to_color,
            'map `map_paint` cannot collect `Color` into a native `orm.List` result because `Enum` '
            'members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='list-of-enum',
        ),
        pytest.param(
            parallel_maps.map_typed_mapping_to_color,
            'map `map_paint` cannot collect `Color` into a native `orm.Dict` result because `Enum` '
            'members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='dict-of-enum',
        ),
        pytest.param(
            parallel_maps.map_typed_to_color_list,
            'map `map_paint_list` cannot collect `Color` into a native `orm.List` result because `Enum` '
            'members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='nested-list-of-enum',
        ),
        pytest.param(
            parallel_maps.map_typed_mapping_to_color_list,
            'map `map_paint_list` cannot collect `Color` into a native `orm.Dict` result because `Enum` '
            'members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='nested-dict-of-enum',
        ),
        pytest.param(
            parallel_maps.map_typed_to_color_or_count,
            'map `map_paint_or_count` cannot collect `Color` into a native `orm.List` result because '
            '`Enum` members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='union-with-enum',
        ),
        pytest.param(
            parallel_maps.map_typed_graph_to_color,
            'map `map_color_of` cannot collect `Color` into a native `orm.List` result because `Enum` '
            'members cannot be stored as native values; declare the callable return as `EnumData` '
            'or map over an owned container instead',
            id='graph-returning-enum',
        ),
    ],
)
def test_map_native_enum_return_rejected(declaration: GraphHandle, message: str) -> None:
    """A native result cannot store plain enum members, including nested or union alternatives."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        declaration.build()
    assert str(excinfo.value) == message


def test_map_native_shade_enum_return_rejected() -> None:
    """A string enum return is an `EnumData` return, so it cannot use a native result either."""
    with pytest.raises(GraphTypeCheckError) as excinfo:
        parallel_maps.map_typed_to_shade.build()
    assert str(excinfo.value) == (
        'map `map_shade` cannot collect `Shade` into a native `orm.List` result because `Enum` members '
        'cannot be stored as native values; declare the callable return as `EnumData` or map over an '
        'owned container instead'
    )


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_owned_to_color_executes() -> None:
    """Mapping an owned container to plain enum members keeps the owned result."""
    outputs, node = run_get_node(parallel_maps.map_owned_to_color, values=DataList([Int(0), Int(1)]))
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert [type(member) for member in result] == [orm.EnumData, orm.EnumData]
    assert [member.value for member in result] == [parallel_maps.Color.GREEN.value, parallel_maps.Color.RED.value]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, values, expected',
    [
        pytest.param(parallel_maps.map_keyword_only_list, [1, 2], [(0, 2), (1, 3)], id='list'),
        pytest.param(parallel_maps.map_keyword_only_mapping, {'b': 1, 'a': 2}, [('b', 2), ('a', 3)], id='dict'),
    ],
)
def test_map_keyword_only_task_executes(
    declaration: GraphHandle, values: list[int] | dict[str, int], expected: list[tuple[int | str, int]]
) -> None:
    """A keyword-only callable input receives each member by name."""
    outputs, node = run_get_node(declaration, values=values)
    assert node.is_finished_ok
    result = outputs['result']
    if isinstance(result, orm.Dict):
        assert isinstance(values, dict)
        assert result.get_dict() == dict(expected)
        paired_inputs, paired_outputs = _collector_key_pairing(node, result)
        assert paired_inputs == values
        assert paired_outputs == dict(expected)
    else:
        assert list(enumerate(result.get_list())) == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_member_union_executes() -> None:
    """A union within one collection is a single member contract, unlike a union of whole collections."""
    outputs, node = _launch(parallel_maps.map_member_union, {'values': [1, 'two']}, serialized=True)
    assert node.is_finished_ok
    assert outputs['result'].get_list() == ['1', 'two']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_downstream_chaining_executes() -> None:
    """A mapped container feeds a downstream task unchanged."""
    original: DataList[Int] = DataList([Int(1), Int(2), Int(3)])
    outputs, node = run_get_node(parallel_maps.map_chained, values=original)
    assert node.is_finished_ok
    assert outputs['result'].value == 9
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert 'total' in calls
    assert calls['total'].inputs.values.uuid == calls['map_increment_collect'].outputs.result.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(parallel_maps.map_keyword, id='keywords'),
        pytest.param(parallel_maps.map_mixed_binding, id='positional-then-keyword'),
    ],
)
def test_map_keyword_executes(declaration: GraphHandle) -> None:
    """Keyword binding executes with exact values."""
    original: DataList[Int] = DataList([Int(4)])
    outputs, node = run_get_node(declaration, values=original)
    assert node.is_finished_ok
    assert [member.value for member in outputs['result']] == [5]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_provenance() -> None:
    """The graph never creates the result container; the collector calculation does."""
    original: DataList[Int] = DataList([Int(1), Int(2)])
    outputs, node = run_get_node(parallel_maps.map_list, values=original)
    assert node.is_finished_ok
    result = outputs['result']
    assert isinstance(result, DataList)
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'map_increment_0', 'map_increment_1', 'map_increment_collect'}
    collected = calls['map_increment_collect'].outputs.result
    assert isinstance(collected, DataList)
    assert [member.value for member in collected] == [2, 3]
    assert result.uuid == collected.uuid
    collector = calls['map_increment_collect']
    assert isinstance(collector, TaskNode)
    assert collector.process_label == 'collect_list'
    assert result.creator == collector
    for index, member in enumerate(collected):
        child_output = calls[f'map_increment_{index}'].outputs.result
        assert collector.inputs[f'item_{index}'].uuid == child_output.uuid
        assert member.uuid != child_output.uuid
        assert member.value == child_output.value


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_mapping_provenance() -> None:
    """The mapping collector creates the result mapping from per-key outputs."""
    original: DataDict[Int] = DataDict({'b': Int(1), 'a': Int(2)})
    outputs, node = run_get_node(parallel_maps.map_mapping, values=original)
    assert node.is_finished_ok
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'map_increment_0', 'map_increment_1', 'map_increment_collect'}
    collector = calls['map_increment_collect']
    assert collector.process_label == 'collect_dict'
    assert {key: member.value for key, member in collector.outputs.result.items()} == {'b': 2, 'a': 3}
    assert {key: member.value for key, member in outputs['result'].items()} == {'b': 2, 'a': 3}
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_nested_graph_provenance() -> None:
    """Mapped nested graphs run as child graphs per element under one collector."""
    original: DataList[Int] = DataList([Int(1), Int(2)])
    outputs, node = run_get_node(parallel_maps.map_nested, values=original)
    assert node.is_finished_ok
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert set(calls) == {'map_add_one_0', 'map_add_one_1', 'map_add_one_collect'}
    assert all(child.is_finished_ok for child in calls.values())
    assert [member.value for member in outputs['result']] == [2, 3]
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []


_STR_FOR_INT = (
    "Error occurred validating port 'inputs.x': value 'x' is not of the right type. "
    "Got '<class 'aiida.orm.nodes.data.str.Str'>', expected '(<class 'int'>,)'"
)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, values, message',
    [
        pytest.param(
            parallel_maps.map_list,
            lambda: DataList([Int(1), Str('two')]),
            f'map `map_increment` item `map_increment_1` has invalid inputs: {_STR_FOR_INT}',
            id='list',
        ),
        pytest.param(
            parallel_maps.map_mapping,
            lambda: DataDict({'b': Int(1), 'a': Str('two')}),
            f'map `map_increment` item `map_increment_1` (key `a`) has invalid inputs: {_STR_FOR_INT}',
            id='dict',
        ),
        pytest.param(
            parallel_maps.map_nested,
            lambda: DataList([Int(1), Str('two')]),
            f'map `map_add_one` item `map_add_one_1` has invalid inputs: {_STR_FOR_INT}',
            id='child-graph',
        ),
        pytest.param(
            parallel_maps.map_nonnegative_chain,
            lambda: DataList([Int(1), Int(-1)]),
            'map `map_nonnegative_chain` item `map_nonnegative_chain_1` has invalid inputs: '
            "Error occurred validating port 'inputs.x': x must be nonnegative",
            id='workchain',
        ),
    ],
)
def test_map_invalid_item_dispatches_no_item(
    declaration: GraphHandle, values: t.Callable[[], DataList | DataDict], message: str
) -> None:
    """An item the callee rejects excepts the graph, naming the item, before any item is dispatched."""
    with pytest.raises(GraphValidationError) as excinfo:
        run_get_node(declaration, values=values())
    assert str(excinfo.value) == message
    graph_node = orm.QueryBuilder().append(orm.GraphNode).one()[0]
    assert graph_node.is_excepted
    assert graph_node.base.links.get_outgoing(link_type=LinkType.CALL).all() == []


def _map_launch(declaration: GraphHandle, values: DataList) -> GraphProcess:
    """Instantiate a map graph process on the default runner without running it."""
    return t.cast(GraphProcess, GraphProcess(inputs=declaration.get_launch_inputs(values=values)))


def _mapped_port(declaration: GraphHandle) -> InputPort:
    """Return the input port of the task class mapped by a graph's single map."""
    (step,) = declaration.build().steps
    assert isinstance(step, MapCall)
    assert isinstance(step.callee, TaskIR)
    port = step.callee.process_class.spec().inputs['x']
    assert isinstance(port, InputPort)
    return port


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_item_validator_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each item is validated once, before launch, and the items dispatch in order."""
    validated: list[int] = []

    def record(value: Int, port: InputPort) -> str | None:
        validated.append(value.value)
        return parallel_maps.reject_negative(value, port)

    process = _map_launch(parallel_maps.map_nonnegative_chain, DataList([Int(3), Int(1)]))
    monkeypatch.setattr(_mapped_port(parallel_maps.map_nonnegative_chain), 'validator', record)
    outputs = process.execute()
    assert process.node.is_finished_ok
    assert validated == [3, 1]
    calls = process.node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert calls['map_nonnegative_chain_0'].pk < calls['map_nonnegative_chain_1'].pk
    assert [member.value for member in outputs['result']] == [4, 2]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_item_infrastructure_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error other than an input rejection keeps its type and message."""

    def unavailable(value: Int, port: InputPort) -> str | None:
        raise OSError('validator service unavailable')

    process = _map_launch(parallel_maps.map_nonnegative_chain, DataList([Int(1)]))
    monkeypatch.setattr(_mapped_port(parallel_maps.map_nonnegative_chain), 'validator', unavailable)
    with pytest.raises(OSError, match=r'^validator service unavailable$'):
        process.execute()
    process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_failed_submission_closes_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner rejecting an item closes it and every unsubmitted item."""
    process = _map_launch(parallel_maps.map_list, DataList([Int(1), Int(2)]))
    attempted: list[Process] = []
    closed: list[Process] = []
    close = _PreparedProcess.close

    def unavailable(child: Process) -> ProcessNode:
        attempted.append(child)
        raise OSError('runner unavailable')

    def record_close(prepared: _PreparedProcess) -> None:
        closed.append(prepared._process)
        close(prepared)

    monkeypatch.setattr(process.runner, 'submit', unavailable)
    monkeypatch.setattr(_PreparedProcess, 'close', record_close)
    with pytest.raises(OSError, match=r'^runner unavailable$'):
        process.execute()
    process.close()
    assert len(closed) == 2
    assert attempted == closed[-1:]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_identity_graph_over_native_members_executes() -> None:
    """A pass-through graph maps native members, which arrive as fresh nodes."""
    outputs, node = run_get_node(parallel_maps.map_identity_typed, values=[1, 2])
    assert node.is_finished_ok
    assert isinstance(outputs['result'], orm.List)
    assert outputs['result'].get_list() == [1, 2]


@pytest.mark.parametrize(
    'declaration, name, port',
    [
        pytest.param(parallel_maps.map_identity_owned, 'identity', 'x', id='direct'),
        pytest.param(parallel_maps.map_nested_identity_owned, 'nested_identity', 'x', id='nested'),
    ],
)
def test_map_identity_graph_over_owned_members_rejected(declaration: GraphHandle, name: str, port: str) -> None:
    """A graph returning its owned member unchanged is rejected when the graph is built."""
    with pytest.raises(GraphLanguageError) as excinfo:
        declaration.build()
    reason = (
        '`DataList` and `DataDict` members stay owned by their container, and processes cannot return one; '
        f'`{name}` returns its input `{port}` unchanged; '
        'compute a new value in the graph, or map over a `list[T]` or `dict[str, T]` instead'
    )
    assert reason in str(excinfo.value)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_multi_step_graph_provenance() -> None:
    """A mapped multi-step graph returns the collector-created container without creating data."""
    original: DataList[Int] = DataList([Int(1), Int(2)])
    outputs, node = run_get_node(parallel_maps.map_two_step, values=original)
    assert node.is_finished_ok
    assert node.base.links.get_outgoing(link_type=LinkType.CREATE).all() == []
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert {label: child.is_finished_ok for label, child in calls.items()} == {
        'map_two_step_0': True,
        'map_two_step_1': True,
        'map_two_step_collect': True,
    }
    assert calls['map_two_step_collect'].outputs.result.uuid == outputs['result'].uuid


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, values, label, position, problem, status',
    [
        pytest.param(
            parallel_maps.map_fails,
            lambda: DataList([Int(1), Int(2), Int(3)]),
            'map_explode_on_two',
            '',
            'did not finish successfully',
            [True, False, True],
            id='list-item-fails',
        ),
        pytest.param(
            parallel_maps.map_fails_mapping,
            lambda: DataDict({'c': Int(1), 'b': Int(2), 'a': Int(3)}),
            'map_explode_on_two',
            'key `b`, ',
            'did not finish successfully',
            [True, False, True],
            id='dict-item-fails',
        ),
        pytest.param(
            parallel_maps.map_optional_output,
            lambda: DataList([Int(1), Int(2), Int(3)]),
            'map_maybe_increment',
            '',
            'did not finish successfully',
            [True, False, True],
            id='optional-output-omitted',
        ),
        pytest.param(
            parallel_maps.map_missing_workchain_output,
            lambda: DataList([Int(1), Int(2), Int(3)]),
            'map_drop_second_chain',
            '',
            "finished without its declared outputs ['result']",
            [True, True, True],
            id='workchain-output-missing',
        ),
        pytest.param(
            parallel_maps.map_mistyped_workchain_output,
            lambda: DataList([Int(1), Int(2), Int(3)]),
            'map_mistype_second_chain',
            '',
            'returned `Str` for port `result`, expected `Int`',
            [True, True, True],
            id='workchain-output-mistyped',
        ),
    ],
)
def test_map_item_failure_report(
    declaration: GraphHandle,
    values: t.Callable[[], DataList | DataDict],
    label: str,
    position: str,
    problem: str,
    status: list[bool],
) -> None:
    """The graph reports only the failing item, by label, key, and pk, and never collects."""
    outputs, node = run_get_node(declaration, values=values())
    assert (outputs, node.exit_status) == ({}, 400)
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert {name: child.is_finished_ok for name, child in calls.items()} == {
        f'{label}_{index}': ok for index, ok in enumerate(status)
    }
    logs = Log.collection.get_logs_for(node)
    reports = [log.message.split(']: ', 1)[1] for log in logs if '|_finish]' in log.message]
    assert reports == [f'map `{label}` item `{label}_1` ({position}pk {calls[f"{label}_1"].pk}) {problem}']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_parallel_map_direct_call_fails() -> None:
    """Calling `parallel_map` outside a graph body names the authoring fix."""
    with pytest.raises(GraphLanguageError) as excinfo:
        parallel_map(parallel_maps.increment, DataList([Int(1)]))
    assert str(excinfo.value) == (
        '`parallel_map` declares a fan-out inside a `@graph` body and never runs directly; '
        'call it with a unary `@task` or `@graph` and a collection wire on one line, '
        'for example `mapped = parallel_map(increment, values)`.'
    )


def test_parallel_map_module_not_shadowed() -> None:
    """The module defining `parallel_map` stays reachable as a package attribute beside the function."""
    from aiida.engine.processes import graphs

    module = getattr(graphs, parallel_map.__module__.rpartition('.')[2])
    assert inspect.ismodule(module)
    assert module.parallel_map is parallel_map


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_wrong_collection_type_rejected() -> None:
    """An integer where a container is declared fails validation instead of iterating."""
    with pytest.raises(GraphValidationError) as excinfo:
        run_get_node(parallel_maps.map_list, values=Int(1))
    assert str(excinfo.value) == (
        "Error occurred validating port 'inputs.values': value 'values' is not of the right type. "
        "Got '<class 'aiida.orm.nodes.data.int.Int'>', "
        "expected '(<class 'aiida.orm.nodes.data.container.DataList'>,)'"
    )


_NOT_A_NAME = 'maps apply a registered declaration per element; pass a `@task` or `@graph` by name instead.'
_CONFIGURED = (
    'maps name their items after the mapped declaration and wire only the element; '
    'pass the `@task` or `@graph` itself, without `bind()` or `partial()`, instead'
)
_SINGLE_OUTPUT = (
    'maps collect one output per element into the result container, so the callable returns exactly one value; '
)
_PLAIN_VALUE = (
    'maps iterate a stored collection, and literals, expression results, and helper results are plain values; '
    'pass a `list[T]`, `dict[str, T]`, `DataList`, or `DataDict` graph input or task output instead'
)
_UNTYPED_NATIVE = (
    'native members are checked against the mapped input only through their declared type, '
    'so an unparameterized native collection would feed them unchecked; '
    'annotate the collection as `list[T]` or `dict[str, T]` instead'
)
_COLLECTION_UNION = (
    'maps check every member against one collection contract, so a union of whole collections, '
    'including an optional one, cannot drive them; '
    'annotate a single collection type or normalize the value in a task before mapping instead'
)
_LOWERING_REASON = re.compile(r'^[^\n]*?:\d+:\d+: \S+: (?P<reason>[^\n]*)\n')


@pytest.mark.parametrize(
    'declaration, reason',
    [
        pytest.param(
            parallel_maps.map_two_inputs,
            'maps wire one element into one input, so the callable takes exactly one input; '
            '`two_inputs` must declare exactly one input (a data port, not a namespace)',
            id='non-unary',
        ),
        pytest.param(
            parallel_maps.map_pair_outputs,
            f'{_SINGLE_OUTPUT}`pair_outputs` must declare a single output; '
            'map a unary task or graph with one output instead',
            id='multi-output',
        ),
        pytest.param(
            parallel_maps.map_no_output,
            f'{_SINGLE_OUTPUT}`no_output` must declare a single output; '
            'map a unary task or graph with one output instead',
            id='no-output',
        ),
        pytest.param(
            parallel_maps.map_plain_function,
            'built-ins run as plain Python with no record kept; '
            "built-in 'len' cannot run here; wrap it in a task instead",
            id='built-in',
        ),
        pytest.param(
            parallel_maps.map_unknown,
            "calls must name an importable declaration; unknown name 'not_a_task'; check the spelling instead",
            id='unknown',
        ),
        pytest.param(
            parallel_maps.map_helper,
            'helpers run as plain Python without a child process, so maps cannot dispatch them; '
            'map `helper_increment` as a task without `helper=True` instead',
            id='helper',
        ),
        pytest.param(parallel_maps.map_bound, _CONFIGURED, id='bind'),
        pytest.param(parallel_maps.map_partial, _CONFIGURED, id='partial'),
        pytest.param(parallel_maps.map_bound_inline, _NOT_A_NAME, id='bind-expression'),
        pytest.param(parallel_maps.map_lambda, _NOT_A_NAME, id='lambda'),
        pytest.param(
            parallel_maps.map_calcjob,
            '`CalcJob` tasks declare execution inputs and several outputs, so `add_calc` is not unary; '
            'wrap the call in a `@graph` with one input and map that graph, '
            "configuring the call under `runtime_config={'map_<graph>': {'add_calc': {...}}}` instead",
            id='calcjob',
        ),
        pytest.param(parallel_maps.map_literal, _PLAIN_VALUE, id='literal-collection'),
        pytest.param(parallel_maps.map_slice, _PLAIN_VALUE, id='slice-collection'),
        pytest.param(parallel_maps.map_comprehension, _PLAIN_VALUE, id='comprehension-collection'),
        pytest.param(parallel_maps.map_helper_collection, _PLAIN_VALUE, id='helper-collection'),
        pytest.param(
            parallel_maps.map_namespace,
            'maps iterate a stored collection, and a namespace holds several values; '
            'pass a `list[T]`, `dict[str, T]`, `DataList`, or `DataDict` graph input or task output instead',
            id='namespace-collection',
        ),
        pytest.param(
            parallel_maps.map_result_task,
            '`parallel_map` cannot map `undeclared_error` yet: it declares failures with `Result`; '
            'map a task without declared failures instead',
            id='result-task',
        ),
        pytest.param(
            parallel_maps.map_mixed_return,
            'maps over a native collection expose one result kind, so `either_int_or_node` cannot return '
            'a mix of native values and ORM nodes; declare one return kind or map over an owned container instead',
            id='mixed-return',
        ),
        pytest.param(
            parallel_maps.map_unresolved_return,
            'maps over a native collection infer the result from the declared return of `untyped_return`, '
            'which is not declared as a native or ORM type; annotate its return or map over an owned container instead',
            id='unresolved-return',
        ),
        pytest.param(parallel_maps.map_untyped_native_list, _UNTYPED_NATIVE, id='untyped-native-list'),
        pytest.param(parallel_maps.map_untyped_native_mapping, _UNTYPED_NATIVE, id='untyped-native-mapping'),
        pytest.param(parallel_maps.map_native_list_union, _COLLECTION_UNION, id='same-kind-union'),
        pytest.param(parallel_maps.map_owned_native_union, _COLLECTION_UNION, id='owned-native-union'),
        pytest.param(parallel_maps.map_cross_kind_union, _COLLECTION_UNION, id='cross-kind-union'),
        pytest.param(parallel_maps.map_optional_collection, _COLLECTION_UNION, id='optional-collection'),
        pytest.param(parallel_maps.map_noncollection_union, _COLLECTION_UNION, id='noncollection-union'),
        pytest.param(parallel_maps.map_unknown_union_alternative, _COLLECTION_UNION, id='unknown-union-alternative'),
        pytest.param(parallel_maps.map_union_output, _COLLECTION_UNION, id='task-output-union'),
        pytest.param(
            parallel_maps.map_bad_collection,
            'maps iterate collections element by element, so the collection contract must name its kind; '
            'annotate the collection as `list[T]`, `dict[str, T]`, `DataList`, or `DataDict` instead',
            id='scalar-collection',
        ),
        pytest.param(
            parallel_maps.map_missing_collection,
            'maps apply one callable to one collection, and `values` is missing; call `parallel_map(func, values)`',
            id='missing-collection',
        ),
        pytest.param(
            parallel_maps.map_too_many,
            'maps apply one callable to one collection; call `parallel_map(func, values)` instead',
            id='extra-argument',
        ),
        pytest.param(
            parallel_maps.map_spread,
            'inputs wire by name, so spreading hides which is which; pass `func` and `values` explicitly instead',
            id='spread',
        ),
        pytest.param(
            parallel_maps.map_func_twice,
            '`func` is given twice, positionally and by keyword; pass it once instead',
            id='func-twice',
        ),
        pytest.param(
            parallel_maps.map_unknown_keyword,
            '`parallel_map` takes `func` and `values`, not `value`; call `parallel_map(func, values)`',
            id='unknown-keyword',
        ),
        pytest.param(
            parallel_maps.map_shadowed_by_input,
            "a name cannot be both a wire and a declaration; 'parallel_map' is also used as a result name; "
            'rename one of them instead',
            id='shadowed-by-input',
        ),
    ],
)
def test_map_invalid_declarations_rejected(declaration: GraphHandle, reason: str) -> None:
    """Unsupported maps fail at lowering with an actionable message."""
    with pytest.raises(GraphLanguageError) as excinfo:
        declaration.build()
    match = _LOWERING_REASON.match(str(excinfo.value))
    assert match is not None, str(excinfo.value)
    assert match['reason'] == reason


@pytest.mark.parametrize(
    'callee, reason',
    [
        pytest.param(
            parallel_maps.two_inputs,
            'maps wire one element into one input, so the callable takes exactly one input; '
            'the callable of map `map_increment` must declare exactly one input (a data port, not a namespace).',
            id='non-unary',
        ),
        pytest.param(
            parallel_maps.pair_outputs,
            'maps collect one output per element into the result container, so the callable returns exactly one '
            'value; the callable of map `map_increment` must declare a single output; '
            'map a unary task or graph with one output instead.',
            id='multi-output',
        ),
    ],
)
def test_serialized_map_callee_shape_rejected(callee: t.Any, reason: str) -> None:
    """A deserialized map whose callable is not unary with one output fails graph validation."""
    data = parallel_maps.map_list.build().to_dict()
    (step,) = data['tasks']
    step['spec'] = TaskIR.from_process(callee).to_dict()
    with pytest.raises(GraphTypeCheckError) as excinfo:
        GraphIR.from_dict(data)
    assert str(excinfo.value) == reason


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, name, call',
    [
        pytest.param(parallel_maps.map_list, 'map_increment', TaskCall, id='task'),
        pytest.param(parallel_maps.map_nested, 'map_add_one', GraphCall, id='graph'),
    ],
)
def test_scheduler_dispatches_all_items_before_waiting(
    declaration: GraphHandle, name: str, call: type[TaskCall | GraphCall]
) -> None:
    """One scheduling step fans out to every item as a concurrent call before any completion."""
    original: DataList[Int] = DataList([Int(1), Int(2), Int(3)])
    template = declaration.build()
    map_id = template.step(name).id
    state = GraphRun(template, given={'values': original})
    step = state.step()
    assert [(start.call_link_label, type(start.step), start.step.parallel) for start in step.starts] == [
        (f'{name}_0', call, True),
        (f'{name}_1', call, True),
        (f'{name}_2', call, True),
    ]
    items = (((map_id, 0),), ((map_id, 1),), ((map_id, 2),))
    assert tuple(start.key for start in step.starts) == items
    assert {name: run.items for name, run in state.maps.items()} == {map_id: items}
    assert state.pending == {}
    # No collector runs before every item completes.
    assert map_id not in state.instances


@pytest.mark.parametrize(
    'declaration, parallel',
    [
        pytest.param(parallel_maps.map_list, False, id='sequential-block'),
        pytest.param(parallel_maps.map_in_dataflow, True, id='dataflow-block'),
    ],
)
def test_map_collector_inherits_dataflow_placement(declaration: GraphHandle, parallel: bool) -> None:
    """The map step, which dispatches its collector, is concurrent only inside a `dataflow()` block."""
    step = declaration.build().step('map_increment')
    assert isinstance(step, MapCall)
    assert step.parallel is parallel


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_avoids_placement_name_collisions() -> None:
    """Items and the collector avoid ordinary placements named like the default labels."""
    original: DataList[Int] = DataList([Int(1), Int(2)])
    outputs, node = run_get_node(parallel_maps.map_avoids_placement_names, values=original, x=10)
    assert node.is_finished_ok
    assert [member.value for member in outputs['result']] == [2, 3]
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert calls['map_increment_0'].outputs.result.value == 110
    assert calls['map_increment_collect'].outputs.result.value == 1110
    assert set(calls) == {
        'map_increment_0',
        'map_increment_collect',
        'map_increment_0_map',
        'map_increment_1',
        'map_increment_collect_map',
    }
    assert [member.value for member in calls['map_increment_collect_map'].outputs.result] == [2, 3]


@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_collector_skips_every_taken_fallback() -> None:
    """The collector label keeps extending its fallback suffix until no placement holds it."""
    outputs, node = run_get_node(parallel_maps.map_avoids_collector_fallbacks, values=DataList([Int(1)]), x=10)
    assert node.is_finished_ok
    calls: dict[str, ProcessNode] = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    assert {label: type(child.outputs.result).__name__ for label, child in calls.items()} == {
        'map_increment_collect': 'Int',
        'map_increment_collect_map': 'Int',
        'map_increment_0': 'Int',
        'map_increment_collect_map_map': 'DataList',
    }
    assert [member.value for member in outputs['result']] == [2]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, values, keys',
    [
        pytest.param(parallel_maps.map_list, lambda: DataList([Int(1), Int(2)]), None, id='list'),
        pytest.param(parallel_maps.map_mapping, lambda: DataDict({'b': Int(1), 'a': Int(2)}), ['b', 'a'], id='dict'),
        pytest.param(parallel_maps.map_typed_list, lambda: [1, 2], None, id='typed-list'),
        pytest.param(parallel_maps.map_typed_mapping, lambda: {'b': 1, 'a': 2}, ['b', 'a'], id='typed-dict'),
    ],
)
def test_scheduler_checkpoint_restores_expansion(
    declaration: GraphHandle, values: t.Callable[[], t.Any], keys: list[str] | None
) -> None:
    """Checkpointing between fan-out and completion resumes without redispatching, keeping dictionary keys."""
    state = GraphRun(declaration.build(), given={'values': values()})
    first, second = (start.key for start in state.step().starts)
    _, first_node = parallel_maps.increment.run_get_node(x=1)
    _, second_node = parallel_maps.increment.run_get_node(x=2)
    assert first_node.pk is not None and second_node.pk is not None
    state.started(first, first_node.pk)
    state.started(second, second_node.pk)
    restored = GraphRun.from_dict(state.graph, state.given, state.to_dict())
    assert restored.step().starts == []
    restored.completed(second, second_node.pk)
    restored.completed(first, first_node.pk)
    step = restored.step()
    assert [start.call_link_label for start in step.starts] == ['map_increment_collect']
    expected: dict[str, t.Any] = {'item_0': first_node.outputs.result, 'item_1': second_node.outputs.result}
    if keys is not None:
        expected['keys'] = keys
    assert step.starts[0].inputs == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.usefixtures('aiida_profile_clean')
def test_map_problems_cache_reset_when_map_begins_again() -> None:
    """A map begun again for the same step does not reuse the previous run's cached problems."""
    template = parallel_maps.map_list.build()
    map_step = next(step for step in template.steps if isinstance(step, MapCall))
    state = GraphRun(template, given={'values': DataList([Int(1), Int(2)])})
    first, second = (start.key for start in state.step().starts)
    _, ok_node = parallel_maps.increment.run_get_node(x=1)
    with pytest.raises(ValueError, match='deliberately failed'):
        run_get_node(parallel_maps.explode_on_two, x=2)
    bad_node = max((row[0] for row in orm.QueryBuilder().append(TaskNode).all()), key=lambda node: node.pk or 0)
    assert ok_node.pk is not None and bad_node.pk is not None and not bad_node.is_finished_ok
    state.started(first, ok_node.pk)
    state.started(second, bad_node.pk)
    state.completed(first, ok_node.pk)
    state.completed(second, bad_node.pk)
    assert map_step.id in state.failed
    # Simulate the collapsed previous iteration, then begin the map again for the same step.
    state.done = {}
    state.dispatched = {}
    state._begin_map(map_step, {'collection': DataList([Int(3)])}, _Step())
    (item_key,) = state.maps[map_step.id].items
    _, next_node = parallel_maps.increment.run_get_node(x=3)
    assert next_node.pk is not None
    state.started(item_key, next_node.pk)
    state.completed(item_key, next_node.pk)
    assert [start.call_link_label for start in state.step().starts] == ['map_increment_collect']
    assert map_step.id not in state.failed


def test_map_given_other_collection_kind_fails() -> None:
    """A run handed a collection of another kind than the map was lowered for fails before dispatching."""
    state = GraphRun(parallel_maps.map_list.build(), given={'values': DataDict({'a': Int(1)})})
    with pytest.raises(GraphRuntimeError) as excinfo:
        state.step()
    assert str(excinfo.value) == (
        'map `map_increment` iterates a list collection (`DataList`, `List` or `list`) but received `DataDict`.'
    )


def test_serialized_map_unknown_container_rejected() -> None:
    """A deserialized map over an unknown container kind fails on construction."""
    data = parallel_maps.map_list.build().to_dict()
    (step,) = data['tasks']
    step['container'] = 'set'
    with pytest.raises(GraphTypeCheckError) as excinfo:
        GraphIR.from_dict(data)
    assert str(excinfo.value) == 'maps collect `list` or `dict` containers, not `set`.'


def _run_start(start: _Start) -> int:
    """Run one scheduled start in-process and return its node pk."""
    if isinstance(start.step, MapCall):
        _, node = run_get_node(map_collector(start.step.container, start.step.native_result), **start.inputs)
    else:
        assert isinstance(start.step, TaskCall)
        _, node = run_get_node(start.step.spec.process_class, **start.inputs)
    assert node.pk is not None
    return node.pk


def _loop_body_map_run() -> GraphRun:
    """Return the run state of a map inside a loop body that iterates twice."""
    template = map_regions.map_task_in_loop.build()
    return GraphRun(template, given={'values': DataList([Int(1), Int(2)]), 'flag': True, 'value': 2})


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_body_map_checkpoint_resumes_without_redispatch() -> None:
    """A checkpoint taken while a loop-body map is in flight restores its items without redispatching them."""
    state = _loop_body_map_run()
    starts = state.step().starts
    while not any('iteration_0__map_double_' in start.call_link_label for start in starts):
        assert starts, 'the loop-body map never started'
        for start in starts:
            pk = _run_start(start)
            state.started(start.key, pk)
            state.completed(start.key, pk)
        starts = state.step().starts
    for start in starts:
        state.started(start.key, _run_start(start))
    snapshot = state.to_dict()
    restored = GraphRun.from_dict(state.graph, state.given, snapshot)
    assert restored.step().starts == []
    assert restored.to_dict() == snapshot


@pytest.mark.usefixtures('aiida_profile_clean')
def test_finished_loop_iterations_forget_map_items() -> None:
    """Finished loop iterations drop the records of their map items from the run state."""
    state = _loop_body_map_run()
    while starts := state.step().starts:
        for start in starts:
            pk = _run_start(start)
            state.started(start.key, pk)
            state.completed(start.key, pk)
    snapshot = state.to_dict()
    assert snapshot['iterations'] == {'1': 2}
    assert [key for key, _ in snapshot['done'] if len(key) > 1] == []
