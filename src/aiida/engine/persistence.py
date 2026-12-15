###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Definition of AiiDA's checkpoint repository and object loader helpers."""

import logging
import pickle
import re
import traceback
import typing as t
from collections.abc import Hashable
from uuid import UUID

from aiida.common.lang import override
from aiida.common.loaders import DefaultObjectLoader as ObjectLoader
from aiida.common.loaders import get_object_loader
from aiida.engine import _checkpoint_pickle
from aiida.engine.processes import persistence as process_persistence
from aiida.engine.processes.exceptions import PersistenceError
from aiida.orm.implementation.checkpoint_store import CheckpointBytes, CheckpointStore

if t.TYPE_CHECKING:
    from aiida.engine.processes.generic.process import Process as GenericProcess
    from aiida.engine.processes.process import Process
    from aiida.orm.implementation.storage_backend import StorageBackend

__all__ = ('AiidaCheckpointPersister', 'ExecutionCheckpointPersister', 'ObjectLoader', 'get_object_loader')

LOGGER = logging.getLogger(__name__)


_PICKLE_PREFIX: t.Final[str] = 'checkpoint-pickle-v1:'


def _checkpoint_digest(*, checkpoint: str | None) -> str | None:
    """Return the digest of a supported checkpoint reference, or `None`."""
    if checkpoint is None or not checkpoint.startswith(_PICKLE_PREFIX):
        return None
    digest: str = checkpoint.removeprefix(_PICKLE_PREFIX)
    return digest if re.fullmatch(r'[0-9a-f]{64}', digest) else None


class AiidaCheckpointPersister(process_persistence.CheckpointPersister):
    """Store checkpoints in profile files with references on process nodes."""

    def save_checkpoint(self, process: 'Process', tag: str | None = None):  # type: ignore[override]
        """Persist a Process instance.

        :param process: :class:`aiida.engine.Process`
        :param tag: optional checkpoint identifier to allow distinguishing multiple checkpoints for the same process
        :raises: :class:`PersistenceError` Raised if there was a problem saving the checkpoint
        """
        LOGGER.debug('Persisting process<%d>', process.pid)

        if tag is not None:
            raise NotImplementedError('Checkpoint tags not supported yet')

        try:
            payload = process_persistence.CheckpointPayload.from_object(
                process, process_persistence.CheckpointContext(loader=get_object_loader())
            )
        except ImportError:
            msg = f"Failed to create a checkpoint payload for '{process}': {traceback.format_exc()}"
            raise PersistenceError(msg)

        try:
            node = process.node
            store = node.backend.checkpoint_store
            previous = node.checkpoint
            data = CheckpointBytes(content=_checkpoint_pickle.dumps(payload))
            reference = f'{_PICKLE_PREFIX}{data.digest}'

            # A missing file (external deletion, partial restore) must be rewritten even when the
            # reference is unchanged, otherwise the node keeps a permanently dangling reference. A present
            # file is revalidated since mere existence cannot prove readability or digest integrity.
            up_to_date = reference == previous
            if up_to_date:
                try:
                    store.read(node_uuid=node.uuid, digest=data.digest)
                except (ValueError, OSError):
                    up_to_date = False
            if up_to_date:
                LOGGER.debug('checkpoint of process<%d> is unchanged, so nothing is written', process.pid)
            else:
                # The bytes go in first, so the attribute never refers to a file that was not written.
                store.write(node_uuid=node.uuid, data=data)
                node.set_checkpoint(checkpoint=reference)
                previous_digest = _checkpoint_digest(checkpoint=previous)
                if previous_digest is not None and previous_digest != data.digest:
                    # Only now, since until the attribute refers to the new file the old one is what revives it.
                    store.discard_one(node_uuid=node.uuid, digest=previous_digest)
        except Exception:
            msg = f"Failed to store a checkpoint for '{process}': {traceback.format_exc()}"
            raise PersistenceError(msg)

        return payload

    def load_checkpoint(self, pid: Hashable, tag: str | None = None) -> process_persistence.CheckpointPayload:
        """Load a process from a persisted checkpoint by its process id.

        Checkpoints can execute Python code during deserialization. Only load from trusted profiles.

        :param pid: the process id of the :class:`aiida.engine.processes.generic.process.Process`
        :param tag: optional checkpoint identifier to allow retrieving a specific sub checkpoint
        :return: a checkpoint payload with the process state
        :rtype: :class:`aiida.engine.processes.persistence.CheckpointPayload`
        :raises: :class:`PersistenceError` Raised if there was a problem loading the checkpoint
        """
        from aiida.common.exceptions import MultipleObjectsError, NotExistent
        from aiida.manage import get_manager
        from aiida.orm import load_node

        if tag is not None:
            raise NotImplementedError('Checkpoint tags not supported yet')

        store = get_manager().get_profile_storage().checkpoint_store

        with store.retain_files():
            try:
                calculation = load_node(pid)
            except (MultipleObjectsError, NotExistent):
                msg = f'Failed to load the node for process<{pid}>: {traceback.format_exc()}'
                raise PersistenceError(msg)

            checkpoint = calculation.checkpoint

            if checkpoint is None:
                msg = f'Calculation<{calculation.pk}> does not have a saved checkpoint'
                raise PersistenceError(msg)

            if not checkpoint.startswith(_PICKLE_PREFIX):
                msg = f'Process<{pid}> has an unsupported checkpoint format.'
                raise PersistenceError(msg)

            try:
                data = store.read(node_uuid=calculation.uuid, digest=checkpoint.removeprefix(_PICKLE_PREFIX))
                payload = _checkpoint_pickle.loads_unsafe(data)
            except Exception:
                msg = f'Failed to load the checkpoint for process<{pid}>: {traceback.format_exc()}'
                raise PersistenceError(msg)

        return payload

    def get_checkpoints(self):
        """Return a list of all the current persisted process checkpoints

        :return: list of PersistedCheckpoint tuples with element containing the process id and optional checkpoint tag.
        """

    def get_process_checkpoints(self, pid: Hashable):
        """Return a list of all the current persisted process checkpoints for the specified process.

        :param pid: the process pid
        :return: list of PersistedCheckpoint tuples with element containing the process id and optional checkpoint tag.
        """

    def delete_checkpoint(self, pid: Hashable, tag: str | None = None) -> None:
        """Delete a persisted process checkpoint, where no error will be raised if the checkpoint does not exist.

        :param pid: the process id of the :class:`aiida.engine.processes.generic.process.Process`
        :param tag: optional checkpoint identifier to allow retrieving a specific sub checkpoint
        """
        from aiida.orm import load_node

        calc = load_node(pid)
        # Attribute first, matching the write: a kill leaves an unreferenced file, never a dangling reference.
        calc.delete_checkpoint()
        calc.backend.checkpoint_store.discard_all(node_uuid=calc.uuid)

    def delete_process_checkpoints(self, pid: Hashable):
        """Delete all persisted checkpoints related to the given process id.

        :param pid: the process id of the :class:`aiida.engine.processes.process.Process`
        """


class ExecutionCheckpointPersister(process_persistence.CheckpointPersister):
    """Persist generic processes by stable UUID without creating scientific records.

    Checkpoints and completed native results remain in profile storage until the
    caller explicitly deletes them. Deserialization requires a trusted profile
    and the original process class/import environment. This persister alone does
    not select launch policy, schedule a worker, or coordinate concurrent writers.
    """

    def __init__(self, storage: 'StorageBackend') -> None:
        self._store: CheckpointStore = storage.checkpoint_store
        self._profile_uuid: str = storage.profile.uuid

    @property
    def profile_uuid(self) -> str:
        """Return the profile identity bound to this persistence resource."""
        return self._profile_uuid

    @staticmethod
    def _execution_id(pid: Hashable, tag: str | None) -> UUID:
        if tag is not None:
            raise NotImplementedError('Execution checkpoint tags are not supported')
        try:
            execution_id: UUID = UUID(str(pid))
        except ValueError as exception:
            msg: str = f'Execution checkpoint identity must be a UUID, got {pid!r}.'
            raise PersistenceError(msg) from exception
        return execution_id

    @override
    def save_checkpoint(self, process: 'GenericProcess', tag: str | None = None) -> None:
        """Atomically commit the latest state at the process's stable execution UUID."""
        execution_id: UUID = self._execution_id(process.pid, tag)
        payload: process_persistence.CheckpointPayload = process_persistence.CheckpointPayload.from_object(process)
        data: CheckpointBytes = CheckpointBytes(content=_checkpoint_pickle.dumps(payload))
        try:
            self._store.write_execution(execution_id=execution_id, data=data)
        except OSError as exception:
            msg: str = f'Failed to commit execution checkpoint {execution_id}: {exception}'
            raise PersistenceError(msg) from exception

    @override
    def load_checkpoint(self, pid: Hashable, tag: str | None = None) -> process_persistence.CheckpointPayload:
        """Load the latest committed checkpoint, distinguishing missing and invalid state."""
        execution_id: UUID = self._execution_id(pid, tag)
        try:
            with self._store.retain_files():
                content: bytes = self._store.read_execution(execution_id=execution_id)
                return _checkpoint_pickle.loads_unsafe(content)
        except FileNotFoundError as exception:
            msg: str = f'Execution {execution_id} has no saved checkpoint.'
            raise PersistenceError(msg) from exception
        except (OSError, ValueError, pickle.PickleError, EOFError, ImportError, AttributeError, TypeError) as exception:
            msg = f'Cannot restore execution checkpoint {execution_id}: {exception}'
            raise PersistenceError(msg) from exception

    @override
    def get_checkpoints(self) -> list[process_persistence.PersistedCheckpoint]:
        """List retained execution identities without loading executable payloads."""
        return [process_persistence.PersistedCheckpoint(pid, None) for pid in self._store.iter_executions()]

    @override
    def get_process_checkpoints(self, pid: Hashable) -> list[process_persistence.PersistedCheckpoint]:
        """List the latest checkpoint if this execution address is retained."""
        execution_id: UUID = self._execution_id(pid, None)
        return [checkpoint for checkpoint in self.get_checkpoints() if checkpoint.pid == execution_id]

    @override
    def delete_checkpoint(self, pid: Hashable, tag: str | None = None) -> None:
        """Explicitly release a retained execution and native result; safe to retry."""
        execution_id: UUID = self._execution_id(pid, tag)
        if not self._store.discard_execution(execution_id=execution_id):
            msg: str = (
                f'Execution {execution_id} is retained by a reader/backup or unavailable file locking; '
                'retry cleanup after exclusive profile access is available.'
            )
            raise PersistenceError(msg)

    @override
    def delete_process_checkpoints(self, pid: Hashable) -> None:
        """Release this execution's retained checkpoint/result."""
        self.delete_checkpoint(pid)
