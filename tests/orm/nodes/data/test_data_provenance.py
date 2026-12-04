###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Regression tests for data queries and container behavior at provenance boundaries."""

import pytest

from aiida.common.exceptions import IncompatibleStorageSchema
from aiida.orm import (
    CalcJobNode,
    Data,
    DataContainer,
    DataDict,
    DataList,
    Dict,
    Int,
    QueryBuilder,
    Str,
)


def test_load_node_class():
    """Type-string resolution keeps legacy strings."""
    from aiida.orm.utils.node import load_node_class

    assert load_node_class(DataList.class_node_type) is DataList
    assert load_node_class(DataDict.class_node_type) is DataDict
    assert load_node_class('data.Data.') is Data
    assert load_node_class('data.core.int.Int.') is Int
    # The removed ``Code`` plugin still raises instead of silently falling back.
    with pytest.raises(IncompatibleStorageSchema):
        load_node_class('data.core.code.Code.')
    # Unknown ``data.`` type strings keep the legacy ``Data`` fallback without warning.
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter('error')
        assert load_node_class('data.core.unknown.Unknown.') is Data


def test_querybuilder_data_includes_containers(aiida_profile_clean):
    """``Data`` matches all data nodes and ``DataContainer`` matches only containers."""
    Int(1).store()
    DataList([Int(2)]).store()
    DataDict({'a': Int(3)}).store()

    # Owned members are ``DbNode`` rows too, so they match data queries as well: one standalone ``Int`` plus
    # two containers plus their two owned ``Int`` members.
    assert QueryBuilder().append(Data).count() == 5
    containers = QueryBuilder().append(DataContainer, project='*').all(flat=True)
    assert len(containers) == 2
    assert {type(node) for node in containers} == {DataList, DataDict}
    assert QueryBuilder().append(DataList).count() == 1
    assert QueryBuilder().append(DataDict).count() == 1
    assert QueryBuilder().append(DataList, subclassing=False).count() == 1
    assert {type(node) for (node,) in QueryBuilder().append(Data, project='*').all()} == {
        Int,
        DataList,
        DataDict,
    }
    # Stored type strings are unchanged legacy identifiers.
    assert DataList.class_node_type == 'data.core.data_list.DataList.'
    assert DataDict.class_node_type == 'data.core.data_dict.DataDict.'
    assert Data.class_node_type == 'data.Data.'


def test_querybuilder_data_subclass_excludes_containers(aiida_profile_clean):
    """A ``Data`` subclass query never returns containers sharing the ``data.`` prefix."""
    Int(1).store()
    DataList([Int(2)]).store()

    # The owned ``Int`` member matches too, but no container ever matches a ``Data`` subclass query.
    assert QueryBuilder().append(Int).count() == 2
    assert {type(node) for (node,) in QueryBuilder().append(Int, project='*').all()} == {Int}
    assert QueryBuilder().append(Str).count() == 0
    assert QueryBuilder().append(Dict).count() == 0


def test_process_ports_accept_data_and_containers():
    """Process ports declared with ``Data`` accept data and containers alike."""
    from aiida.engine.processes.ports import InputPort

    port = InputPort('port', valid_type=Data)
    assert port.validate(Int(1)) is None
    assert port.validate(DataList([Int(1)])) is None
    assert port.validate(DataDict({'a': Int(1)})) is None


def test_infer_data_node_types():
    """Type inference preserves the declared data class."""
    from aiida.engine.processes.ports import _infer_node_types

    assert _infer_node_types(Data) == (Data,)
    assert _infer_node_types(Int) == (Int,)
    assert _infer_node_types(DataContainer) == (DataContainer,)
    assert _infer_node_types(DataList[Int]) == (DataList,)
    assert _infer_node_types(DataDict[Int] | Int) == (DataDict, Int)


def test_links_accept_containers():
    """Provenance link validation treats containers like data at the boundary."""
    from aiida.common.links import LinkType
    from aiida.orm.utils.links import validate_link

    source = CalcJobNode()
    target = DataList([Int(1)])
    validate_link(source, target, LinkType.CREATE, 'result')
    validate_link(target, source, LinkType.INPUT_CALC, 'input')


def test_calcfunction_container_output(aiida_profile_clean):
    """A ``calcfunction`` can return a container and the launcher-equivalent filter finds it."""
    from aiida.engine import calcfunction, run_get_node

    @calcfunction
    def make_list():
        return DataList([Int(1), Int(2)])

    results, node = run_get_node(make_list)
    assert isinstance(results, DataList)
    assert results.is_stored

    # This mirrors ``ProcessLauncher`` for finished processes: outputs are collected as data nodes.
    outputs = {
        entry.link_label: entry.node
        for entry in node.base.links.get_outgoing(node_class=Data, include_container_members=False)
    }
    assert set(outputs) == {'result'}
    assert isinstance(outputs['result'], DataList)
    assert outputs['result'].uuid == results.uuid
    # The stored container plus its two owned members are all data-node rows.
    assert QueryBuilder().append(Data).count() == 3


def test_create_links_for_nested_members():
    """Every newly created member has its own CREATE link, but only the root is an output port."""
    from aiida.common.links import LinkType
    from aiida.engine import calcfunction, run_get_node
    from aiida.orm import load_node

    @calcfunction
    def make_summary():
        return DataDict({'numbers': DataList([Int(1)])})

    summary, calculation = run_get_node(make_summary)
    numbers = summary['numbers']
    leaf = load_node(numbers[0].pk)

    for node in (summary, numbers, leaf):
        assert node.base.links.get_incoming(link_type=LinkType.CREATE).one().node == calculation
        assert node.creator == calculation
    assert set(calculation.outputs) == {'result'}


@pytest.mark.parametrize('kind', ['calculation', 'workflow'])
def test_input_links_for_nested_members(kind: str) -> None:
    """Nested containers, owned leaves, and references are dependencies, not separate ports."""
    from aiida.common.links import LinkType
    from aiida.engine import calcfunction, workfunction

    @calcfunction
    def consume(first, second):
        return Int(first[0][0].value + second[1].value)

    @workfunction
    def forward(first, second):
        return second[1]

    referenced = Int(2).store()
    container = DataList([DataList([Int(1)]), referenced])
    if kind == 'calculation':
        result, node = consume.run_get_node(container, container)
        assert result.value == 3
        link_type = LinkType.INPUT_CALC
    else:
        result, node = forward.run_get_node(container, container)
        assert result.uuid == referenced.uuid
        link_type = LinkType.INPUT_WORK

    assert set(node.inputs) == {'first', 'second'}
    assert node.inputs.first.uuid == node.inputs.second.uuid == container.uuid
    inputs = node.base.links.get_incoming(link_type=link_type).all_nodes()
    assert sorted(node.uuid for node in inputs) == sorted(
        [container.uuid, container.uuid, container[0].uuid, container[0][0].uuid, referenced.uuid]
    )


def test_workfunction_return_links_for_nested_members() -> None:
    """Returning a container links its members without adding ports or claiming creation."""
    from aiida.common.links import LinkType
    from aiida.engine import workfunction

    @workfunction
    def forward(container):
        return {'reference': container[1], 'first': container, 'second': container}

    referenced = Int(2).store()
    container = DataList([DataList([Int(1)]), referenced]).store()
    _, node = forward.run_get_node(container)

    assert set(node.outputs) == {'reference', 'first', 'second'}
    assert node.outputs.reference.uuid == referenced.uuid
    assert node.outputs.first.uuid == node.outputs.second.uuid == container.uuid
    returned = node.base.links.get_outgoing(link_type=LinkType.RETURN).all_nodes()
    assert sorted(member.uuid for member in returned) == sorted(
        [container.uuid, container.uuid, container[0].uuid, container[0][0].uuid, referenced.uuid, referenced.uuid]
    )
    assert all(member.creator is None for member in returned)


def test_container_return_links_roll_back_together() -> None:
    """An outer rollback removes both the port link and the implied member links."""
    from aiida.common.links import LinkType
    from aiida.orm import WorkFunctionNode

    container = DataList([Int(1)]).store()
    workflow = WorkFunctionNode().store()
    with pytest.raises(RuntimeError, match='roll back returns'):
        with workflow.backend.transaction():
            container.base.links.add_incoming(workflow, LinkType.RETURN, 'result')
            returned = workflow.base.links.get_outgoing(link_type=LinkType.RETURN).all_nodes()
            assert {node.uuid for node in returned} == {container.uuid, container[0].uuid}
            msg = 'roll back returns'
            raise RuntimeError(msg)

    assert workflow.base.links.get_outgoing(link_type=LinkType.RETURN).all() == []


def test_calcfunction_explicitly_cloned_member_output(aiida_profile_clean):
    """A calculation can explicitly clone an owned member as a new output."""
    from aiida.engine import calcfunction

    @calcfunction
    def take_first(container: DataList):
        return container[0].clone()

    source = DataList([Int(1), Int(2)]).store()
    result, node = take_first.run_get_node(source)

    assert result.value == 1
    assert result.uuid != source[0].uuid
    assert result.creator == node


@pytest.mark.usefixtures('aiida_profile_clean')
def test_calcfunction_accepts_owned_member_input() -> None:
    """Link the original owned node without adding its container as an input."""
    from aiida.common.links import LinkType
    from aiida.engine import calcfunction
    from aiida.tools import delete_nodes

    container = DataList([Int(1)]).store()
    member = container[0]

    @calcfunction
    def copy_input(x):
        return x.clone()

    result, calculation = copy_input.run_get_node(member)
    assert result.value == member.value
    assert calculation.inputs.x.uuid == member.uuid
    assert calculation.base.links.get_incoming(link_type=LinkType.INPUT_CALC).all_nodes() == [member]
    assert delete_nodes([container.pk]) == ({container.pk, member.pk, calculation.pk, result.pk}, False)
    assert delete_nodes([container.pk], contains_forward=False) == ({container.pk}, False)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('port', ['nested.value', 'literal__value'])
def test_calcfunction_rejects_owned_member_output(port):
    """Calculations cannot return an owned member directly, including from a nested port."""
    from aiida.common.exceptions import InvalidOperation
    from aiida.engine import calcfunction

    @calcfunction
    def first(container):
        return {port: container[0]}

    container = DataList([Int(7)]).store()
    with pytest.raises(InvalidOperation, match=r'cannot return an owned container member.*clone\(\)'):
        first(container)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_workfunction_rejects_owned_member_output():
    """Workfunctions must return the container, not an owned member."""
    from aiida.common.exceptions import InvalidOperation
    from aiida.engine import workfunction

    @workfunction
    def first(container):
        return container[0]

    container = DataList([Int(1)]).store()
    with pytest.raises(InvalidOperation, match='cannot return an owned container member'):
        first(container)
