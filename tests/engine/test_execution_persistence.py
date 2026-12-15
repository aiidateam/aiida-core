###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Profile-owned UUID checkpoints for generic processes without scientific nodes."""

import json
import os
import subprocess
import sys
import typing as t
from pathlib import Path
from uuid import uuid4

import pytest

from aiida.engine.persistence import ExecutionCheckpointPersister
from aiida.engine.processes.exceptions import PersistenceError
from aiida.engine.processes.generic.process import Process
from aiida.engine.processes.generic.spec import ProcessSpec
from aiida.manage import get_manager
from aiida.orm import Node, QueryBuilder
from aiida.orm.implementation import checkpoint_store

pytestmark = pytest.mark.presto


class NativeProcess(Process):
    """The same state machine as recorded processes, with only native port values."""

    @classmethod
    def define(cls, spec: ProcessSpec) -> None:
        super().define(spec)
        spec.input('value', valid_type=int)
        spec.output('result', valid_type=dict)

    async def run(self) -> None:
        assert self.inputs is not None
        self.out('result', {'answer': self.inputs.value + 1})


@pytest.fixture
def persister(aiida_profile_clean):
    return ExecutionCheckpointPersister(get_manager().get_profile_storage())


def test_native_process_restores_in_fresh_interpreter(persister):
    process = NativeProcess(inputs={'value': 4})
    try:
        persister.save_checkpoint(process)
        pid = process.pid
        process.close()
        profile = get_manager().get_profile()
        assert profile is not None
        script = """
import json, sys
from aiida.manage import load_profile, get_manager
from aiida.engine.persistence import ExecutionCheckpointPersister
from aiida.orm import Node, QueryBuilder
load_profile(sys.argv[1])
persister = ExecutionCheckpointPersister(get_manager().get_profile_storage())
process = persister.load_checkpoint(sys.argv[2]).decode()
assert str(process.pid) == sys.argv[2]
process.execute()
persister.save_checkpoint(process)
print(json.dumps({'pid': str(process.pid), 'outputs': process.outputs, 'nodes': QueryBuilder().append(Node).count()}))
process.close()
"""
        completed = subprocess.run(
            [sys.executable, '-c', script, profile.name, str(pid)],
            check=True,
            capture_output=True,
            text=True,
            env=dict(os.environ),
            start_new_session=True,
            timeout=30,
        )
        result = json.loads(completed.stdout)
        assert result == {'pid': str(pid), 'outputs': {'result': {'answer': 5}}, 'nodes': 0}
        restored = t.cast(Process, persister.load_checkpoint(pid).decode())
        try:
            assert restored.has_terminated()
            assert restored.outputs == {'result': {'answer': 5}}
            assert QueryBuilder().append(Node).count() == 0
            assert len(persister.get_process_checkpoints(pid)) == 1
            print(f'UNRECORDED UUID={pid} native result={restored.outputs} nodes=0 fresh interpreter; latest committed')
        finally:
            restored.close()
        persister.delete_process_checkpoints(pid)
        assert persister.get_process_checkpoints(pid) == []
    finally:
        process.close()


def test_interrupted_update_preserves_previous_checkpoint(persister, monkeypatch):
    process = NativeProcess(inputs={'value': 1})
    try:
        persister.save_checkpoint(process)
        process.execute()

        def fail_replace(source: Path, destination: Path) -> None:
            raise OSError('interrupted before atomic replacement')

        monkeypatch.setattr(checkpoint_store.os, 'replace', fail_replace)
        with pytest.raises(PersistenceError, match='interrupted before atomic replacement'):
            persister.save_checkpoint(process)
        restored = t.cast(Process, persister.load_checkpoint(process.pid).decode())
        try:
            assert not restored.has_terminated()
            assert restored.outputs == {}
        finally:
            restored.close()
        directory = get_manager().get_profile_storage().get_checkpoint_directory() / 'executions-v1'
        assert len(list(directory.iterdir())) == 1
    finally:
        process.close()


@pytest.mark.parametrize(
    'content,message', [(b'future-format', 'unsupported checkpoint'), (None, 'corrupt checkpoint')]
)
def test_missing_corrupt_and_unsupported_checkpoints(persister, content, message):
    missing = uuid4()
    persister.delete_checkpoint(missing)
    with pytest.raises(PersistenceError, match='has no saved checkpoint'):
        persister.load_checkpoint(missing)
    process = NativeProcess(inputs={'value': 1})
    try:
        persister.save_checkpoint(process)
        path = get_manager().get_profile_storage().get_checkpoint_directory() / 'executions-v1' / f'{process.pid}.pkl'
        path.write_bytes(content if content is not None else path.read_bytes()[:-1])
        with pytest.raises(PersistenceError, match=message):
            persister.load_checkpoint(process.pid)
    finally:
        process.close()


def test_node_gc_and_backup_retention_do_not_discard_executions(persister):
    storage = get_manager().get_profile_storage()
    process = NativeProcess(inputs={'value': 1})
    try:
        persister.save_checkpoint(process)
        assert storage.delete_orphaned_checkpoint_files(only_sealed=False) == []
        with storage.checkpoint_store.retain_files():
            with pytest.raises(PersistenceError, match='retained by a reader/backup'):
                persister.delete_checkpoint(process.pid)
            assert len(persister.get_checkpoints()) == 1
        persister.delete_checkpoint(process.pid)
        assert persister.get_checkpoints() == []
        persister.delete_checkpoint(process.pid)
    finally:
        process.close()


def test_invalid_identity_and_tags_rejected(persister):
    with pytest.raises(PersistenceError, match='identity must be a UUID'):
        persister.load_checkpoint('../foreign-profile')
    with pytest.raises(NotImplementedError, match='tags are not supported'):
        persister.load_checkpoint(uuid4(), tag='old')


def test_profile_backup_includes_execution_namespace(persister, tmp_path):
    storage = get_manager().get_profile_storage()
    process = NativeProcess(inputs={'value': 1})
    try:
        persister.save_checkpoint(process)
        directory = storage.get_checkpoint_directory()
        staged = directory / 'executions-v1' / '.unfinished'
        staged.write_bytes(b'not published')
        storage.backup(str(tmp_path))
        backup = tmp_path / 'last-backup' / directory.name / 'executions-v1'
        assert (backup / f'{process.pid}.pkl').read_bytes() == (
            directory / 'executions-v1' / f'{process.pid}.pkl'
        ).read_bytes()
        assert not (backup / '.unfinished').exists()
        assert len(persister.get_process_checkpoints(process.pid)) == 1
    finally:
        process.close()
