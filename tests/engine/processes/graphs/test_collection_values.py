###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Safe `.value` reads in collections, evaluated without child processes.

`.value` unwraps scalar nodes (`Int`, `Float`, `Bool`, `Str`) to plain values
inside comprehensions, indices, and wires. Anything else stays a task concern.
"""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import Attribute
from aiida.engine.processes.graphs.ir import ExpressionTask, GraphIR
from aiida.orm import Int
from tests.engine.processes.graphs.programs import collection_values

pytestmark = pytest.mark.presto


def _expressions(template: GraphIR) -> list[ExpressionTask]:
    """Return the inline expression steps of a template, in declaration order."""
    return [task for task in template.tasks if isinstance(task, ExpressionTask)]


def _has_value_read(template: GraphIR) -> bool:
    """Return whether any expression step unwraps `.value`."""

    def _contains(expression) -> bool:
        if isinstance(expression, Attribute):
            return True
        for part in getattr(expression, '__dict__', {}).values():
            if isinstance(part, Attribute) or (
                isinstance(part, (list, tuple)) and any(isinstance(item, Attribute) for item in part)
            ):
                return True
            if hasattr(part, '__dict__') and _contains(part):
                return True
        return False

    return any(_contains(task.expression) for task in _expressions(template))


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, inputs, expected',
    [
        pytest.param(collection_values.bumped_owned, {'values': [1, 2]}, 5, id='owned-list'),
        pytest.param(
            collection_values.doubled_owned_mapping,
            {'values': {'a': 1, 'b': 2}},
            6,
            id='owned-mapping',
        ),
        pytest.param(collection_values.first_owned_value, {'values': [5, 6]}, 5, id='index-value'),
        pytest.param(collection_values.wire_value, {'value': 7}, 7, id='wire-value'),
    ],
)
def test_value_read_runs(declaration, inputs, expected) -> None:
    """Each `.value` read lowers to expression steps and runs through one task."""
    from aiida.orm.nodes.data.container import DataDict, DataList

    template = declaration.build()
    assert _has_value_read(template)

    def _stored_int(raw: int) -> Int:
        return Int(raw).store()

    orm_inputs: dict[str, object] = {}
    for key, value in inputs.items():
        if declaration in (collection_values.bumped_owned, collection_values.first_owned_value) and isinstance(
            value, list
        ):
            orm_inputs[key] = DataList([Int(item) for item in value]).store()
        elif declaration is collection_values.doubled_owned_mapping and isinstance(value, dict):
            orm_inputs[key] = DataDict({name: Int(item) for name, item in value.items()}).store()
        elif isinstance(value, list):
            orm_inputs[key] = [_stored_int(item) for item in value]
        elif isinstance(value, dict):
            orm_inputs[key] = {name: _stored_int(item) for name, item in value.items()}
        else:
            orm_inputs[key] = _stored_int(value)
    outputs, node = run_get_node(declaration, **orm_inputs)
    assert node.is_finished_ok
    assert outputs['result'].value == expected
    assert len(node.called) == 1


def test_value_read_json_roundtrip() -> None:
    """Stored `.value` reads rebuild the same typed tree."""
    template = collection_values.bumped_owned.build()
    rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
    assert rebuilt == template
    assert _has_value_read(rebuilt)


@pytest.mark.parametrize(
    'declaration, message',
    [
        pytest.param(collection_values.reject_private, 'directly instead', id='private'),
        pytest.param(collection_values.reject_method, 'one run per element', id='method'),
    ],
)
def test_value_read_rejection(declaration, message) -> None:
    """Private names and method calls stay task concerns."""
    with pytest.raises((GraphLanguageError, GraphTypeCheckError), match=message):
        declaration.build()
