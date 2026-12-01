###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Slices over typed lists (keeping `T`) and strings, evaluated inline.

Optional integer bounds and step slice `list[T]` wires and `str` wires; each
slice lowers to one expression step and only the consuming task dispatches.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from aiida.engine.processes.graphs.shapes import LeafShape
from tests.engine.processes.graphs.programs import collection_slices

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_slices.head_slice, {'values': [1, 2, 3, 4]}, 3, id='list-bounds'),
        pytest.param(collection_slices.head_slice, {'values': [5]}, 5, id='list-clamped'),
        pytest.param(collection_slices.str_slice, {'name': 'hello world'}, 'hello', id='str-bounds'),
        pytest.param(collection_slices.str_step, {'name': 'abcdef'}, 'ace', id='str-step'),
        pytest.param(
            collection_slices.bounded_by_wires, {'values': [1, 2, 3, 4], 'lower': 1, 'upper': 3}, 5, id='wire-bounds'
        ),
    ],
)
def test_slice_runs(declaration, inputs, expected) -> None:
    """Each slice lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_slice_preserves_member_contract() -> None:
    """Slicing `list[int]` keeps `int` members for the downstream `list[int]` port."""
    template = collection_slices.head_slice.build()
    (expression,) = _expressions(template)
    assert expression.result_shape.types == (list,)
    assert expression.result_shape.element == LeafShape(types=(int,))
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_slices.reject_untyped, 'declared member type', id='untyped'),
        pytest.param(collection_slices.reject_float_bound, 'optional `int` bounds', id='float-bound'),
    ],
)
def test_slice_rejection(declaration, message) -> None:
    """Untyped targets and non-`int` bounds fail at build time."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
