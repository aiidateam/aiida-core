###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runtime configuration placements of block-compiled graphs, and relaunch of recorded graphs.

A placement is addressed by the call-site names of the called graphs that enclose it, followed by
its own call-site name. Branch arms and loop bodies add no level: their call sites share the
address space of the graph holding the control step. Python blocks are not placements.
"""

import typing as t

import pytest

from aiida.common.exceptions import GraphValidationError
from aiida.common.links import LinkType
from aiida.engine import GraphHandle, run_get_node
from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle
from aiida.engine.processes.graphs.runtime_config import bind_runtime_config
from aiida.orm import GraphNode, ProcessNode, QueryBuilder
from aiida.orm.utils.serialize import deserialize_data
from tests.engine.processes.graphs.programs import python_blocks, runtime

pytestmark = [pytest.mark.presto, pytest.mark.usefixtures('skip_source_check')]


def _template(handle: PythonBlockGraphHandle[..., t.Any]) -> t.Any:
    """Return the built template of a handle."""
    return handle._require_template()


def test_function_task_infers_no_execution_inputs() -> None:
    """A plain function task classifies no execution inputs, so only an empty placement binds."""
    assert python_blocks.increment._task_spec.runtime_input_paths() == frozenset()


@pytest.mark.parametrize(
    ('handle', 'config'),
    [
        pytest.param(python_blocks.straight, {'increment_1': {}}, id='top-level'),
        pytest.param(python_blocks.two_arms, {'increment_1': {}, 'increment_0': {}}, id='branch-arms'),
        pytest.param(python_blocks.crossing_loop, {'increment_0': {}}, id='loop-body'),
        pytest.param(runtime.calls_child, {'child_0': {'increment_1': {}}, 'increment_1': {}}, id='called-graph'),
        pytest.param(
            python_blocks.grandparent,
            {'parent_0': {'child_0': {'increment_1': {}}, 'increment_0': {}}},
            id='graph-in-branch-in-loop-in-graph',
        ),
    ],
)
def test_placement_addresses(handle: PythonBlockGraphHandle[..., t.Any], config: dict[str, t.Any]) -> None:
    """Every static call site binds by its address, in branch arms and loop bodies that may never run."""
    assert bind_runtime_config(_template(handle), config) == config


@pytest.mark.parametrize(
    ('handle', 'config', 'match'),
    [
        pytest.param(python_blocks.straight, {'python_block_0': {}}, 'unknown placement path', id='python-block'),
        pytest.param(python_blocks.crossing_loop, {'loop_1': {}}, 'unknown placement path', id='control-step'),
        pytest.param(
            runtime.calls_child, {'child_0': {'unknown': {}}}, 'placement `child_0.unknown`.*unknown', id='nested'
        ),
        pytest.param(
            runtime.calls_child,
            {'child_0': {'increment_1': []}},
            'placement `child_0.increment_1`.*expected a mapping',
            id='nested-mapping',
        ),
        pytest.param(
            python_blocks.straight,
            {'increment_1': {'value': 4}},
            'input `value`: not an inferred execution input',
            id='scientific-input',
        ),
        pytest.param(
            python_blocks.straight,
            {'increment_1': {'metadata': {'label': 'configured'}}},
            'input `metadata`: not an inferred execution input',
            id='function-task-metadata',
        ),
        pytest.param(python_blocks.straight, {1: {}}, 'placement names must be strings', id='non-string-name'),
        pytest.param(python_blocks.straight, [], '`runtime_config` must be a mapping', id='not-a-mapping'),
    ],
)
def test_invalid_config(handle: PythonBlockGraphHandle[..., t.Any], config: object, match: str) -> None:
    """Invalid placements and inputs fail with the address of the offending placement."""
    with pytest.raises(GraphValidationError, match=match):
        bind_runtime_config(_template(handle), config)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_invalid_config_rejects_before_any_node() -> None:
    """A launch with an invalid nested placement fails during process setup, before any process node exists."""
    with pytest.raises(GraphValidationError, match=r'placement `child_0\.unknown`'):
        run_get_node(runtime.calls_child, value=3, runtime_config={'child_0': {'unknown': {}}})
    assert QueryBuilder().append(ProcessNode).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_valid_nested_config_is_recorded() -> None:
    """A launch with a valid nested placement runs and records the configuration on the graph node."""
    config = {'child_0': {'increment_1': {}}}
    outputs, node = run_get_node(runtime.calls_child, value=3, runtime_config=config)
    assert node.is_finished_ok
    assert outputs['result'].value == 8
    assert deserialize_data(node.base.attributes.get(GraphNode.RUNTIME_CONFIG_KEY)) == config


@pytest.mark.usefixtures('aiida_profile_clean')
def test_graph_handle_relaunches_stored_graph() -> None:
    """The handle of a recorded graph relaunches its stored blocks with the saved inputs and metadata."""
    _, node = run_get_node(python_blocks.several_blocks, value=4, metadata={'label': 'original graph'})
    handle = node.get_graph_handle()
    assert isinstance(handle, GraphHandle)
    assert handle._require_template().to_dict() == node.inputs.graph.get_dict()

    outputs, relaunched = run_get_node(handle)
    assert outputs['result'].value == 43
    assert relaunched.label == 'original graph'
    calls = relaunched.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels()
    assert sorted(calls) == ['increment_1', 'increment_3']

    outputs, _ = run_get_node(handle, value=1)
    assert outputs['result'].value == 41


@pytest.mark.usefixtures('aiida_profile_clean')
def test_restart_builder_relaunches_stored_graph() -> None:
    """The restart builder of a recorded graph relaunches its stored blocks and called graph."""
    _, node = run_get_node(runtime.calls_child, value=3)
    outputs, restarted = run_get_node(node.get_builder_restart())
    assert restarted.is_finished_ok
    assert outputs['result'].value == 8
    calls = restarted.base.links.get_outgoing(link_type=LinkType.CALL).all_link_labels()
    assert sorted(calls) == ['child_0', 'increment_1']
