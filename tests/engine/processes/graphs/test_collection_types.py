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
and top-level unions carry no element contract.
"""

from __future__ import annotations

import typing as t

from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    PortNamespaceDeclaration,
    declaration_for_annotation,
    dump_declaration,
    load_declaration,
    required_declaration,
    value_type_of,
)
from aiida.orm import Int
from aiida.orm.nodes.data.container import DataDict, DataList


def test_typed_list_records_element() -> None:
    declaration = declaration_for_annotation(list[int])
    assert isinstance(declaration, LeafPortDeclaration)
    assert declaration.types == (list,)
    assert declaration.element == LeafPortDeclaration(types=(int,))


def test_typed_dict_records_element() -> None:
    declaration = declaration_for_annotation(dict[str, float])
    assert isinstance(declaration, LeafPortDeclaration)
    assert declaration.types == (dict,)
    assert declaration.element == LeafPortDeclaration(types=(float,))


def test_nested_list_records_recursive_element() -> None:
    declaration = declaration_for_annotation(list[list[int]])
    assert isinstance(declaration, LeafPortDeclaration)
    assert declaration.types == (list,)
    assert declaration.element == LeafPortDeclaration(types=(list,), element=LeafPortDeclaration(types=(int,)))


def test_node_collections_record_element() -> None:
    list_declaration = declaration_for_annotation(DataList[Int])
    assert isinstance(list_declaration, LeafPortDeclaration)
    assert list_declaration.types == (DataList,)
    assert list_declaration.element == LeafPortDeclaration(types=(Int,))

    dict_declaration = declaration_for_annotation(DataDict[Int])
    assert isinstance(dict_declaration, LeafPortDeclaration)
    assert dict_declaration.types == (DataDict,)
    assert dict_declaration.element == LeafPortDeclaration(types=(Int,))


def test_untyped_containers_carry_no_element() -> None:
    assert declaration_for_annotation(list) == LeafPortDeclaration(types=(list,))
    assert declaration_for_annotation(dict) == LeafPortDeclaration(types=(dict,))


def test_non_str_dict_key_carries_no_element() -> None:
    declaration = declaration_for_annotation(dict[int, int])
    assert isinstance(declaration, LeafPortDeclaration)
    assert declaration.types == (dict,)
    assert declaration.element is None


def test_top_level_union_carries_no_element() -> None:
    declaration = declaration_for_annotation(list[int] | None)
    assert isinstance(declaration, LeafPortDeclaration)
    assert declaration.types is not None
    assert list in declaration.types and type(None) in declaration.types
    assert declaration.element is None


def test_element_projects_and_restores_at_boundaries() -> None:
    declaration = declaration_for_annotation(list[int])
    assert isinstance(declaration, LeafPortDeclaration)
    value_type = value_type_of(declaration)
    assert value_type == LeafType(types=(list,), element=LeafType(types=(int,)))
    assert required_declaration(value_type) == declaration
    # Projection drops port policies but keeps the member contract.
    assert required_declaration(
        value_type_of(declaration_for_annotation(dict[str, int]))
    ) == declaration_for_annotation(dict[str, int])


def test_element_declaration_round_trip() -> None:
    declaration = declaration_for_annotation(list[list[int]])
    dumped = dump_declaration(declaration)
    assert dumped['element'] == dump_declaration(t.cast('LeafPortDeclaration', declaration.element))
    assert load_declaration(dumped) == declaration
    # Value types round-trip through the existing declaration machinery.
    value_type = value_type_of(declaration_for_annotation(dict[str, int]))
    assert value_type_of(load_declaration(dump_declaration(required_declaration(value_type)))) == value_type


def test_untyped_collection_declaration_round_trip() -> None:
    declaration = declaration_for_annotation(list)
    dumped = dump_declaration(declaration)
    assert 'element' not in dumped
    assert load_declaration(dumped) == declaration


def test_namespace_declaration_round_trip_with_elements() -> None:
    declaration = PortNamespaceDeclaration(
        fields=(
            ('numbers', declaration_for_annotation(list[int])),
            ('mapping', declaration_for_annotation(dict[str, int])),
        )
    )
    assert load_declaration(dump_declaration(declaration)) == declaration
    assert value_type_of(declaration).select('numbers') == LeafType(types=(list,), element=LeafType(types=(int,)))
