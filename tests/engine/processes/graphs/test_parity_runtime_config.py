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

from aiida.calculations.arithmetic.add import ArithmeticAddCalculation
from aiida.common.exceptions import GraphValidationError
from aiida.common.links import CALL_LINK_TYPES
from aiida.engine import GraphHandle, run_get_node
from aiida.engine.persistence import AiidaCheckpointPersister
from aiida.engine.processes.graphs.ir import GraphIR, TaskIR
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.runtime_config import bind_runtime_config
from tests.engine.processes.graphs.programs import loops
from tests.engine.processes.graphs.programs import parity_runtime as runtime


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
    [
        pytest.param(
            runtime.configured,
            {'x': 1},
            'executable',
            marks=pytest.mark.xfail(strict=True, reason='parity:runtime-config'),
        ),
        (runtime.unconfigured_add, {'x': 1, 'y': 2}, 'code'),
    ],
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
@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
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
@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
def test_initial_loop_predicate_config_address(aiida_profile, declaration, step_names):
    """The stored template and runtime config agree on the predicate's call-site name."""
    restored = GraphIR.from_dict(declaration.build()._require_template().to_dict())
    assert restored.step_names == step_names
    assert bind_runtime_config(restored, {step_names[0]: {}}) == {step_names[0]: {}}


@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
def test_wiring_conflict(aiida_profile, aiida_code_installed):
    """Explicit wiring owns an input; configuration must not repeat it."""
    code = aiida_code_installed(default_calc_job_plugin='core.arithmetic.add', filepath_executable='/bin/bash')
    with pytest.raises(GraphValidationError, match='already explicitly wired'):
        run_get_node(runtime.wired, x=1, code=code, runtime_config={'configured_chain': {'executable': code}})


@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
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


@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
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
    assert handle.build()._require_template().to_dict() == node.inputs.graph.get_dict()

    outputs, restarted = run_get_node(handle)
    assert outputs['result'].value == 3
    assert restarted.label == 'original graph'
    (child,) = restarted.called
    assert child.inputs.executable.uuid == code.uuid
    assert child.label == 'configured child'

    outputs, _ = run_get_node(handle, x=7)
    assert outputs['result'].value == 7


@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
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
@pytest.mark.xfail(strict=True, reason='parity:runtime-config')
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
