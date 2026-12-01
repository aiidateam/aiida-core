###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""List and dict comprehension filters, evaluated without child processes.

`if` guards compare the bound element inline; only entries passing every guard
reach the element expression. Each filtered map lowers to one expression step
and only the consuming task dispatches.
"""

import json

import pytest

from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import DictComprehension, ListComprehension
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from tests.engine.processes.graphs.programs import collection_filters

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_filters.positive_scaled, {'values': [-1, 0, 2, 3], 'scale': 10}, 50, id='list-filter'),
        pytest.param(collection_filters.positive_scaled, {'values': [], 'scale': 10}, 0, id='list-filter-empty'),
        pytest.param(collection_filters.nonpositive_kept, {'values': [-2, 0, 5]}, -2, id='list-le'),
        pytest.param(collection_filters.positive_doubled, {'values': {'a': -1, 'b': 2, 'c': 3}}, 10, id='dict-filter'),
        pytest.param(collection_filters.positive_doubled, {'values': {}}, 0, id='dict-filter-empty'),
    ],
)
def test_filtered_comp_runs(declaration, inputs, expected) -> None:
    """Each filtered map lowers to one expression step and runs through one task."""
    template = declaration.build()
    (expression,) = _expressions(template)
    assert isinstance(expression.expression, (ListComprehension, DictComprehension))
    assert len(expression.expression.filters) == 1
    outputs, node = run_get_node(declaration, **inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_filtered_comp_json_roundtrip() -> None:
    """Stored filters survive a JSON round trip."""
    for declaration in (collection_filters.positive_scaled, collection_filters.positive_doubled):
        template = declaration.build()
        rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
        assert rebuilt == template
