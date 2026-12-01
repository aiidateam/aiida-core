###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Dict comprehensions over `mapping.items()`, evaluated without child processes.

`{key: value * factor for key, value in mapping.items()}` rebuilds a typed
mapping inline. Each rebuild lowers to one expression step; only the consuming
task dispatches.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import DictComprehension
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import collection_dictcomp

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_dictcomp.doubled_mapping, {'values': {'a': 1, 'b': 2}}, 6, id='doubled'),
        pytest.param(collection_dictcomp.doubled_mapping, {'values': {}}, 0, id='doubled-empty'),
        pytest.param(collection_dictcomp.scaled_mapping, {'values': {'a': 2, 'b': 3}, 'factor': 3}, 15, id='scaled'),
    ],
)
def test_dictcomp_runs(declaration, inputs, expected) -> None:
    """Each rebuild lowers to one expression step and runs through one task."""
    template = declaration.build()
    (expression,) = _expressions(template)
    assert isinstance(expression.expression, DictComprehension)
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_dictcomp_json_roundtrip() -> None:
    """Stored dict rebuilds keep their typed tree through a JSON round trip."""
    template = collection_dictcomp.doubled_mapping.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    (expression,) = _expressions(rebuilt)
    assert isinstance(expression.expression, DictComprehension)


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_dictcomp.reject_plain_iter, 'iterates mappings', id='plain-iter'),
        pytest.param(collection_dictcomp.reject_untyped, 'statically typed', id='untyped'),
    ],
)
def test_dictcomp_rejection(declaration, message) -> None:
    """Non-`items()` iteration and untyped mappings fail at build time."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
