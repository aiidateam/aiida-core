###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Synchronous helpers have checkpoint-only ports without child provenance."""

import json

import pytest

from aiida import orm
from aiida.common.exceptions import GraphError, GraphTypeCheckError, GraphValidationError
from aiida.engine import run_get_node, submit
from aiida.engine.processes.graphs.ir import GraphIR, ProcessTask, SubgraphTask
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.ports import PortNamespace
from tests.engine.processes.graphs.programs import helpers

pytestmark = pytest.mark.presto


def test_helper_build_and_inline_execution() -> None:
    graph = GraphIR.from_dict(json.loads(json.dumps(helpers.parent.build().to_dict())))
    step = graph.step('twice')
    assert isinstance(step, SubgraphTask)
    nested = step.body
    assert nested.helper
    assert nested.checkpoint_outputs == ('result',)
    assert not nested.build_input_namespace()['value'].durable
    assert not nested.build_output_namespace()['result'].durable
    first = nested.step('increment')
    assert isinstance(first, ProcessTask)
    assert not first.spec.inputs['value'].durable
    assert not first.spec.outputs['result'].durable
    state = GraphRun(graph=graph, given={'value': 2})
    starts = state.step().starts
    assert [start.step.name for start in starts] == ['store']
    assert starts[0].inputs['value'] == 4
    assert state.passed[graph.step('twice').id]['result'] == 4


@pytest.mark.usefixtures('aiida_profile_clean')
def test_helper_does_not_create_nodes_or_links() -> None:
    outputs, node = run_get_node(helpers.parent, value=2)
    assert outputs['result'].value == 8
    assert len(node.called) == 1
    assert node.called[0].process_label == 'store'
    assert list(node.called[0].inputs) == []
    assert orm.QueryBuilder().append(orm.TaskNode).count() == 1
    assert {row[0] for row in orm.QueryBuilder().append(orm.Int, project='attributes.value').all()} == {2, 8}
    assert not list(node.backend.checkpoint_store.iter_files(node_uuid=node.uuid))


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_config_unhelpers_one_call_site() -> None:
    original = helpers.direct.build()
    first = original.step('increment')
    assert isinstance(first, ProcessTask)
    assert first.spec.helper

    outputs, node = run_get_node(
        helpers.direct, value=2, checkpoint_config={'increment': {'checkpoint': True, 'durable': True}}
    )
    assert outputs['result'].value == 6
    assert [child.process_label for child in node.called] == ['increment', 'store']
    assert node.called[0].inputs['value'].value == 2
    assert node.called[0].outputs['result'].value == 3
    configured = helpers.direct.get_launch_inputs(
        value=2, checkpoint_config={'increment': {'checkpoint': True, 'durable': True}}
    )
    assert configured['graph'].get_dict()['tasks'][0]['spec'].get('helper') is None
    assert first.spec.helper

    _, default_node = run_get_node(helpers.direct, value=2)
    assert [child.process_label for child in default_node.called] == ['store']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_config_durable_helper_stays_synchronous() -> None:
    inputs = helpers.direct.get_launch_inputs(value=2, checkpoint_config={'increment': {'durable': True}})
    spec = GraphIR.from_dict(inputs['graph'].get_dict()).step('increment')
    assert isinstance(spec, ProcessTask)
    assert spec.spec.helper and not spec.spec.checkpoint_only
    assert spec.spec.outputs['result'].durable

    outputs, node = run_get_node(helpers.direct, value=2, checkpoint_config={'increment': {'durable': True}})
    assert outputs['result'].value == 6
    assert [child.process_label for child in node.called] == ['store']
    assert not list(node.called[0].inputs)
    assert {row[0] for row in orm.QueryBuilder().append(orm.Int, project='attributes.value').all()} == {2, 3, 6}


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_config_checkpoint_helper_stays_nondurable() -> None:
    inputs = helpers.direct.get_launch_inputs(value=2, checkpoint_config={'increment': {'checkpoint': True}})
    step = GraphIR.from_dict(inputs['graph'].get_dict()).step('increment')
    assert isinstance(step, ProcessTask)
    assert not step.spec.helper and step.spec.checkpoint_only
    assert not step.spec.outputs['result'].durable

    outputs, node = run_get_node(helpers.direct, value=2, checkpoint_config={'increment': {'checkpoint': True}})
    assert outputs['result'].value == 6
    assert [child.process_label for child in node.called] == ['increment', 'store']
    assert not list(node.called[0].inputs)
    assert not list(node.called[0].outputs)
    assert {row[0] for row in orm.QueryBuilder().append(orm.Int, project='attributes.value').all()} == {2, 6}


@pytest.mark.requires_broker
def test_checkpoint_config_submit_checkpoint_only_helper(submit_and_await) -> None:
    inputs = helpers.direct.get_launch_inputs(value=2, checkpoint_config={'increment': {'checkpoint': True}})
    node = submit_and_await(GraphProcess, **inputs)
    assert node.is_finished_ok
    assert node.outputs.result.value == 6
    assert [child.process_label for child in node.called] == ['increment', 'store']
    assert not list(node.called[0].outputs)


@pytest.mark.requires_broker
def test_checkpoint_config_submit_unhelpers_call_site(submit_and_await) -> None:
    inputs = helpers.direct.get_launch_inputs(
        value=2, checkpoint_config={'increment': {'checkpoint': True, 'durable': True}}
    )
    node = submit_and_await(GraphProcess, **inputs)
    assert node.is_finished_ok
    assert node.outputs.result.value == 6
    assert [child.process_label for child in node.called] == ['increment', 'store']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_config_only_selected_call_site() -> None:
    outputs, node = run_get_node(
        helpers.twin, value=2, checkpoint_config={'increment': {'checkpoint': True, 'durable': True}}
    )
    assert outputs['result'].value == 8
    assert [child.process_label for child in node.called] == ['increment', 'store']


@pytest.mark.usefixtures('aiida_profile_clean')
def test_checkpoint_config_nested_call_site() -> None:
    outputs, node = run_get_node(
        helpers.nested, value=2, checkpoint_config={'direct.increment': {'checkpoint': True, 'durable': True}}
    )
    assert outputs['result'].value == 6
    assert [child.process_label for child in node.called[0].called] == ['increment', 'store']


@pytest.mark.parametrize(
    ('config', 'message'),
    [
        ({'missing': {'checkpoint': True}}, 'unknown checkpoint_config call-site path `missing`'),
        ({'increment': {'helper': False}}, 'checkpoint/durable boolean overrides'),
        ({'increment': {'checkpoint': 1}}, 'checkpoint/durable boolean overrides'),
        ({'store': {'checkpoint': True}}, 'must name a helper task'),
    ],
)
def test_checkpoint_config_rejects_invalid_override(config, message) -> None:
    with pytest.raises(GraphValidationError, match=message):
        helpers.direct.get_launch_inputs(value=2, checkpoint_config=config)


def test_checkpoint_config_rejects_checkpoint_only_ports() -> None:
    with pytest.raises(GraphValidationError, match='cannot become durable'):
        helpers.transient.get_launch_inputs(value=2, checkpoint_config={'scratch': {'durable': True}})


def test_helper_structured_ports() -> None:
    body = helpers.pair.build()
    result = body.build_output_namespace()['result']
    assert isinstance(result, PortNamespace)
    assert all(not port.durable for port in result.values())
    step = body.step('make_pair')
    assert isinstance(step, ProcessTask)
    assert all(not port.durable for port in step.spec.outputs.values())
    outputs, node = run_get_node(helpers.structured, value=2)
    assert outputs['result'].value == 9
    assert len(node.called) == 1


@pytest.mark.parametrize('declaration', [helpers.increment, helpers.twice])
def test_helper_not_launchable(declaration) -> None:
    with pytest.raises(GraphError, match='only inside a parent graph'):
        run_get_node(declaration, value=2)
    with pytest.raises(GraphError, match='only inside a parent graph'):
        submit(declaration, value=2)


@pytest.mark.parametrize('declaration', [helpers.invalid, helpers.invalid_flow])
def test_helper_graph_rejects_real_steps(declaration) -> None:
    with pytest.raises(GraphTypeCheckError, match='cannot contain non-helper or control-flow'):
        declaration.build()


def test_helper_graph_rejects_real_steps_in_serialized_ir() -> None:
    data = helpers.parent.build().to_dict()
    data['helper'] = True
    with pytest.raises(GraphTypeCheckError, match='cannot contain non-helper or control-flow'):
        GraphIR.from_dict(data)
