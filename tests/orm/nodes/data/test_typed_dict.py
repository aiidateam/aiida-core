###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Tests for dictionaries persisted with a JSON Schema."""

import pytest

from aiida.common.exceptions import ModificationNotAllowed, ValidationError
from aiida.orm import TypedDict, load_node
from aiida.plugins import DataFactory

pytestmark = pytest.mark.presto


def test_round_trip() -> None:
    """The schema and payload are separate immutable attributes on the stored Data node."""
    schema = {
        'properties': {'value': {'$ref': '#/$defs/items'}},
        'required': ['value'],
        'additionalProperties': False,
        '$defs': {'items': {'type': 'array', 'items': {'type': 'integer'}}},
    }
    payload = {'value': [1, 2]}
    assert DataFactory('core.typed_dict') is TypedDict

    node = TypedDict(payload, value_schema=schema)
    assert node['value'] == [1, 2]
    node.get_dict().clear()
    node.get_schema().clear()
    node.store()

    reloaded = load_node(node.pk)
    assert isinstance(reloaded, TypedDict)
    assert reloaded.get_dict() == payload
    assert reloaded.get_schema() == schema
    assert reloaded.base.attributes.all == {'value': payload, 'value_schema': schema}
    with pytest.raises(ModificationNotAllowed):
        reloaded.base.attributes.set('value_schema', {})


@pytest.mark.parametrize('schema', ['constructor', 'write'])
def test_orm_model_round_trip(schema: str) -> None:
    """The ORM models preserve both the payload and its schema."""
    node = TypedDict({'items': [None]}, value_schema={'properties': {'items': {'type': 'array'}}})
    restored = TypedDict.from_serialized(node.serialize(schema=schema, mode='json'))
    assert restored.base.attributes.all == node.base.attributes.all


def test_invalid_payload() -> None:
    """Differences between the payload and schema produce a field-level diagnostic."""
    with pytest.raises(ValidationError, match=r'value does not match value_schema at \$\.name'):
        TypedDict({'name': 4}, value_schema={'properties': {'name': {'type': 'string'}}})


def test_invalid_schema() -> None:
    """Invalid JSON Schema is rejected even when a payload is JSON-compatible."""
    with pytest.raises(ValidationError, match='invalid value_schema'):
        TypedDict({}, value_schema={'type': 'not-a-json-type'})


def test_external_references_are_not_retrieved() -> None:
    """Loading a user-supplied schema does not fetch other documents."""
    with pytest.raises(ValidationError, match='external retrieval is disabled'):
        TypedDict({}, value_schema={'$ref': 'https://example.invalid/schema'})


def test_store_validates_normalized_attributes() -> None:
    """Store-time validation sees the cleaned float and rejects later modifications that violate the schema."""
    stored_value = 1.2345678901235
    schema = {'properties': {'number': {'const': stored_value}}}
    node = TypedDict({'number': stored_value}, value_schema=schema)
    node.base.attributes.set('value', {'number': 2.0})
    with pytest.raises(ValidationError, match=r'value does not match value_schema at \$\.number'):
        node.store()
    assert not node.is_stored

    node.base.attributes.set('value', {'number': 1.234567890123456})
    node.store()
    assert node['number'] == stored_value
