###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runtime contracts for inline expression steps."""

import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphTypeCheckError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.expressions import Literal, Reference, literal, ref
from aiida.engine.processes.graphs.ir import (
    Dependency,
    Endpoint,
    ExpressionTask,
    GraphIR,
    ProcessTask,
    Route,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.graphs.shapes import LeafShape, NamespaceShape
from tests.engine.processes.graphs.programs import tasks
from tests.engine.processes.graphs.programs.mutability import expand

pytestmark = pytest.mark.presto


def _alias_graph() -> GraphIR:
    """Build a graph aliasing one input through an expression into a task."""
    return GraphIR(
        tasks=(
            ExpressionTask(
                name='alias',
                expression=ref('value'),
                input_shape=NamespaceShape(fields=(('value', LeafShape(types=(int,))),)),
                result_shape=LeafShape(types=(int,)),
            ),
            ProcessTask(name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(Dependency(source='alias', target='doubled', source_port='result', target_port='x'),),
        inputs={'x': (Route(task='alias', port='value'),)},
        outputs={'result': Endpoint(task='doubled', port='result')},
        input_shape=NamespaceShape(fields=(('x', LeafShape(types=(int,))),)),
        identifier='test:expression-alias',
    )


def _literal_graph() -> GraphIR:
    """Build a graph feeding a literal expression into a task."""
    return GraphIR(
        tasks=(
            ExpressionTask(
                name='five',
                expression=literal(5),
                input_shape=NamespaceShape(fields=()),
                result_shape=LeafShape(types=(int,)),
            ),
            ProcessTask(name='doubled', spec=tasks.add._task_spec, inputs={'y': 2}),
        ),
        dependencies=(Dependency(source='five', target='doubled', source_port='result', target_port='x'),),
        inputs={},
        outputs={'result': Endpoint(task='doubled', port='result')},
        input_shape=NamespaceShape(fields=()),
        identifier='test:expression-literal',
    )


def test_expression_json_roundtrip() -> None:
    """Stored declarations rebuild the same typed expressions."""
    for template in (_alias_graph(), _literal_graph()):
        rebuilt = GraphIR.from_dict(json.loads(json.dumps(template.to_dict())))
        assert rebuilt == template
        expressions = [task.expression for task in rebuilt.tasks if isinstance(task, ExpressionTask)]
        assert len(expressions) == 1
        assert isinstance(expressions[0], (Literal, Reference))


def test_expression_evaluation_wiring() -> None:
    """An alias evaluates inline and wires its value into the consumer."""
    template = _alias_graph()
    state = GraphRun(template, given={'x': 2})
    step = state.step()
    assert state.passed == {'alias': {'result': 2}}
    assert [start.instance for start in step.starts] == ['doubled']
    assert step.starts[0].inputs == {'y': 2, 'x': 2}


def test_expression_checkpoint_restoration_without_reexecution() -> None:
    """A restored scheduler keeps expression state instead of evaluating again."""
    template = _literal_graph()
    state = GraphRun(template, given={})
    state.step()
    assert state.passed == {'five': {'result': 5}}
    restored = GraphRun.from_dict(template, state.given, state.to_dict())
    assert restored.passed == {'five': {'result': 5}}
    assert restored.instances == state.instances
    assert restored.step().starts == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_expression_no_child_dispatch() -> None:
    """An expression runs inline: only the consuming task dispatches a child."""
    template = _literal_graph()
    launch = GraphProcess._launch_inputs(template, {})
    outputs, node = run_get_node(GraphProcess, **launch)
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    assert len(node.called) == 1


def test_expression_alias_preserves_readonly() -> None:
    """An alias carries its source permission, so it cannot feed a writable input."""
    with pytest.raises(GraphTypeCheckError, match='read-only binding to mutable input'):
        GraphIR(
            tasks=(
                ExpressionTask(
                    name='alias',
                    expression=ref('structure'),
                    input_shape=NamespaceShape(fields=(('structure', LeafShape(types=(orm.StructureData,))),)),
                    result_shape=LeafShape(types=(orm.StructureData,)),
                ),
                ProcessTask(name='do', spec=expand._task_spec),
            ),
            dependencies=(Dependency(source='alias', target='do', source_port='result', target_port='structure'),),
            inputs={'structure': (Route(task='alias', port='structure'),)},
            outputs={'result': Endpoint(task='do', port='result')},
            input_shape=NamespaceShape(fields=(('structure', LeafShape(types=(orm.StructureData,))),)),
            identifier='test:expression-readonly',
        )
