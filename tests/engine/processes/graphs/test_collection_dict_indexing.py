###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Typed dict indexing evaluated without child processes.

String keys (literals and `str` wires) select from `dict[str, T]` inputs.
Each index lowers to one expression step; only the consuming task dispatches.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphRuntimeError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import collection_dict_indexing

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_dict_indexing.keyed_literal, {'values': {'a': 1, 'b': 2}}, 1, id='literal'),
        pytest.param(collection_dict_indexing.keyed_by_wire, {'values': {'a': 1, 'b': 2}, 'key': 'b'}, 2, id='wire'),
    ],
)
def test_dict_index_runs(declaration, inputs, expected) -> None:
    """Each index lowers to one expression step and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_dict_index_json_roundtrip() -> None:
    """Stored dict index declarations rebuild the same typed expression tree."""
    template = collection_dict_indexing.keyed_by_wire.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert len(_expressions(rebuilt)) == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_dict_index_missing_key_fails() -> None:
    """A runtime key absent from the mapping fails as an expression runtime error."""
    with pytest.raises(GraphRuntimeError, match='missing key'):
        run_get_node(collection_dict_indexing.keyed_by_wire, values={'a': 1}, key='missing')


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_dict_indexing.reject_untyped, 'declared value type', id='untyped'),
        pytest.param(collection_dict_indexing.reject_int_key, '`str` key', id='int-key'),
    ],
)
def test_dict_index_rejection(declaration, message) -> None:
    """Untyped mappings and non-`str` keys fail at build time."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
