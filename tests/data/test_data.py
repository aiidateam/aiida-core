###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
"""Tests for the draft and frozen states of :class:`aiida.data.Data`."""

import numpy as np
import pytest

from aiida import orm
from aiida.common import exceptions
from aiida.common.exceptions import ValidationError
from aiida.data import Attribute, Data, DataNode, Int, StructureData, attribute, check, validate


class Pair(Data, schema_version=1):
    """Two numbers that must differ."""

    first: Attribute[int] = attribute()
    second: Attribute[int] = attribute(default=0)

    @check
    def _check_differ(self) -> None:
        if self.first == self.second:
            raise ValidationError('the numbers must differ')


class Unregistered(Data, schema_version=1):
    value: Attribute[int] = attribute(default=0)


@pytest.fixture
def pair(register):
    register(Pair, 'test.pair')
    return Pair


def test_draft_needs_no_profile_state():
    """A draft holds its values in memory and has no node."""
    value = Int(1)
    assert value.value == 1
    with pytest.raises(exceptions.InvalidOperation, match='store'):
        value.node


def test_store_freezes_in_place():
    """Storing returns the same object, now frozen and holding its node."""
    value = Int(1)
    assert value.store() is value
    assert isinstance(value.node, DataNode)
    assert value.node.is_stored
    with pytest.raises(exceptions.ModificationNotAllowed, match=r'\.copy\(\)'):
        value.value = 2


def test_store_twice_returns_the_same_node():
    value = Int(1).store()
    node = value.node
    assert value.store().node is node


def test_frozen_containers_and_arrays_are_read_only():
    structure = StructureData(symbols=['H'], positions=[[0, 0, 0]]).store()
    with pytest.raises(exceptions.ModificationNotAllowed):
        structure.symbols.append('H')
    with pytest.raises(ValueError, match='read-only'):
        structure.positions[0, 0] = 1.0
    with pytest.raises(exceptions.ModificationNotAllowed):
        structure.append_atom('H', [1, 1, 1])


def test_copy_returns_an_independent_draft():
    stored = StructureData(symbols=['H'], positions=[[0, 0, 0]]).store()
    draft = stored.copy()
    draft.append_atom('H', [1, 1, 1])
    with pytest.raises(exceptions.InvalidOperation):
        draft.node
    assert stored.natoms == 1
    assert draft.natoms == 2
    draft.symbols.append('He')
    assert list(stored.symbols) == ['H']


def test_load_gives_raw_node_and_as_data_gives_typed_data():
    stored = Int(5).store()
    node = orm.load_node(stored.node.pk)
    assert type(node) is DataNode
    assert node.data_type == 'core.int'
    assert node.data_version == 1
    assert node.get_attribute('value') == 5
    loaded = node.as_data()
    assert isinstance(loaded, Int)
    assert loaded.value == 5
    assert loaded == stored


def test_coercion_on_assignment():
    """Assigning converts through the field's declared conversion only, and fails at the assignment."""
    structure = StructureData()
    structure.positions = [[0, 0, 0]]
    assert isinstance(structure.positions, np.ndarray)
    assert structure.positions.dtype == float
    with pytest.raises(ValidationError, match='value'):
        Int('1')
    with pytest.raises(ValidationError, match='positions'):
        structure.positions = [1, 2]


def test_assignment_keeps_a_converted_copy():
    cell = [[2.0, 0.0, 0.0], [0.0, 2.0, 0.0], [0.0, 0.0, 2.0]]
    structure = StructureData(cell=cell)
    cell[0][0] = 5.0
    assert structure.cell[0][0] == 2.0


def test_in_place_changes_are_checked_at_store():
    structure = StructureData(symbols=['H'], positions=[[0, 0, 0]])
    structure.symbols.append(1)
    with pytest.raises(ValidationError, match='symbols'):
        structure.store()


def test_unknown_field_is_refused():
    with pytest.raises(TypeError, match='no field'):
        Pair(first=1, other=2)
    value = Int(1)
    with pytest.raises(AttributeError, match='no field'):
        value.valeu = 2


def test_validate_without_storing(pair):
    with pytest.raises(ValidationError, match='differ'):
        validate(Pair(first=0))
    validate(Pair(first=1))
    with pytest.raises(ValidationError, match='not set'):
        validate(Pair())


def test_value_equality_and_hashing():
    assert Int(1) == Int(1)
    assert Int(1) != Int(2)
    first, second = Int(1).store(), Int(1).store()
    assert first.node != second.node
    assert first == second
    assert hash(first) == hash(second)
    assert first.node.content_hash == second.node.content_hash
    with pytest.raises(TypeError, match='draft'):
        hash(Int(1))
    assert Int(1) != 1


def test_store_refuses_class_without_entry_point():
    with pytest.raises(exceptions.StoringNotAllowed, match=r'aiida\.datatypes'):
        Unregistered().store()


def test_schema_version_is_required():
    with pytest.raises(TypeError, match='schema version'):

        class NoVersion(Data):
            pass


def test_field_needs_descriptor_annotation():
    with pytest.raises(TypeError, match='annotated'):

        class BadAnnotation(Data, schema_version=1):
            value: int = attribute()


def test_query_field_on_class(pair):
    Pair(first=1, second=2).store()
    Pair(first=3, second=4).store()
    builder = orm.QueryBuilder().append(DataNode, filters={'data_type': 'test.pair', **{Pair.first.backend_key: 3}})
    assert builder.count() == 1


def test_schema_is_stored_once_per_content(pair):
    first = Pair(first=1).store().node
    second = Pair(first=2).store().node
    assert first._schema == second._schema
    assert first.backend_entity.data_record.data_schema_id == second.backend_entity.data_record.data_schema_id
    assert first._schema['fields']['second']['schema'] == {'type': 'integer'}


def test_raw_node_cannot_be_created_directly():
    with pytest.raises(exceptions.StoringNotAllowed, match='Data'):
        DataNode().store()


def test_missing_plugin_names_the_data_type(legacy_node):
    node = legacy_node('test.missing', {'value': 1})
    with pytest.raises(exceptions.MissingEntryPointError, match=r'test\.missing'):
        node.as_data()
