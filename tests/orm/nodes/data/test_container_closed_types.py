###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Check that storage, plugin loading and queries agree on the supported container types."""

import pytest

from aiida.common.exceptions import IntegrityError, MissingEntryPointError
from aiida.orm import CalculationNode, Data, DataContainer, DataDict, DataList, Int, QueryBuilder, load_node

pytestmark = pytest.mark.usefixtures('aiida_profile_clean')


def test_storage_mapping_matches_orm_types():
    """The shared storage mapping agrees with the concrete ORM ``node_type`` strings (no drift)."""
    from aiida.storage import ownership as ownership_contract

    assert DataList.class_node_type == ownership_contract.LIST_NODE_TYPE
    assert DataDict.class_node_type == ownership_contract.DICT_NODE_TYPE
    assert ownership_contract.CONTAINER_NODE_TYPES == frozenset({DataList.class_node_type, DataDict.class_node_type})
    assert ownership_contract.container_kind_for(DataList.class_node_type) == 'list'
    assert ownership_contract.container_kind_for(DataDict.class_node_type) == 'dict'
    assert not ownership_contract.is_container_node_type(Data.class_node_type)
    assert ownership_contract.is_ownable_node_type(DataList.class_node_type)


@pytest.mark.parametrize('container_class', [DataList, DataDict])
def test_container_uses_standard_backend_node(backend, container_class):
    """Both concrete container types use the same backend entity as leaf data, before and after storage."""
    container = container_class()
    node_class = type(Int(1).backend_entity)
    assert type(container.backend_entity) is node_class

    container.store()
    assert type(backend.nodes.get(container.pk)) is node_class
    reloaded = load_node(container.pk)
    assert type(reloaded) is container_class
    assert type(reloaded.backend_entity) is node_class


def test_class_loading_resolves_closed_set():
    """Stored container types load as their concrete classes."""
    from aiida.orm.utils.node import load_node_class

    assert load_node_class(DataList.class_node_type) is DataList
    assert load_node_class(DataDict.class_node_type) is DataDict


def test_missing_container_entry_point_raises(monkeypatch):
    """Loading a container with a missing entry point must not fall back to plain Data."""
    from aiida.orm.utils.node import load_node_class
    from aiida.plugins import entry_point

    def load_missing_entry_point(group: str, name: str):
        msg = f'Missing entry point {group}:{name}'
        raise MissingEntryPointError(msg)

    monkeypatch.setattr(entry_point, 'load_entry_point', load_missing_entry_point)
    with pytest.raises(MissingEntryPointError, match=r'aiida\.data:core\.data_list'):
        load_node_class(DataList.class_node_type)


def test_data_container_cannot_be_instantiated():
    """Construction requires choosing a concrete container type."""
    with pytest.raises(TypeError, match='abstract class DataContainer'):
        DataContainer()  # type: ignore[abstract]


def test_backend_store_rejected_for_containers():
    """Container rows cannot be stored outside a subtree transaction."""
    container = DataList([Int(1)])
    with pytest.raises(IntegrityError, match='use `store_container_subtree`'):
        container.backend_entity.store()
    with pytest.raises(IntegrityError, match='active subtree transaction'):
        container.backend_entity.store_container()
    container.store()
    assert container.is_stored


def test_whole_container_link_via_public_api():
    """A stored container accepts an incoming provenance link from a regular node via public API."""
    from aiida.common.links import LinkType

    container = DataList([Int(1)])
    container.store()
    calc = CalculationNode().store()
    container.base.links.add_incoming(calc, link_type=LinkType.CREATE, link_label='result')
    incoming = container.base.links.get_incoming(link_type=LinkType.CREATE).all()
    assert len(incoming) == 1
    assert incoming[0].node.uuid == calc.uuid


def test_querybuilder_base_and_concrete_results():
    """``Data`` includes containers; ``DataContainer`` matches only the concrete containers."""
    leaf = Int(1)
    leaf.store()
    listed = DataList([Int(2)])
    listed.store()
    mapping = DataDict({'a': Int(3)})
    mapping.store()
    pks = {leaf.pk, listed.pk, mapping.pk}

    def _pks(cls, subclassing=True):
        builder = QueryBuilder().append(cls, filters={'id': {'in': sorted(pks)}}, subclassing=subclassing)
        return {node.pk for node in builder.all(flat=True)}

    assert _pks(Data) == pks
    assert _pks(DataContainer) == {listed.pk, mapping.pk}
    by_type = QueryBuilder().append(entity_type='data.container.DataContainer.', filters={'id': {'in': sorted(pks)}})
    assert {node.pk for node in by_type.all(flat=True)} == {listed.pk, mapping.pk}
    assert _pks(DataList) == {listed.pk}
    assert _pks(DataDict) == {mapping.pk}
    # Exact (non-subclassing) queries still match the concrete stored type strings.
    assert _pks(DataList, subclassing=False) == {listed.pk}
    assert _pks(DataDict, subclassing=False) == {mapping.pk}
    # Reloading through the closed dispatch preserves concrete types.
    assert isinstance(load_node(listed.pk), DataList)
    assert isinstance(load_node(mapping.pk), DataDict)
