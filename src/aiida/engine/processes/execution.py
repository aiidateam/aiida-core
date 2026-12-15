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
from collections.abc import Hashable, MutableMapping
from uuid import UUID

from typing_extensions import override

from aiida.brokers.communicator import Communicator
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
