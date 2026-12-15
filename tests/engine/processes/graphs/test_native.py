###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Pure Python graphs through canonical native Runner and daemon launch paths."""

import asyncio
import pickle
import time
from uuid import uuid4

import pytest

from aiida.common.exceptions import GraphError, InvalidOperation
from aiida.common.processes import ProcessState
from aiida.engine import ExecutionHandle, run, run_get_node, run_get_pk, submit
from aiida.engine.processes.exceptions import PersistenceError
from aiida.manage import get_manager
from aiida.orm import Node, QueryBuilder
from tests.engine.processes.graphs.programs import python_blocks as programs

pytestmark = pytest.mark.presto


def _until(condition, timeout=60):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail('native graph did not complete on the isolated worker')
        time.sleep(0.05)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('value,expected', [(0, 7), (5, 6)])
def test_pure_graph_local_native_output_no_scientific_records(value, expected):
    assert run(programs.pure_python, value=value, metadata={'store_provenance': False}) == {'result': expected}
    runner = get_manager().get_runner()
    assert runner.run(programs.pure_python, value=value, metadata={'store_provenance': False}) == {'result': expected}
    assert QueryBuilder().append(Node).count() == 0
    assert runner.execution_persister.get_checkpoints() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_pure_graph_native_submit_handle_and_result_retention(started_daemon_client):
    runner = get_manager().get_runner()
    handle = submit(programs.pure_python, value=0, metadata={'store_provenance': False})
    assert isinstance(handle, ExecutionHandle)
    restored = pickle.loads(pickle.dumps(handle))
    assert restored == handle
    _until(lambda: restored.status(persister=runner.execution_persister) == ProcessState.FINISHED)
    assert restored.result(persister=runner.execution_persister) == {'result': 7}
    assert handle.result(persister=runner.execution_persister) == {'result': 7}
    assert QueryBuilder().append(Node).count() == 0
    handle.delete(persister=runner.execution_persister)
    handle.delete(persister=runner.execution_persister)
    with pytest.raises(PersistenceError, match='has no saved checkpoint'):
        handle.result(persister=runner.execution_persister)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_runner_native_submit_schedules_on_own_loop():
    runner = get_manager().create_runner(communicator=None)
    try:
        handle = runner.submit(programs.pure_python, value=0, metadata={'store_provenance': False})
        with pytest.raises(InvalidOperation, match='not terminated'):
            handle.result(persister=runner.execution_persister)
        with pytest.raises(InvalidOperation, match='is active'):
            handle.delete(persister=runner.execution_persister)

        async def completed():
            while handle.status(persister=runner.execution_persister) != ProcessState.FINISHED:
                await asyncio.sleep(0.01)

        runner.run_until_complete(asyncio.wait_for(completed(), timeout=10))
        assert handle.result(persister=runner.execution_persister) == {'result': 7}
        handle.delete(persister=runner.execution_persister)
        assert QueryBuilder().append(Node).count() == 0
    finally:
        runner.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('launcher', [run_get_node, run_get_pk])
def test_no_node_result_api_rejects_before_execution(launcher):
    with pytest.raises(InvalidOperation, match='no process node or PK'):
        launcher(programs.pure_python, value=0, metadata={'store_provenance': False})
    assert QueryBuilder().append(Node).count() == 0
    assert get_manager().get_runner().execution_persister.get_checkpoints() == []


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('name', ['pure_python', 'straight'])
def test_incoherent_recording_or_child_policy_rejected_without_nodes(name):
    metadata = {} if name == 'pure_python' else {'store_provenance': False}
    with pytest.raises(GraphError, match=r'recorded graph|mixed task/subgraph'):
        run(getattr(programs, name), value=1, metadata=metadata)
    assert QueryBuilder().append(Node).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'name,message',
    [
        ('pure_exception', 'native helper failed'),
        ('pure_invalid_runtime', 'annotation'),
        ('pure_hidden_launch', 'Python block'),
    ],
)
def test_native_exception_and_runtime_result_mismatch(name, message):
    with pytest.raises((ValueError, GraphError), match=message):
        run(getattr(programs, name), value=1, metadata={'store_provenance': False})
    assert QueryBuilder().append(Node).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_execution_handle_rejects_foreign_profile_identity():
    runner = get_manager().get_runner()
    handle = ExecutionHandle(uuid4(), str(uuid4()))
    for operation in (handle.status, handle.result, handle.delete):
        with pytest.raises(InvalidOperation, match='belongs to profile'):
            operation(persister=runner.execution_persister)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('launcher', [run, submit])
def test_cold_native_launch_rejects_static_type_error_before_dispatch(
    tmp_path, monkeypatch, started_daemon_client, launcher
):
    import importlib

    pytest.importorskip('mypy')
    module_name = f'native_invalid_{launcher.__name__}'
    (tmp_path / f'{module_name}.py').write_text(
        'from aiida.engine.processes.graphs.python_blocks import python_block_graph\n'
        '@python_block_graph\ndef workflow(value: int) -> int:\n'
        '    prepared: int = "wrong"\n    return prepared\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    handle = importlib.import_module(module_name).workflow
    with pytest.raises(GraphError, match='Incompatible types in assignment'):
        launcher(handle, value=1, metadata={'store_provenance': False})
    assert QueryBuilder().append(Node).count() == 0
    assert get_manager().get_runner().execution_persister.get_checkpoints() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_warm_native_launch_reuses_checker_but_checks_each_input(monkeypatch):
    from aiida.engine.processes.graphs import python_blocks
    from aiida.engine.processes.graphs.python_blocks import PythonBlockGraphHandle

    handle = PythonBlockGraphHandle(programs.pure_python.function)
    check_source = python_blocks.collect_static_check
    calls = []

    def checked(function, *, config_file=None):
        calls.append(function)
        return check_source(function, config_file=config_file)

    monkeypatch.setattr(python_blocks, 'collect_static_check', checked)
    assert run(handle, value=0, metadata={'store_provenance': False}) == {'result': 7}
    assert run(handle, value=5, metadata={'store_provenance': False}) == {'result': 6}
    with pytest.raises(GraphError, match='value'):
        run(handle, value='wrong', metadata={'store_provenance': False})
    assert len(calls) == 1
    assert QueryBuilder().append(Node).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_failed_native_worker_retains_actionable_result(started_daemon_client):
    runner = get_manager().get_runner()
    handle = submit(programs.pure_exception, value=1, metadata={'store_provenance': False})
    _until(lambda: handle.status(persister=runner.execution_persister) == ProcessState.EXCEPTED)
    with pytest.raises(ValueError, match='native helper failed'):
        handle.result(persister=runner.execution_persister)
    handle.delete(persister=runner.execution_persister)
    assert QueryBuilder().append(Node).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_killed_native_execution_handle_result():
    from aiida.engine.processes.exceptions import KilledError

    runner = get_manager().get_runner()
    process = runner.instantiate_execution(programs.pure_python, value=0, metadata={'store_provenance': False})
    handle = ExecutionHandle(process.pid, runner.execution_persister.profile_uuid)
    try:
        assert process.kill(msg_text='cancelled before body')
        assert handle.status(persister=runner.execution_persister) == ProcessState.KILLED
        with pytest.raises(KilledError):
            handle.result(persister=runner.execution_persister)
        handle.delete(persister=runner.execution_persister)
        assert QueryBuilder().append(Node).count() == 0
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_pure_native_graph_handle_after_automatic_worker_restart(started_daemon_client, tmp_path):
    import os

    runner = get_manager().get_runner()
    path = tmp_path / 'effects.txt'
    process = runner.instantiate_execution(
        programs.pure_worker, value=5, path=str(path), metadata={'store_provenance': False}
    )
    handle = ExecutionHandle(process.pid, runner.execution_persister.profile_uuid)
    assert process.pause()
    process.close()
    controller = runner.controller
    controller.continue_process(f'execution:{handle.execution_id}', nowait=False, no_reply=True)

    def reachable():
        try:
            return controller.get_status(str(handle.execution_id)).exception(timeout=5) is None
        except TimeoutError:
            return False

    _until(reachable)
    started_daemon_client.restart_daemon(wait=True)
    _until(reachable)
    restored = pickle.loads(pickle.dumps(handle))
    assert not path.exists()
    assert controller.play_process(str(restored.execution_id)).result(timeout=10)
    _until(lambda: restored.status(persister=runner.execution_persister) == ProcessState.FINISHED)
    assert restored.result(persister=runner.execution_persister) == {'result': 6}
    lines = path.read_text().splitlines()
    assert len(lines) == 1
    assert lines[0].split(':')[:2] == ['pure', '5']
    assert int(lines[0].split(':')[2]) != os.getpid()
    assert QueryBuilder().append(Node).count() == 0
    restored.delete(persister=runner.execution_persister)
    print(f'PURE NATIVE RESTART UUID={handle.execution_id} result=6 effects={lines} nodes=0')


@pytest.mark.usefixtures('aiida_profile_clean')
def test_zero_input_pure_graph():
    assert run(programs.pure_constant, metadata={'store_provenance': False}) == {'result': 42}
    assert QueryBuilder().append(Node).count() == 0


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'inputs',
    [
        {'value': True},
        {'value': 1, 'runtime_config': {'child': {'metadata': {'store_provenance': False}}}},
        {'value': 1, 'runtime_config': []},
        {'value': 1, 'metadata': {'store_provenance': False, 'label': 'unsupported'}},
    ],
)
def test_invalid_native_inputs_and_options_reject_before_checkpoint_creation(inputs):
    inputs.setdefault('metadata', {'store_provenance': False})
    with pytest.raises(GraphError):
        run(programs.pure_python, **inputs)
    assert QueryBuilder().append(Node).count() == 0
    assert get_manager().get_runner().execution_persister.get_checkpoints() == []


@pytest.mark.usefixtures('aiida_profile_clean')
def test_execution_handle_deletion_respects_backup_retention():
    runner = get_manager().get_runner()
    process = runner.instantiate_execution(programs.pure_constant, metadata={'store_provenance': False})
    handle = ExecutionHandle(process.pid, runner.execution_persister.profile_uuid)
    try:
        process.execute()
        with get_manager().get_profile_storage().checkpoint_store.retain_files():
            with pytest.raises(PersistenceError, match='retained by a reader/backup'):
                handle.delete(persister=runner.execution_persister)
            assert handle.result(persister=runner.execution_persister) == {'result': 42}
        handle.delete(persister=runner.execution_persister)
        handle.delete(persister=runner.execution_persister)
    finally:
        process.close()
