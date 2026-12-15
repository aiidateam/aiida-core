###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""UUID-addressed durable processes with no scientific provenance records."""

from __future__ import annotations

import asyncio
import logging
import typing as t
from collections.abc import Hashable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from typing_extensions import override

from aiida.brokers.communicator import Communicator
from aiida.common.exceptions import InvalidOperation
from aiida.common.processes import ProcessState
from aiida.engine._process_creation import check_process_creation
from aiida.engine.persistence import ExecutionCheckpointPersister
from aiida.engine.processes.exceptions import PersistenceError
from aiida.engine.processes.generic.process import Process
from aiida.engine.processes.persistence import CheckpointContext
from aiida.engine.processes.states import State

EXECUTION_PREFIX: t.Final[str] = 'execution:'


def execution_id_from_reference(reference: str) -> UUID:
    """Parse an exact internal continuation reference, never a filesystem path."""
    if reference.startswith(EXECUTION_PREFIX):
        try:
            execution_id: UUID = UUID(reference.removeprefix(EXECUTION_PREFIX))
        except ValueError as exception:
            msg: str = f'Invalid execution continuation reference: {reference!r}.'
            raise PersistenceError(msg) from exception
        if reference == f'{EXECUTION_PREFIX}{execution_id}':
            return execution_id
    msg = f'Invalid execution continuation reference: {reference!r}.'
    raise PersistenceError(msg)


class ExecutionProcess(Process):
    """Use the generic engine lifecycle with retained UUID checkpoints/native outputs.

    Every entered state and pause/play commits a checkpoint to the loaded profile.
    Worker/task ownership remains the broker's responsibility. This base does not
    select graph/task placement policy or create ORM nodes. Synchronous user code
    occupies its executing runner until it returns control to the engine.
    """

    def __init__(
        self,
        inputs: dict[str, object] | None = None,
        pid: Hashable | None = None,
        logger: logging.Logger | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        communicator: Communicator | None = None,
        *,
        persister: ExecutionCheckpointPersister,
    ) -> None:
        """Bind profile-owned persistence before entering the initial state."""
        self._execution_persister: ExecutionCheckpointPersister = persister
        super().__init__(inputs=inputs, pid=pid, logger=logger, loop=loop, communicator=communicator)

    @override
    def load_instance_state(self, saved_state: MutableMapping[str, t.Any], load_context: CheckpointContext) -> None:
        if 'execution_persister' not in load_context:
            msg: str = 'Restoring an execution requires a profile-owned execution checkpoint persister in the context.'
            raise PersistenceError(msg)
        self._execution_persister = t.cast(ExecutionCheckpointPersister, load_context.execution_persister)
        super().load_instance_state(saved_state, load_context)

    def _save_execution_checkpoint(self) -> None:
        self._execution_persister.save_checkpoint(self)

    @override
    def on_create(self) -> None:
        check_process_creation()
        super().on_create()

    @override
    def on_entered(self, from_state: State | None) -> None:
        self._save_execution_checkpoint()
        super().on_entered(from_state)

    @override
    def on_paused(self, msg: str | None = None) -> None:
        super().on_paused(msg)
        self._save_execution_checkpoint()

    @override
    def on_playing(self) -> None:
        super().on_playing()
        self._save_execution_checkpoint()


@t.runtime_checkable
class ExecutionLaunchable(t.Protocol):
    """An opt-in declaration supplying a native process and validated launch inputs."""

    @property
    def execution_process_class(self) -> type[ExecutionProcess]:
        """Return the native process class for an unrecorded launch."""
        ...

    def get_execution_inputs(self, **inputs: t.Any) -> dict[str, object]:
        """Validate/build the declaration and normalize this invocation's inputs."""
        ...


def is_execution_launch(process: object, inputs: Mapping[str, object]) -> t.TypeGuard[ExecutionLaunchable]:
    """Select only explicit unrecorded launches of declarations supporting native execution."""
    metadata: object = inputs.get('metadata')
    return (
        isinstance(process, ExecutionLaunchable)
        and isinstance(metadata, Mapping)
        and metadata.get('store_provenance') is False
    )


@dataclass(frozen=True)
class ExecutionHandle:
    """Provisional identity-only handle; operations explicitly bind a profile resource.

    :param execution_id: stable UUID addressing the latest committed execution checkpoint.
    :param profile_uuid: profile identity that must match the explicitly supplied persister.
    """

    execution_id: UUID
    profile_uuid: str

    def _check_profile(self, persister: ExecutionCheckpointPersister) -> None:
        if persister.profile_uuid != self.profile_uuid:
            msg: str = (
                f'Execution {self.execution_id} belongs to profile {self.profile_uuid}, not {persister.profile_uuid}.'
            )
            raise InvalidOperation(msg)

    @contextmanager
    def _process(self, persister: ExecutionCheckpointPersister) -> Iterator[Process]:
        self._check_profile(persister)
        process: Process = t.cast(
            Process,
            persister.load_checkpoint(self.execution_id).decode(CheckpointContext(execution_persister=persister)),
        )
        try:
            yield process
        finally:
            future = process.future()
            if future.done() and not future.cancelled():
                # Status/deletion inspections must not leak unobserved exception futures.
                _ = future.exception()
            process.close()

    def status(self, *, persister: ExecutionCheckpointPersister) -> ProcessState:
        """Return the latest committed state.

        :param persister: profile-owned execution checkpoint resource.
        :raises PersistenceError: if the checkpoint is missing, cleaned, or incompatible.
        """
        with self._process(persister) as process:
            state = process.state
            if not isinstance(state, ProcessState):
                msg: str = f'Execution {self.execution_id} has an unsupported process state: {state!r}.'
                raise PersistenceError(msg)
            return state

    def result(self, *, persister: ExecutionCheckpointPersister) -> dict[str, object]:
        """Retrieve retained native results, raising if pending, failed, killed, or missing.

        Retrieval does not delete the checkpoint. Failed/killed processes re-raise
        their recorded engine exception. A cleaned result is indistinguishable
        from an unknown execution address; no scientific tombstone is created.

        :param persister: profile-owned execution checkpoint resource.
        :raises InvalidOperation: if the execution is pending or belongs to another profile.
        :raises PersistenceError: if the checkpoint cannot be loaded.
        """
        with self._process(persister) as process:
            if not process.has_terminated():
                msg: str = f'Execution {self.execution_id} has not terminated; native results are not ready.'
                raise InvalidOperation(msg)
            return dict(process.future().result())

    def delete(self, *, persister: ExecutionCheckpointPersister) -> None:
        """Release a terminated execution/result; safe to retry after success.

        :param persister: profile-owned execution checkpoint resource.
        :raises InvalidOperation: if the execution is active or belongs to another profile.
        :raises PersistenceError: if retention defers deletion or the checkpoint cannot be read.
        """
        self._check_profile(persister)
        try:
            with self._process(persister) as process:
                if not process.has_terminated():
                    msg: str = f'Execution {self.execution_id} is active; terminate it before deleting its checkpoint.'
                    raise InvalidOperation(msg)
        except PersistenceError as exception:
            if isinstance(exception.__cause__, FileNotFoundError):
                return
            raise
        persister.delete_checkpoint(self.execution_id)
