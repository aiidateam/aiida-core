###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Unrecorded generic engine execution on real isolated AiiDA daemon workers."""

import asyncio
import os
import signal
import time
import typing as t
from pathlib import Path
from uuid import uuid4

import pytest

from aiida.common.processes import ProcessState
from aiida.engine.persistence import ExecutionCheckpointPersister
from aiida.engine.processes.communications import create_continue_body
from aiida.engine.processes.exceptions import PersistenceError
from aiida.engine.processes.execution import ExecutionProcess, execution_id_from_reference
from aiida.engine.processes.generic.spec import ProcessSpec
from aiida.engine.processes.launcher import ProcessLauncher
from aiida.engine.processes.persistence import CheckpointContext, auto_persist
from aiida.engine.processes.states import Continue
from aiida.manage import get_manager
from aiida.orm import Node, QueryBuilder

pytestmark = pytest.mark.presto


@auto_persist('count')
class NativeSequence(ExecutionProcess):
    """Checkpointed ordinary Python steps; no child processes or scientific nodes."""

    @classmethod
    def define(cls, spec: ProcessSpec) -> None:
        super().define(spec)
        spec.input('limit', valid_type=int)
        spec.input('path', valid_type=str)
        spec.output('result', valid_type=list)

    def on_create(self) -> None:
        self.count: int = 0
        super().on_create()

    async def run(self) -> Continue:
        return Continue(self.advance)

    async def advance(self) -> Continue | None:
        await asyncio.sleep(0.05)
        assert self.inputs is not None
        self.count += 1
        with Path(self.inputs.path).open('a') as handle:
            handle.write(f'{self.count}:{os.getpid()}\n')
        if self.count < self.inputs.limit:
            return Continue(self.advance)
        self.out('result', list(range(1, self.count + 1)))
        return None


def _until(condition, timeout=60):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail('execution did not reach its expected checkpoint/worker state')
        time.sleep(0.05)


def _snapshot(pid):
    persister = ExecutionCheckpointPersister(get_manager().get_profile_storage())
    process = t.cast(
        NativeSequence, persister.load_checkpoint(pid).decode(CheckpointContext(execution_persister=persister))
    )
    try:
        return process.state, process.paused, process.count, dict(process.outputs)
    finally:
        process.close()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('restart', ['none', 'graceful', 'crash'])
def test_native_sequence_worker_continuation_and_automatic_restart(started_daemon_client, tmp_path, restart):
    path = tmp_path / 'effects.txt'
    process = NativeSequence(
        inputs={'limit': 20, 'path': str(path)},
        persister=ExecutionCheckpointPersister(get_manager().get_profile_storage()),
    )
    pid = process.pid
    process.close()
    assert QueryBuilder().append(Node).count() == 0
    assert _snapshot(pid)[2] == 0
    controller = get_manager().get_process_controller()
    reference = f'execution:{pid}'
    controller.continue_process(reference, nowait=False, no_reply=True)
    _until(lambda: path.exists() and len(path.read_text().splitlines()) >= 2)
    assert controller.pause_process(str(pid)).result(timeout=10)
    _until(lambda: _snapshot(pid)[1])
    saved_count = _snapshot(pid)[2]
    assert 1 <= saved_count < 20
    saved_effects = path.read_text().splitlines()
    if restart == 'crash':
        worker_pid = int(saved_effects[-1].split(':')[1])
        assert str(worker_pid) in started_daemon_client.get_worker_info()['info']
        os.kill(worker_pid, signal.SIGKILL)
    elif restart == 'graceful':
        started_daemon_client.restart_daemon(wait=True)

    def reachable():
        try:
            return controller.get_status(str(pid)).exception(timeout=5) is None
        except TimeoutError:
            return False

    _until(reachable)
    assert controller.get_status(str(pid)).result(timeout=5)['paused']
    # Same-worker duplicate delivery uses the existing subscriber ownership check.
    controller.continue_process(reference, nowait=False, no_reply=True)
    assert controller.play_process(str(pid)).result(timeout=10)
    assert not _snapshot(pid)[1]
    _until(lambda: _snapshot(pid)[0] == ProcessState.FINISHED)
    state, paused, count, outputs = _snapshot(pid)
    assert state == ProcessState.FINISHED
    assert not paused
    assert count == 20
    assert outputs == {'result': list(range(1, 21))}
    assert QueryBuilder().append(Node).count() == 0
    effects = path.read_text().splitlines()
    assert effects[: len(saved_effects)] == saved_effects
    assert [int(line.split(':')[0]) for line in effects] == list(range(1, 21))
    worker_pids = {int(line.split(':')[1]) for line in effects}
    assert os.getpid() not in worker_pids
    assert len(worker_pids) == (1 if restart == 'none' else 2)
    # Completed redelivery reuses the retained terminal state, not the body.
    controller.continue_process(reference, nowait=False, no_reply=True)
    time.sleep(0.2)
    assert path.read_text().splitlines() == effects
    ExecutionCheckpointPersister(get_manager().get_profile_storage()).delete_checkpoint(pid)
    print(
        f'UNRECORDED WORKER UUID={pid} restart={restart} saved={saved_count} result=1..20 nodes=0 workers={worker_pids}'
    )


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'reference', ['execution:bad', 'execution:../foreign', 'execution:11111111-1111-4111-8111-111111111111']
)
def test_execution_route_rejects_invalid_or_missing_state_without_node_fallback(reference, started_daemon_client):
    runner = get_manager().get_runner()
    launcher = ProcessLauncher(
        loop=runner.loop,
        load_context=CheckpointContext(
            runner=runner, execution_persister=ExecutionCheckpointPersister(get_manager().get_profile_storage())
        ),
    )
    assert runner.communicator is not None
    with pytest.raises(PersistenceError, match=r'Invalid execution|has no saved checkpoint'):
        runner.run_until_complete(launcher(runner.communicator, create_continue_body(reference)))
    assert QueryBuilder().append(Node).count() == 0


def test_execution_reference_is_canonical_and_distinct_from_node_uuid():
    execution_id = uuid4()
    assert execution_id_from_reference(f'execution:{execution_id}') == execution_id
    for reference in (str(execution_id), f'execution:{str(execution_id).upper()}', f'execution:{execution_id}/extra'):
        with pytest.raises(PersistenceError, match='Invalid execution continuation'):
            execution_id_from_reference(reference)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_execution_restore_requires_explicit_profile_resource():
    persister = ExecutionCheckpointPersister(get_manager().get_profile_storage())
    process = NativeSequence(inputs={'limit': 1, 'path': '/unused'}, persister=persister)
    try:
        with pytest.raises(PersistenceError, match='profile-owned execution checkpoint persister in the context'):
            persister.load_checkpoint(process.pid).decode()
    finally:
        process.close()
