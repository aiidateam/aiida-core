###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
"""Tests for schema versions and migrations of v3 data."""

import numpy as np
import pytest

from aiida.common import exceptions
from aiida.data import Attribute, Data, DataNode, RawContent, StructureData, attribute, migrate, migration


def _v2_structure(kinds=None, sites=None):
    """Return the attributes of a v2 ``StructureData`` node: two hydrogen atoms in a cubic cell."""
    return {
        'cell': [[2.0, 0.0, 0.0], [0.0, 2.0, 0.0], [0.0, 0.0, 2.0]],
        'pbc1': True,
        'pbc2': True,
        'pbc3': False,
        'kinds': kinds or [{'name': 'H', 'symbols': ['H'], 'weights': [1.0], 'mass': 1.00794}],
        'sites': sites
        or [{'kind_name': 'H', 'position': [0.0, 0.0, 0.0]}, {'kind_name': 'H', 'position': [0.74, 0.0, 0.0]}],
    }


def test_old_version_is_not_read_as_is(legacy_node):
    node = legacy_node('core.structure', _v2_structure())
    with pytest.raises(exceptions.DataVersionError, match=r'aiida\.data\.migrate\(node\)'):
        node.as_data()


def test_migrate_v2_structure(legacy_node):
    node = legacy_node('core.structure', _v2_structure())
    draft = migrate(node)
    assert isinstance(draft, StructureData)
    assert draft.pbc == [True, True, False]
    assert draft.symbols == ['H', 'H']
    np.testing.assert_allclose(draft.positions, [[0.0, 0.0, 0.0], [0.74, 0.0, 0.0]])
    stored = draft.store()
    assert stored.node.data_version == 1
    assert stored.node != node
    assert node.data_version == 0


@pytest.mark.parametrize(
    ('kinds', 'sites', 'match'),
    (
        ([{'name': 'H', 'symbols': ['H', 'D'], 'weights': [0.5, 0.5], 'mass': 1.5}], None, 'alloy'),
        (
            [{'name': 'H1', 'symbols': ['H'], 'weights': [1.0], 'mass': 1.00794}],
            [{'kind_name': 'H1', 'position': [0, 0, 0]}],
            'named differently',
        ),
        ([{'name': 'H', 'symbols': ['H'], 'weights': [1.0], 'mass': 2.0}], None, 'custom mass'),
    ),
)
def test_migrate_v2_structure_refuses_content_it_would_lose(legacy_node, kinds, sites, match):
    node = legacy_node('core.structure', _v2_structure(kinds, sites))
    with pytest.raises(exceptions.DataMigrationError, match=match):
        migrate(node)


class Renamed(Data, schema_version=2):
    """A class whose single field was renamed in version 2."""

    amount: Attribute[int] = attribute()

    @migration(from_version=1)
    @staticmethod
    def _from_v1(content: RawContent) -> None:
        content.rename_attribute('count', 'amount')


class Lossy(Data, schema_version=2):
    """A class whose migration loses an attribute without saying so."""

    amount: Attribute[int] = attribute()

    @migration(from_version=1)
    @staticmethod
    def _from_v1(content: RawContent) -> None:
        content.attributes['amount'] = content.attributes.pop('count')


class Grown(Data, schema_version=2, readable_versions=(1,)):
    """A class that added fields in version 2 and still reads version 1 as stored."""

    amount: Attribute[int] = attribute()
    unit: Attribute[str] = attribute(default='', default_for_old_nodes=True)
    scale: Attribute[int] = attribute(default=1)


def test_migration_renames(register, legacy_node):
    register(Renamed, 'test.renamed')
    node = legacy_node('test.renamed', {'count': 3})
    with pytest.raises(exceptions.DataMigrationError, match='from version 0'):
        migrate(node)


def test_migration_chain_runs_from_stored_version(register):
    register(Renamed, 'test.renamed')
    node = DataNode._create(
        data_type='test.renamed', version=1, schema=None, attributes={'count': 3}, files={}, content_hash=None
    )
    assert migrate(node).amount == 3


def test_migration_refuses_unannounced_drop(register):
    register(Lossy, 'test.lossy')
    node = DataNode._create(
        data_type='test.lossy', version=1, schema=None, attributes={'count': 3}, files={}, content_hash=None
    )
    with pytest.raises(exceptions.DataMigrationError, match='drop count'):
        migrate(node)


def test_readable_version_reads_as_stored(register):
    register(Grown, 'test.grown')
    node = DataNode._create(
        data_type='test.grown', version=1, schema=None, attributes={'amount': 3}, files={}, content_hash=None
    )
    data = node.as_data()
    assert data.amount == 3
    assert data.unit == ''
    with pytest.raises(exceptions.DataVersionError, match='default_for_old_nodes'):
        data.scale


def test_newer_version_needs_newer_plugin(register):
    register(Renamed, 'test.renamed')
    node = DataNode._create(
        data_type='test.renamed', version=3, schema=None, attributes={'amount': 3}, files={}, content_hash=None
    )
    with pytest.raises(exceptions.DataVersionError, match='newer release'):
        node.as_data()


def test_copy_migrate_on_readable_old_version(register):
    register(Grown, 'test.grown')
    node = DataNode._create(
        data_type='test.grown', version=1, schema=None, attributes={'amount': 3}, files={}, content_hash=None
    )
    with pytest.raises(exceptions.DataMigrationError, match='from version 1'):
        node.as_data().copy(migrate=True)
