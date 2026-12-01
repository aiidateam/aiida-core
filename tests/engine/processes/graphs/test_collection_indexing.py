###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typed list indexing evaluated without child processes.

Integer positions (literals, negative literals, and `int` wires) select from
`list[int]`/`list[float]` inputs. Each index lowers to one expression step;
only the consuming task dispatches.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import collection_indexing

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected, steps',
    [
        pytest.param(collection_indexing.head_plus_last, {'values': [3, 4, 5]}, 8, 2, id='ends'),
        pytest.param(collection_indexing.head_plus_last, {'values': [7]}, 14, 2, id='single'),
        pytest.param(collection_indexing.indexed_by_wire, {'values': [10, 20, 30], 'pos': 1}, 20, 1, id='wire'),
        pytest.param(collection_indexing.indexed_negative, {'values': [1, 2, 9]}, 9, 1, id='negative'),
    ],
)
def test_list_index_runs(declaration, inputs, expected, steps) -> None:
    """Each index lowers to expression steps and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == steps
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_list_index_json_roundtrip() -> None:
    """Stored index declarations rebuild the same typed expression tree."""
    template = collection_indexing.head_plus_last.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_list_index_out_of_range_fails() -> None:
    """Indexing past the runtime list fails as an expression runtime error."""
    with pytest.raises(GraphRuntimeError, match='out of range'):
        run_get_node(collection_indexing.head_plus_last, values=[])


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_indexing.reject_untyped, 'declared member type', id='untyped'),
        pytest.param(collection_indexing.reject_str_index, '`int` index', id='str-index'),
    ],
)
def test_list_index_rejection(declaration, message) -> None:
    """Untyped targets and non-`int` positions fail at build time."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
