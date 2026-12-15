###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
"""Tests for querying v3 data with the ``QueryBuilder``."""

import pytest

from aiida.data import Attribute, Data, DataNode, Int, attribute
from aiida.orm import QueryBuilder

pytestmark = pytest.mark.usefixtures('aiida_profile_clean')


class Base(Data, schema_version=2):
    number: Attribute[int] = attribute()


class Derived(Base, schema_version=1):
    label_text: Attribute[str] = attribute(default='')


@pytest.fixture
def types(register):
    register(Base, 'test.base')
    register(Derived, 'test.base.derived')


def _store_raw(data_type, version, number):
    return DataNode._create(
        data_type=data_type, version=version, schema=None, attributes={'number': number}, files={}, content_hash=None
    )


def test_query_returns_frozen_data():
    Int(1).store()
    Int(5).store()
    results = QueryBuilder().append(Int, filters=Int.value > 2).all(flat=True)
    assert results == [Int(5)]
    assert isinstance(results[0], Int)
    assert results[0].node.is_stored


def test_query_projects_raw_nodes_on_request():
    stored = Int(7).store()
    results = QueryBuilder().append(Int, filters=Int.value == 7, project='node').all(flat=True)
    assert results == [stored.node]
    assert type(results[0]) is DataNode


def test_query_projects_attributes_and_data_together():
    Int(9).store()
    builder = QueryBuilder().append(Int, filters=Int.value == 9, project=['id', '*'])
    (pk, data), = builder.all()
    assert isinstance(pk, int)
    assert data == Int(9)
    (row,) = builder.dict()
    assert row[next(iter(row))]['*'] == Int(9)


def test_subtypes_only_on_request(types):
    Base(number=1).store()
    Derived(number=2).store()
    assert QueryBuilder().append(Base).count() == 1
    results = QueryBuilder().append(Base, include_subtypes=True, project=['*']).all(flat=True)
    assert sorted(type(result).__name__ for result in results) == ['Base', 'Derived']


def test_unreadable_versions_only_on_request(types):
    Base(number=1).store()
    old = _store_raw('test.base', 1, 2)
    builder = QueryBuilder().append(Base)
    assert builder.count() == 1
    assert len(builder.all()) == 1
    results = QueryBuilder().append(Base, include_unreadable=True).all(flat=True)
    assert len(results) == 2
    assert old in results
    assert Base(number=1) in results


def test_options_refused_for_orm_classes():
    from aiida.orm import Node

    with pytest.raises(ValueError, match='Data'):
        QueryBuilder().append(Node, include_subtypes=True)

