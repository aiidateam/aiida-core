###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Collection typing foundation: one recursive element contract on leaves.

Covers ``list[T]`` and ``dict[str, T]``. Untyped containers and unions of
multiple non-null types carry no element contract.
"""

from __future__ import annotations

import typing as t
from copy import copy

import pytest

from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine import Forward, GraphHandle, graph, run_get_node, task
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.inputs import TaskProcessSpec, _declaration_from_port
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
from aiida.engine.processes.ports import _infer_node_types
from aiida.orm import Int, List, Str
from aiida.orm.nodes.data.container import DataDict, DataList
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.structured_outputs import DefaultedOutput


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


@pytest.mark.parametrize('annotation', [DataList[Int], DataDict[Int]])
def test_graph_collections_require_native_annotations(annotation: object) -> None:
    with pytest.raises(GraphTypeCheckError, match='Declare graph collections with'):
        declaration_for_annotation(annotation)


@pytest.mark.parametrize(('annotation', 'kind'), [(list, list), (dict, dict), (t.List, list), (t.Dict, dict)])  # noqa: UP006
def test_untyped_containers_carry_no_element(annotation: object, kind: type) -> None:
    assert declaration_for_annotation(annotation) == LeafPortDeclaration(types=(kind,))


@pytest.mark.parametrize('annotation', [dict[int, int], list[int, str], t.Sequence[int], list[t.Sequence[int]] | str])
def test_unsupported_generic_annotations_are_rejected(annotation: object) -> None:
    with pytest.raises(GraphTypeCheckError, match='Unsupported graph annotation'):
        declaration_for_annotation(annotation)


def test_annotated_wrapper_does_not_hide_unsupported_generics() -> None:
    annotation = list[t.Annotated[t.Sequence[int], 'metadata']]
    with pytest.raises(GraphTypeCheckError, match=r'Unsupported graph annotation `typing\.Sequence\[int\]`'):
        declaration_for_annotation(annotation)


def test_nullable_collections_keep_member_types() -> None:
    nullable = LeafPortDeclaration(types=(list, type(None)), element=LeafPortDeclaration(types=(int,)))
    assert declaration_for_annotation(list[int] | None) == nullable
    assert declaration_for_annotation(list[list[int] | None]) == LeafPortDeclaration(types=(list,), element=nullable)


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


@pytest.mark.parametrize('annotation', [DataList[Int] | int, list[DataDict[Int] | int]])
def test_orm_collection_cannot_hide_in_union(annotation: object) -> None:
    with pytest.raises(GraphTypeCheckError, match='Declare graph collections with'):
        declaration_for_annotation(annotation)


def test_collection_union_retains_outer_types() -> None:
    union = LeafPortDeclaration(types=(list, str))
    assert declaration_for_annotation(list[int] | str) == union
    assert declaration_for_annotation(list[list[int] | str]) == LeafPortDeclaration(types=(list,), element=union)


def test_collection_member_defaults_are_not_evaluated() -> None:
    declaration = declaration_for_annotation(list[DefaultedOutput])
    assert isinstance(declaration, LeafPortDeclaration)
    assert isinstance(declaration.element, PortNamespaceDeclaration)
    assert declaration.element.select('value').default is UNSPECIFIED


@task
def produce_integers(values: list[int]) -> list[int]:
    return values


def test_task_port_declarations_do_not_depend_on_validators() -> None:
    scalar = tasks.add.spec().outputs['result']
    spec = produce_integers.spec()
    assert isinstance(spec, TaskProcessSpec)
    collection = copy(spec.outputs['result'])
    assert scalar.validator is None
    assert collection.validator is not None

    collection.validator = None
    assert _declaration_from_port(scalar) == LeafPortDeclaration(types=(Int,))
    assert _declaration_from_port(collection, spec.output_contract.select('result')) == LeafPortDeclaration(
        types=(List,), element=LeafPortDeclaration(types=(int,))
    )


@task
def produce_strings(values: list[str]) -> list[str]:
    return values


@task
def sum_integers(values: list[int]) -> int:
    return sum(values)


@graph
def compatible_collection_edge(values: list[int]) -> int:
    return sum_integers(values=produce_integers(values=values))


@graph
def incompatible_collection_edge(values: list[str]) -> int:
    return sum_integers(values=produce_strings(values=values))


@graph
def forwarded_collection_edge(bundle: t.Annotated[t.Any, Forward(sum_integers)]) -> int:
    return sum_integers(**bundle)


@pytest.mark.xfail(strict=True, reason='parity:data-ports')
def test_task_collection_edge_rejects_incompatible_members() -> None:
    with pytest.raises(GraphTypeCheckError, match=r'members.*`str` cannot feed `int`'):
        incompatible_collection_edge.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    ('declaration', 'inputs'),
    [
        pytest.param(
            compatible_collection_edge,
            {'values': [1, 2]},
            id='task-to-task',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
        pytest.param(
            forwarded_collection_edge,
            {'bundle': {'values': [1, 2]}},
            id='forward',
            marks=pytest.mark.xfail(strict=True, reason='parity:data-ports'),
        ),
    ],
)
def test_collection_edges_preserve_values(declaration: GraphHandle, inputs: dict[str, object]) -> None:
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == 3


def test_node_type_inference_preserves_annotated_union_alternative() -> None:
    assert _infer_node_types(t.Annotated[int, 'annotation'] | str) == (Int, Str)
