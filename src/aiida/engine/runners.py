###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Runners that can run and submit processes."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import signal
import threading
import typing as t
import uuid
from collections.abc import Callable

from aiida.brokers import communicator as broker_communicator
from aiida.brokers.filters import BroadcastFilter
from aiida.common import exceptions
from aiida.engine import transports, utils
from aiida.engine.persistence import ExecutionCheckpointPersister
from aiida.engine.processes import FunctionProcess, Process, ProcessState, futures
from aiida.engine.processes.calcjobs import manager
from aiida.engine.processes.communications import RemoteProcessThreadController, wrap_communicator
from aiida.engine.processes.events import get_or_create_event_loop
from aiida.engine.processes.execution import (
    EXECUTION_PREFIX,
    ExecutionHandle,
    ExecutionLaunchable,
    ExecutionProcess,
    is_execution_launch,
)
from aiida.engine.processes.greenback import run_until_complete
from aiida.engine.processes.persistence import CheckpointPersister
from aiida.engine.utils import Launchable
from aiida.orm import ProcessNode, load_node
from aiida.plugins.utils import PluginVersionProvider

__all__ = ('Runner',)

LOGGER = logging.getLogger(__name__)


class ResultAndNode(t.NamedTuple):
    result: dict[str, t.Any]
    node: ProcessNode


class ResultAndPk(t.NamedTuple):
    result: dict[str, t.Any]
    pk: int | None


TYPE_RUN_PROCESS = Process | type[Process] | Launchable
TYPE_SUBMIT_PROCESS = Process | type[Process] | Launchable


def _validate_broker_target(process: TYPE_SUBMIT_PROCESS) -> None:
    # Instantiation may store a node, so reject inline-only functions beforehand.
    target = process.process_class if isinstance(process, Launchable) else process
    if isinstance(target, FunctionProcess) or (isinstance(target, type) and issubclass(target, FunctionProcess)):
        msg = 'cannot submit a process function to the daemon; run it in this process instead.'
        raise exceptions.InvalidOperation(msg)


class Runner:
    """Class that can launch processes by running in the current interpreter or by submitting them to the daemon."""

    _persister: CheckpointPersister | None = None
    _communicator: broker_communicator.Communicator | None = None
    _controller: RemoteProcessThreadController | None = None
    _closed: bool = False

    def __init__(
        self,
        poll_interval: int | float = 0,
        loop: asyncio.AbstractEventLoop | None = None,
        communicator: broker_communicator.Communicator | None = None,
        broker_submit: bool = False,
        persister: CheckpointPersister | None = None,
        execution_persister: ExecutionCheckpointPersister | None = None,
    ):
        """Construct a new runner.

        :param poll_interval: interval in seconds between polling for status of active sub processes
        :param loop: an asyncio event loop, if none is suppled a new one will be created
        :param communicator: the communicator to use
        :param broker_submit: if True, processes will be submitted to the broker, otherwise they will be scheduled here
        :param persister: the persister to use to persist processes

        """
        assert not (broker_submit and persister is None), (
            'Must supply a persister if you want to submit using communicator'
        )

        self._loop = loop if loop else get_or_create_event_loop()
        self._poll_interval = poll_interval
        self._broker_submit = broker_submit
        self._transport = transports.TransportQueue(self._loop)
        self._job_manager = manager.JobManager(self._transport)
        self._persister = persister
        self._execution_persister: ExecutionCheckpointPersister | None = execution_persister
        self._plugin_version_provider = PluginVersionProvider()
        self._process_tasks: set[asyncio.Task[t.Any]] = set()
        self._process_finish_callbacks: dict[int, list[Callable[[], t.Any]]] = {}

        if communicator is not None:
            self._communicator = wrap_communicator(communicator, self._loop)
            self._controller = RemoteProcessThreadController(communicator)
        elif self._broker_submit:
            LOGGER.warning('Disabling broker submission, no communicator provided')
            self._broker_submit = False

    def __enter__(self) -> Runner:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        """Get the event loop of this runner."""
        return self._loop

    @property
    def transport(self) -> transports.TransportQueue:
        return self._transport

    @property
    def persister(self) -> CheckpointPersister | None:
        """Get the persister used by this runner."""
        return self._persister

    @property
    def execution_persister(self) -> ExecutionCheckpointPersister:
        """Return profile-owned execution persistence, or fail before native process creation."""
        if self._execution_persister is None:
            msg = 'This runner has no profile-owned execution persister; construct it with execution persistence.'
            raise exceptions.InvalidOperation(msg)
        return self._execution_persister

    def instantiate_execution(self, declaration: ExecutionLaunchable, **inputs: t.Any) -> ExecutionProcess:
        """Use one native declaration-validation and runtime-input path for every launch."""
        assert not self._closed
        persister: ExecutionCheckpointPersister = self.execution_persister
        prepared: dict[str, object] = declaration.get_execution_inputs(**inputs)
        process = declaration.execution_process_class(inputs=prepared, persister=persister, loop=self.loop)
        assert isinstance(process, ExecutionProcess)
        return process

    def submit_execution(self, declaration: ExecutionLaunchable, **inputs: t.Any) -> ExecutionHandle:
        """Submit a native execution to this runner's broker, returning a retained-result handle."""
        if self.controller is None:
            msg = 'Cannot submit an execution without a broker controller; use run for local execution.'
            raise exceptions.InvalidOperation(msg)
        process: ExecutionProcess = self.instantiate_execution(declaration, **inputs)
        handle: ExecutionHandle = ExecutionHandle(uuid.UUID(str(process.pid)), self.execution_persister.profile_uuid)
        process.close()
        self.controller.continue_process(f'{EXECUTION_PREFIX}{handle.execution_id}', nowait=False, no_reply=True)
        return handle

    def _schedule_execution(self, declaration: ExecutionLaunchable, inputs: dict[str, t.Any]) -> ExecutionHandle:
        process: ExecutionProcess = self.instantiate_execution(declaration, **inputs)
        handle: ExecutionHandle = ExecutionHandle(uuid.UUID(str(process.pid)), self.execution_persister.profile_uuid)
        task: asyncio.Task[None] = self.loop.create_task(process.step_until_terminated())
        self._process_tasks.add(task)
        task.add_done_callback(self._process_tasks.discard)
        return handle

    def _run_execution(self, declaration: ExecutionLaunchable, inputs: dict[str, t.Any]) -> dict[str, object]:
        process: ExecutionProcess = self.instantiate_execution(declaration, **inputs)
        handle: ExecutionHandle = ExecutionHandle(uuid.UUID(str(process.pid)), self.execution_persister.profile_uuid)
        try:
            process.execute()
            result: dict[str, object] = handle.result(persister=self.execution_persister)
        finally:
            process.close()
        # A successful blocking run retrieves its result; no detached execution needs retention.
        handle.delete(persister=self.execution_persister)
        return result

    @property
    def communicator(self) -> broker_communicator.Communicator | None:
        """Get the communicator used by this runner."""
        return self._communicator

    @property
    def plugin_version_provider(self) -> PluginVersionProvider:
        return self._plugin_version_provider

    @property
    def job_manager(self) -> manager.JobManager:
        return self._job_manager

    @property
    def controller(self) -> RemoteProcessThreadController | None:
        """Get the controller used by this runner."""
        return self._controller

    @property
    def is_daemon_runner(self) -> bool:
        """Return whether the runner is a daemon runner, which means it submits processes over a broker.

        :return: True if the runner is a daemon runner
        """
        return self._broker_submit

    def is_closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        """Start the internal event loop."""
        self._loop.run_forever()

    def stop(self) -> None:
        """Stop the internal event loop."""
        self._loop.stop()

    def run_until_complete(self, future: asyncio.Future) -> t.Any:
        """Run the loop until the future has finished and return the result."""

        with utils.loop_scope(self._loop):
            return run_until_complete(self._loop, future)

    def close(self) -> None:
        """Close the runner by stopping the loop."""
        assert not self._closed
        self.stop()
        if not self._loop.is_running():
            self._loop.close()
        self._closed = True

    def instantiate_process(self, process: TYPE_RUN_PROCESS, **inputs):
        from aiida.engine.utils import instantiate_process

        return instantiate_process(self, process, **inputs)

    def submit(self, process: TYPE_SUBMIT_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any):
        """Submit the process with the supplied inputs to this runner immediately returning control to the interpreter.

        The return value will be the calculation node of the submitted process

        :param process: the process class, instance, builder, or process function to submit
        :param inputs: the inputs to be passed to the process
        :return: the calculation node of the process
        """
        assert not self._closed

        inputs = utils.prepare_inputs(inputs, **kwargs)
        if is_execution_launch(process, inputs):
            if self._broker_submit:
                return self.submit_execution(process, **inputs)
            return self._schedule_execution(process, inputs)
        if self._broker_submit:
            _validate_broker_target(process)
        process_inited = self.instantiate_process(process, **inputs)

        if not process_inited.metadata.store_provenance:
            raise exceptions.InvalidOperation('cannot submit a process with `store_provenance=False`')

        if process_inited.metadata.get('dry_run', False):
            raise exceptions.InvalidOperation('cannot submit a process from within another with `dry_run=True`')

        if self._broker_submit:
            assert self.persister is not None, 'runner does not have a persister'
            assert self.controller is not None, 'runner does not have a controller'
            self.persister.save_checkpoint(process_inited)
            process_inited.close()
            self.controller.continue_process(process_inited.pid, nowait=False, no_reply=True)
        else:
            self._start_process_task(process_inited)

        return process_inited.node

    def schedule(
        self, process: TYPE_SUBMIT_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any
    ) -> ProcessNode:
        """Schedule a process to be executed by this runner.

        :param process: the process class, instance, builder, or process function to schedule
        :param inputs: the inputs to be passed to the process
        :return: the calculation node of the process
        """
        assert not self._closed

        inputs = utils.prepare_inputs(inputs, **kwargs)
        process_inited = self.instantiate_process(process, **inputs)
        self._start_process_task(process_inited)
        return process_inited.node

    def _start_process_task(self, process: Process) -> None:
        """Step the process to termination in a task on the runner's event loop.

        The task notifies the finish callbacks registered for the process once it ends.
        """
        task = self.loop.create_task(process.step_until_terminated())
        self._process_tasks.add(task)
        task.add_done_callback(self._process_tasks.discard)
        task.add_done_callback(functools.partial(self._notify_process_finish, process))

    def _run(
        self, process: TYPE_RUN_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any
    ) -> tuple[dict[str, t.Any], ProcessNode]:
        """Run the process with the supplied inputs in this runner that will block until the process is completed.

        The return value will be the results of the completed process

        :param process: the process class, instance, builder, or process function to run
        :param inputs: the inputs to be passed to the process
        :return: tuple of the outputs of the process and the calculation node
        """
        assert not self._closed

        inputs = utils.prepare_inputs(inputs, **kwargs)
        if is_execution_launch(process, inputs):
            msg = 'Unrecorded executions have no process node or PK; use run or submit and its ExecutionHandle.'
            raise exceptions.InvalidOperation(msg)

        if utils.is_process_function(process):
            # Inline shortcut: a process function always runs in-process, so resolving it through
            # `instantiate_process` first would only rebuild the same call. `schedule` stays on the protocol.
            result, node = process.run_get_node(**inputs)  # type: ignore[union-attr]
            return result, node

        with utils.loop_scope(self.loop):
            process_inited = self.instantiate_process(process, **inputs)

            def kill_process(_num, _frame):
                """Send the kill signal to the process in the current scope."""
                if process_inited.is_killing:
                    LOGGER.warning('runner received interrupt, process %s already being killed', process_inited.pid)
                    return
                LOGGER.critical('runner received interrupt, killing process %s', process_inited.pid)
                process_inited.kill(msg_text='Process was killed because the runner received an interrupt')

            original_handler_int = signal.getsignal(signal.SIGINT)
            original_handler_term = signal.getsignal(signal.SIGTERM)

            try:
                signal.signal(signal.SIGINT, kill_process)
                signal.signal(signal.SIGTERM, kill_process)
                process_inited.execute()
            finally:
                signal.signal(signal.SIGINT, original_handler_int)
                signal.signal(signal.SIGTERM, original_handler_term)

            return process_inited.outputs, process_inited.node

    def run(
        self, process: TYPE_RUN_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any
    ) -> dict[str, t.Any]:
        """Run the process with the supplied inputs in this runner that will block until the process is completed.

        The return value will be the results of the completed process

        :param process: the process class, instance, builder, or process function to run
        :param inputs: the inputs to be passed to the process
        :return: the outputs of the process
        """
        inputs = utils.prepare_inputs(inputs, **kwargs)
        if is_execution_launch(process, inputs):
            return self._run_execution(process, inputs)
        result, _ = self._run(process, inputs)
        return result

    def run_get_node(
        self, process: TYPE_RUN_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any
    ) -> ResultAndNode:
        """Run the process with the supplied inputs in this runner that will block until the process is completed.

        The return value will be the results of the completed process

        :param process: the process class, instance, builder, or process function to run
        :param inputs: the inputs to be passed to the process
        :return: tuple of the outputs of the process and the calculation node
        """
        result, node = self._run(process, inputs, **kwargs)
        return ResultAndNode(result, node)

    def run_get_pk(
        self, process: TYPE_RUN_PROCESS, inputs: dict[str, t.Any] | None = None, **kwargs: t.Any
    ) -> ResultAndPk:
        """Run the process with the supplied inputs in this runner that will block until the process is completed.

        The return value will be the results of the completed process

        :param process: the process class, instance, builder, or process function to run
        :param inputs: the inputs to be passed to the process
        :return: tuple of the outputs of the process and process node pk
        """
        result, node = self._run(process, inputs, **kwargs)
        return ResultAndPk(result, node.pk)

    def call_on_process_finish(self, pk: int, callback: Callable[[], t.Any]) -> None:
        """Schedule a callback when the process of the given pk is terminated.

        This method will add a broadcast subscriber that will listen for state changes of the target process to be
        terminated. As a fail-safe, a polling-mechanism is used to check the state of the process, should the broadcast
        message be missed by the subscriber, in order to prevent the caller to wait indefinitely.

        :param pk: pk of the process
        :param callback: function to be called upon process termination
        """
        node = load_node(pk=pk)
        subscriber_identifier = str(uuid.uuid4())
        event = threading.Event()

        def inline_callback(event, *args, **kwargs):
            """Callback to wrap the actual callback, that will always remove the subscriber that will be registered.

            As soon as the callback is called successfully once, the `event` instance is toggled, such that if this
            inline callback is called a second time, the actual callback is not called again.
            """
            if event.is_set():
                return

            try:
                callback()
            finally:
                event.set()
                if self.communicator:
                    self.communicator.remove_broadcast_subscriber(subscriber_identifier)
                self._discard_process_finish_callback(pk, finish_callback)

        finish_callback = functools.partial(inline_callback, event)

        broadcast_filter = BroadcastFilter(functools.partial(inline_callback, event), sender=pk)
        for state in [ProcessState.FINISHED, ProcessState.KILLED, ProcessState.EXCEPTED]:
            broadcast_filter.add_subject_filter(f'state_changed.*.{state.value}')

        if self.communicator:
            LOGGER.info('adding subscriber for broadcasts of %d', pk)
            self.communicator.add_broadcast_subscriber(broadcast_filter, subscriber_identifier)
        elif not self._broker_submit and not node.is_terminated:
            # Local runners have no broadcast to learn about the terminal state of a scheduled
            # process; the process notifies the registered callbacks as soon as it finishes.
            self._process_finish_callbacks.setdefault(pk, []).append(finish_callback)
        self._poll_process(node, finish_callback)

    def _notify_process_finish(self, process: Process, _task: asyncio.Task[t.Any]) -> None:
        """Call the finish callbacks of a locally scheduled process once it reaches a terminal state."""
        node = process.node
        if node.pk is None or not node.is_terminated:
            return
        for callback in self._process_finish_callbacks.pop(node.pk, ()):
            self._loop.call_soon(callback)

    def _discard_process_finish_callback(self, pk: int, callback: Callable[[], t.Any]) -> None:
        """Remove a finish callback that already fired through another path, such as the polling fallback."""
        callbacks = self._process_finish_callbacks.get(pk, [])
        with contextlib.suppress(ValueError):
            callbacks.remove(callback)
        if not callbacks:
            self._process_finish_callbacks.pop(pk, None)

    def get_process_future(self, pk: int) -> futures.ProcessFuture:
        """Return a future for a process.

        The future will have the process node as the result when finished.

        :return: A future representing the completion of the process node
        """
        return futures.ProcessFuture(pk, self._loop, self._poll_interval, self._communicator)

    def _poll_process(self, node, callback):
        """Check whether the process state of the node is terminated and call the callback or reschedule it.

        :param node: the process node
        :param callback: callback to be called when process is terminated
        """
        if node.is_terminated:
            args = [node.__class__.__name__, node.pk]
            LOGGER.info('%s<%d> confirmed to be terminated by backup polling mechanism', *args)
            self._loop.call_soon(callback)
        else:
            self._loop.call_later(self._poll_interval, self._poll_process, node, callback)
