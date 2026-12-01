###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Owned `DataList`/`DataDict` handling, evaluated without child processes.

Owned containers travel as graph inputs; `len()`, `sum()`, indexing, slices,
and comprehensions read them through the same member contracts as plain
collections, unwrapping `Int` members only where plain values are needed.
"""

import json

import pytest

from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from aiida.orm import Int
from aiida.orm.nodes.data.container import DataDict, DataList
from tests.engine.processes.graphs.programs import collection_containers

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_containers.sized_owned, {'values': [1, 2, 3]}, 3, id='len-list'),
        pytest.param(collection_containers.summed_owned, {'values': [1, 2, 3]}, 6, id='sum-list'),
        pytest.param(collection_containers.scaled_owned, {'values': [1, 2], 'scale': 10}, 30, id='map-owned'),
        pytest.param(collection_containers.sized_mapping, {'values': {'a': 1}}, 1, id='len-mapping'),
    ],
)
def test_container_reads_run(declaration, inputs, expected) -> None:
    """Each owned-container read lowers to expression steps and runs through one task."""
    template = declaration.build()
    assert len(_expressions(template)) == 1
    if 'values' in inputs and isinstance(inputs['values'], list):
        given = {**inputs, 'values': DataList([Int(item) for item in inputs['values']]).store()}
    elif 'values' in inputs and isinstance(inputs['values'], dict):
        given = {**inputs, 'values': DataDict({k: Int(v) for k, v in inputs['values'].items()}).store()}
    else:
        given = dict(inputs)
    outputs, node = run_get_node(declaration, **given)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_container_json_roundtrip() -> None:
    """Stored owned-container reads keep their contracts through a JSON round trip."""
    template = collection_containers.scaled_owned.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
