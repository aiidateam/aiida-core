###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typed collection literals inside inline collection expressions.

Nonempty homogeneous scalar list/dict literals run as the collection
operand of indexing, slicing, `len`, `sum`, and comprehension sources.
Each literal lowers into the consuming expression step; only the
consuming task dispatches.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import collection_literals

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected, steps',
    [
        pytest.param(collection_literals.literal_index, {}, 4, 1, id='index'),
        pytest.param(collection_literals.literal_index_negative, {}, 9, 1, id='negative'),
        pytest.param(collection_literals.literal_index_by_wire, {'pos': 2}, 30, 1, id='wire'),
        pytest.param(collection_literals.literal_dict_index, {}, 2, 1, id='dict'),
        pytest.param(collection_literals.literal_dict_index_by_wire, {'key': 'one'}, 1, 1, id='dict-wire'),
        pytest.param(collection_literals.literal_str_index, {}, 'red', 1, id='str'),
        pytest.param(collection_literals.literal_slice, {}, 5, 1, id='slice'),
        pytest.param(collection_literals.literal_len_list, {}, 3, 1, id='len-list'),
        pytest.param(collection_literals.literal_len_dict, {}, 2, 1, id='len-dict'),
        pytest.param(collection_literals.literal_sum, {}, 6, 1, id='sum'),
        pytest.param(collection_literals.literal_sum_start, {}, 13, 1, id='sum-start'),
        pytest.param(collection_literals.literal_sum_float, {}, 4.0, 1, id='sum-float'),
        pytest.param(collection_literals.literal_comprehension, {}, 12, 1, id='comprehension'),
        pytest.param(collection_literals.literal_dictcomp, {}, 6, 1, id='dictcomp'),
    ],
)
def test_collection_literal_runs(declaration, inputs, expected, steps) -> None:
    """Each literal lowers into its consuming expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == steps
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_collection_literal_json_roundtrip() -> None:
    """Stored literal declarations rebuild the same typed expression tree."""
    template = collection_literals.literal_dictcomp.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_literals.reject_empty, 'cannot be empty', id='empty'),
        pytest.param(collection_literals.reject_mixed, 'one scalar type', id='mixed'),
        pytest.param(collection_literals.reject_nested, 'constants', id='nested'),
        pytest.param(collection_literals.reject_unpack, 'no unpacking', id='unpack'),
        pytest.param(collection_literals.reject_dict_mixed, 'one scalar type', id='dict-mixed'),
        pytest.param(collection_literals.reject_dict_key, 'key on `str`', id='dict-key'),
        pytest.param(collection_literals.reject_dict_index_mismatch, 'reads `list`', id='dict-as-list'),
        pytest.param(collection_literals.reject_list_index_mismatch, 'reads `dict`', id='list-as-dict'),
        pytest.param(collection_literals.reject_sum_str, 'aggregates `int` or `float`', id='sum-str'),
        pytest.param(
            collection_literals.reject_comprehension_str, 'map numbers, not `str`', id='comprehension-str'
        ),
        pytest.param(collection_literals.reject_bare_literal, 'declared inputs', id='bare'),
    ],
)
def test_collection_literal_rejection(declaration, message) -> None:
    """Malformed literals and bare collections fail at build time."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
