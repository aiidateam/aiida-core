###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runtime configuration binding, process provenance and restart persistence."""

from contextlib import closing

import pytest

from aiida import orm
from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphValidationError
from aiida.common.links import CALL_LINK_TYPES
from aiida.engine import GraphHandle, run_get_node
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import GraphIR, TaskIR
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.runtime_config import bind_runtime_config
from tests.engine.processes.graphs.programs import loops, parallel_maps, runtime


def test_inference(aiida_profile):
    """Execution inputs classify by process spec, not by value or name."""
    assert {'code', 'metadata'} <= TaskIR.from_process(ArithmeticAddCalculation).runtime_input_paths()
    assert TaskIR.from_process(runtime.ConfiguredChain).runtime_input_paths() == {'metadata', 'executable'}
    assert TaskIR.from_process(runtime.ExposedChain).runtime_input_paths() == {
        'metadata',
        'child.metadata',
        'child.executable',
    }
    assert runtime.plain_add._task_spec.runtime_input_paths() == frozenset()


@pytest.mark.parametrize(
    'workflow, given, path',
    [(runtime.configured, {'x': 1}, 'executable'), (runtime.unconfigured_add, {'x': 1, 'y': 2}, 'code')],
)
def test_required_config_preflight(aiida_profile, workflow, given, path):
    """Missing required execution inputs fail before a graph process starts."""
    with pytest.raises(GraphValidationError, match=rf'input `{path}`'):
        run_get_node(workflow, inputs=given)


@pytest.mark.parametrize(
    'config,match',
    [
        ({'unknown': {}}, 'unknown placement'),
        ({'configured_chain': {'x': 4}}, 'not an inferred execution input'),
        ({'configured_chain': {'metadata': {'call_link_label': 'override'}}}, 'owned by the graph'),
        ({'configured_chain': {'metadata': {'store_provenance': False}}}, 'provenance cannot'),
        ({'configured_chain': 1}, 'expected a mapping'),
        ([], 'must be a mapping'),
    ],
)
def test_invalid_config(config, match, aiida_profile):
    with pytest.raises(GraphValidationError, match=match):
        run_get_node(runtime.configured, x=1, runtime_config=config)


@pytest.mark.parametrize(
    ('declaration', 'step_names'),
    [
        pytest.param(loops.countdown_call, ('loop_2_initial__is_positive', 'loop_2'), id='implicit'),
        pytest.param(loops.countdown_call_with_alias, ('start_check', 'loop_2'), id='explicit'),
    ],
)
def test_initial_loop_predicate_config_address(aiida_profile, declaration, step_names):
    """The stored template and runtime config agree on the predicate's call-site name."""
    restored = GraphIR.from_dict(declaration.build().to_dict())
    assert restored.step_names == step_names
    assert bind_runtime_config(restored, {step_names[0]: {}}) == {step_names[0]: {}}


def test_wiring_conflict(aiida_profile, aiida_code_installed):
    """Explicit wiring owns an input; configuration must not repeat it."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    with pytest.raises(GraphValidationError, match='already explicitly wired'):
        run_get_node(runtime.wired, x=1, code=code, runtime_config={'configured_chain': {'executable': code}})


def test_checkpoint_and_restart_preserve_config(aiida_profile_clean, aiida_code_installed):
    """Restored graphs dispatch configuration as ordinary child provenance inputs."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    launch = runtime.configured.get_launch_inputs(
        x=3, runtime_config={'configured_chain': {'executable': code, 'metadata': {'label': 'configured child'}}}
    )
    persister = AiidaCheckpointPersister()
    with closing(GraphProcess(inputs=launch)) as process:
        persister.save_checkpoint(process)
        pid = process.pid
    with closing(persister.load_checkpoint(pid).decode()) as restored:
        restored.execute()
        assert restored.outputs['result'].value == 3
        node = restored.node
    assert set(node.inputs) == {'graph', 'graph_inputs'}
    (child,) = node.called
    assert child.inputs.executable.uuid == code.uuid
    assert child.label == 'configured child'

    outputs, restarted = run_get_node(node.get_builder_restart())
    assert outputs['result'].value == 3
    (child,) = restarted.called
    assert child.inputs.executable.uuid == code.uuid
    assert child.label == 'configured child'


def test_graph_handle_uses_stored_graph_and_inputs(aiida_profile_clean, aiida_code_installed) -> None:
    """Relaunch the recorded graph with saved inputs and optional launch overrides."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    _, node = run_get_node(
        runtime.configured,
        x=3,
        metadata={'label': 'original graph'},
        runtime_config={'configured_chain': {'executable': code, 'metadata': {'label': 'configured child'}}},
    )

    handle = node.get_graph_handle()
    assert isinstance(handle, GraphHandle)
    assert handle.build().to_dict() == node.inputs.graph.get_dict()

    outputs, restarted = run_get_node(handle)
    assert outputs['result'].value == 3
    assert restarted.label == 'original graph'
    (child,) = restarted.called
    assert child.inputs.executable.uuid == code.uuid
    assert child.label == 'configured child'

    outputs, _ = run_get_node(handle, x=7)
    assert outputs['result'].value == 7


def test_nested_scoped_config(aiida_profile_clean, aiida_code_installed):
    """Nested placements introduce one configuration level each."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        runtime.nested,
        x=7,
        runtime_config={
            'inner_configured': {'configured_chain': {'executable': code, 'metadata': {'label': 'first'}}},
            'inner_configured_2': {'configured_chain': {'executable': code, 'metadata': {'label': 'second'}}},
        },
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 7
    calls = node.base.links.get_outgoing(link_type=CALL_LINK_TYPES).all()
    assert {call.link_label: call.node.called[0].label for call in calls} == {
        'inner_configured': 'first',
        'inner_configured_2': 'second',
    }


@pytest.mark.parametrize('flag', [False, True])
def test_branch_config(aiida_profile_clean, aiida_code_installed, flag):
    """Control-flow bodies share the static placement address."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    outputs, node = run_get_node(
        runtime.branch, x=7, flag=flag, runtime_config={'configured_chain': {'executable': code}}
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 7


def test_configured_calcjob_run(aiida_profile_clean, aiida_code_installed):
    """An unwired `CalcJob` executable and options arrive at launch with plain provenance."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    env = {'CONFIG_TEST': 'original'}
    launch = runtime.unconfigured_add.get_launch_inputs(
        x=2, y=3, runtime_config={'add_calc': {'code': code, 'metadata': {'options': {'environment_variables': env}}}}
    )
    env['CONFIG_TEST'] = 'mutated'
    outputs, node = run_get_node(GraphProcess, inputs=launch)
    assert node.is_finished_ok
    assert outputs['result'].value == 5
    assert set(node.inputs) == {'graph', 'graph_inputs'}
    (child,) = node.called
    assert child.inputs.code.uuid == code.uuid
    assert child.get_option('environment_variables') == {'CONFIG_TEST': 'original'}


def _calcjob_items(node: orm.ProcessNode) -> list[orm.CalcJobNode]:
    """Return every `CalcJob` node called below a graph node, in creation order."""
    return sorted(
        (child for child in node.called_descendants if isinstance(child, orm.CalcJobNode)), key=lambda job: job.pk
    )


def test_map_items_share_map_config(aiida_profile_clean, aiida_code_installed):
    """Every item of a map reads the code and options configured under the map name."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    options = {'custom_scheduler_commands': '# mapped'}
    outputs, node = run_get_node(
        runtime.map_add_to_self,
        values=[1, 2],
        runtime_config={'map_add_to_self': {'add_calc': {'code': code, 'metadata': {'options': options}}}},
    )
    assert node.is_finished_ok
    assert outputs['result'].get_list() == [2, 4]
    jobs = _calcjob_items(node)
    assert [(job.inputs.code.uuid, job.get_option('custom_scheduler_commands')) for job in jobs] == [
        (code.uuid, '# mapped'),
        (code.uuid, '# mapped'),
    ]


def test_map_missing_code_fails_at_launch(aiida_profile_clean):
    """A missing code below a map fails before any node is stored, naming the full address."""
    with pytest.raises(GraphValidationError) as excinfo:
        run_get_node(runtime.map_add_to_self, values=[1, 2])
    assert str(excinfo.value) == (
        'runtime_config placement `map_add_to_self.add_calc`, input `code`: supply a code or a remote_folder.'
    )
    assert orm.QueryBuilder().append(orm.ProcessNode).count() == 0


def test_map_items_share_workchain_config(aiida_profile_clean, aiida_code_installed):
    """A `WorkChain` executable below a map and the metadata of a mapped `WorkChain` reach every item."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    _, nested = run_get_node(
        runtime.map_inner_configured,
        values=[1, 2],
        runtime_config={'map_inner_configured': {'configured_chain': {'executable': code}}},
    )
    _, direct = run_get_node(
        parallel_maps.map_nonnegative_chain,
        values=orm.DataList([orm.Int(1), orm.Int(2)]),
        runtime_config={'map_nonnegative_chain': {'metadata': {'label': 'item'}}},
    )
    assert nested.is_finished_ok
    assert direct.is_finished_ok
    nested_items = sorted((call for call in nested.called if isinstance(call, orm.GraphNode)), key=lambda n: n.pk)
    assert [item.called[0].inputs.executable.uuid for item in nested_items] == [code.uuid, code.uuid]
    assert sorted((call.label, call.process_label) for call in direct.called) == [
        ('collect_list', 'collect_list'),
        ('item', 'NonnegativeWorkChain'),
        ('item', 'NonnegativeWorkChain'),
    ]


@pytest.mark.parametrize(
    'workflow, given, config, expected',
    [
        pytest.param(
            runtime.map_of_calcjob_maps,
            {'nested': [[1], [2]]},
            {'map_map_add_to_self': {'map_add_to_self': {'add_calc': {}}}},
            [2, 4],
            id='nested-maps',
        ),
        pytest.param(
            runtime.calcjob_map_in_loop,
            {'values': [1], 'rounds': 2},
            {'map_add_to_self': {'add_calc': {}}},
            [2, 2, 2],
            id='loop-body',
        ),
    ],
)
def test_map_config_addresses(aiida_profile_clean, aiida_code_installed, workflow, given, config, expected):
    """Maps add one level for their callee graph, inside a map or a loop body alike."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    leaf = config
    while leaf:
        (leaf,) = leaf.values()
        if leaf == {}:
            break
    leaf['code'] = code
    _, node = run_get_node(workflow, **given, runtime_config=config)
    assert node.is_finished_ok
    jobs = _calcjob_items(node)
    assert [(job.outputs.sum.value, job.inputs.code.uuid) for job in jobs] == [(value, code.uuid) for value in expected]


def test_map_config_survives_checkpoint_and_restart(aiida_profile_clean, aiida_code_installed):
    """A restored map process and a restarted map run both reuse the configured code."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    launch = runtime.map_add_to_self.get_launch_inputs(
        values=[3], runtime_config={'map_add_to_self': {'add_calc': {'code': code}}}
    )
    persister = AiidaCheckpointPersister()
    with closing(GraphProcess(inputs=launch)) as process:
        persister.save_checkpoint(process)
        pid = process.pid
    with closing(persister.load_checkpoint(pid).decode()) as restored:
        restored.execute()
        assert restored.outputs['result'].get_list() == [6]
        node = restored.node
    outputs, restarted = run_get_node(node.get_builder_restart())
    assert outputs['result'].get_list() == [6]
    assert [job.inputs.code.uuid for job in (*_calcjob_items(node), *_calcjob_items(restarted))] == [
        code.uuid,
        code.uuid,
    ]
