###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Collection typing foundation: one recursive element contract on leaves.

Covers ``list[T]``, ``dict[str, T]`` and parameterized node collections
(``DataList[T]``/``DataDict[T]``). Untyped containers, non-``str`` dict keys
and top-level unions carry no element contract, and shapes serialized before
the element contract existed still load.
"""

from __future__ import annotations

import typing as t

from aiida.engine.processes.graphs.shapes import (
    LeafPortDeclaration,
    LeafType,
    PortNamespaceDeclaration,
    dump_shape,
    load_shape,
    required_shape,
    shape_for_annotation,
    value_type_of,
)
from aiida.orm import Int
from aiida.orm.nodes.data.container import DataDict, DataList


def test_typed_list_records_element() -> None:
    shape = shape_for_annotation(list[int])
    assert isinstance(shape, LeafPortDeclaration)
    assert shape.types == (list,)
    assert shape.element == LeafPortDeclaration(types=(int,))


def test_typed_dict_records_element() -> None:
    shape = shape_for_annotation(dict[str, float])
    assert isinstance(shape, LeafPortDeclaration)
    assert shape.types == (dict,)
    assert shape.element == LeafPortDeclaration(types=(float,))


def test_nested_list_records_recursive_element() -> None:
    shape = shape_for_annotation(list[list[int]])
    assert isinstance(shape, LeafPortDeclaration)
    assert shape.types == (list,)
    assert shape.element == LeafPortDeclaration(types=(list,), element=LeafPortDeclaration(types=(int,)))


def test_node_collections_record_element() -> None:
    list_shape = shape_for_annotation(DataList[Int])
    assert isinstance(list_shape, LeafPortDeclaration)
    assert list_shape.types == (DataList,)
    assert list_shape.element == LeafPortDeclaration(types=(Int,))

    dict_shape = shape_for_annotation(DataDict[Int])
    assert isinstance(dict_shape, LeafPortDeclaration)
    assert dict_shape.types == (DataDict,)
    assert dict_shape.element == LeafPortDeclaration(types=(Int,))


def test_untyped_containers_carry_no_element() -> None:
    assert shape_for_annotation(list) == LeafPortDeclaration(types=(list,))
    assert shape_for_annotation(dict) == LeafPortDeclaration(types=(dict,))


def test_non_str_dict_key_carries_no_element() -> None:
    shape = shape_for_annotation(dict[int, int])
    assert isinstance(shape, LeafPortDeclaration)
    assert shape.types == (dict,)
    assert shape.element is None


def test_top_level_union_carries_no_element() -> None:
    shape = shape_for_annotation(list[int] | None)
    assert isinstance(shape, LeafPortDeclaration)
    assert shape.types is not None
    assert list in shape.types and type(None) in shape.types
    assert shape.element is None


def test_element_projects_and_restores_at_boundaries() -> None:
    shape = shape_for_annotation(list[int])
    assert isinstance(shape, LeafPortDeclaration)
    value_type = value_type_of(shape)
    assert value_type == LeafType(types=(list,), element=LeafType(types=(int,)))
    assert required_shape(value_type) == shape
    # Projection drops port policies but keeps the member contract.
    assert required_shape(value_type_of(shape_for_annotation(dict[str, int]))) == shape_for_annotation(dict[str, int])


def test_element_serializes_with_shapes() -> None:
    shape = shape_for_annotation(list[list[int]])
    dumped = dump_shape(shape)
    assert dumped['element'] == dump_shape(t.cast('LeafPortDeclaration', shape.element))
    assert load_shape(dumped) == shape
    # Value types round-trip through the existing shape machinery.
    value_type = value_type_of(shape_for_annotation(dict[str, int]))
    assert value_type_of(load_shape(dump_shape(required_shape(value_type)))) == value_type


def test_old_shapes_without_element_still_load() -> None:
    dumped = dump_shape(shape_for_annotation(int))
    assert 'element' not in dumped
    assert load_shape(dumped) == shape_for_annotation(int)
    # A leaf serialized before the element contract existed has no `element` key.
    legacy = {'required': True, 'help': None, 'kind': 'leaf', 'types': dumped['types']}
    loaded = load_shape(legacy)
    assert isinstance(loaded, LeafPortDeclaration)
    assert loaded.element is None


def test_namespace_shapes_round_trip_with_elements() -> None:
    shape = PortNamespaceDeclaration(
        fields=(
            ('numbers', shape_for_annotation(list[int])),
            ('mapping', shape_for_annotation(dict[str, int])),
        )
    )
    assert load_shape(dump_shape(shape)) == shape
    assert value_type_of(shape).select('numbers') == LeafType(types=(list,), element=LeafType(types=(int,)))
