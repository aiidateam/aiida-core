###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The AiiDA process class"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import enum
import inspect
import logging
import traceback
import typing as t
from collections.abc import Hashable, Iterable, Iterator, Mapping, MutableMapping
from functools import partial
from types import TracebackType
from uuid import UUID

from aio_pika.exceptions import ConnectionClosed

from aiida import orm
from aiida.brokers.exceptions import UnroutableError
from aiida.common import _callables as callables
from aiida.common import exceptions
from aiida.common.extendeddicts import AttributeDict, AttributesFrozendict
from aiida.common.lang import classproperty, override
from aiida.common.links import LinkType
from aiida.common.log import LOG_LEVEL_REPORT
from aiida.common.processes import ProcessState
from aiida.engine.processes import exceptions as process_exceptions
from aiida.engine.processes import persistence as process_persistence
from aiida.engine.processes import states as process_states
from aiida.engine.processes.builder import ProcessBuilder
from aiida.engine.processes.exit_code import ExitCode, ExitCodesNamespace
from aiida.engine.processes.generic import futures
from aiida.engine.processes.generic.process import Process as ProcessBase
from aiida.engine.processes.greenback import run_until_complete
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR, InputPort, OutputPort, PortNamespace
from aiida.engine.processes.process_spec import ProcessSpec
from aiida.engine.processes.states import Finished
from aiida.engine.processes.utils import prune_mapping
from aiida.engine.utils import InterruptableFuture
from aiida.orm.implementation.utils import clean_value
from aiida.orm.nodes.process.calculation.calcjob import CalcJobNode

if t.TYPE_CHECKING:
    from aiida.engine.runners import Runner

__all__ = ('Process', 'ProcessState')

LOGGER = logging.getLogger(__name__)


def _with_runtime_values(port: InputPort | PortNamespace | None, original: t.Any, runtime: t.Any) -> t.Any:
    """Rebuild a supplied mapping shape holding runtime values.

    Prepared trees may hold injected defaults absent from the supplied inputs;
    following the supplied space keeps those out of the raw inputs.
    """
    if isinstance(port, PortNamespace) and isinstance(original, Mapping) and isinstance(runtime, Mapping):
        return AttributesFrozendict(
            {key: _with_runtime_values(port.get(key), original[key], runtime[key]) for key in original}
        )
    return runtime


def _copy_nested_mappings(value: t.Any) -> t.Any:
    """Recursively copy nested mappings without cloning the values they hold."""
    if isinstance(value, Mapping):
        return {key: _copy_nested_mappings(subvalue) for key, subvalue in value.items()}
    return value


@process_persistence.auto_persist('_parent_pid', '_enable_persistence')
class Process(ProcessBase):
    """This class represents an AiiDA process which can be executed and will
    have full provenance saved in the database.
    """

    _cancelling_scheduler_job: asyncio.Task | None = None
    _node_class = orm.ProcessNode
    _spec_class = ProcessSpec

    _binds_process_class: t.ClassVar[bool] = True
    """Whether to bind the runtime class to the process's Python node instance."""

    SINGLE_OUTPUT_LINKNAME: str = 'result'

    class SaveKeys(enum.Enum):
        """Keys used to identify things in the saved instance state payload."""

        CALC_ID = 'calc_id'

    @classmethod
    def spec(cls) -> ProcessSpec:
        return super().spec()  # type: ignore[return-value]

    @property
    @override
    def output_ports(self) -> PortNamespace:
        """Return the AiiDA output namespace for this process instance."""
        return self.spec().outputs

    @classmethod
    def define(cls, spec: ProcessSpec) -> None:  # type: ignore[override]
        """Define the specification of the process, including its inputs, outputs and known exit codes.

        A `metadata` input namespace is defined, with optional ports that are not stored in the database.

        """
        super().define(spec)
        spec.input_namespace(spec.metadata_key, required=False, is_metadata=True)
        spec.input(
            f'{spec.metadata_key}.store_provenance',
            valid_type=bool,
            default=True,
            help='If set to `False` provenance will not be stored in the database.',
        )
        spec.input(
            f'{spec.metadata_key}.description',
            valid_type=str,
            required=False,
            help='Description to set on the process node.',
        )
        spec.input(
            f'{spec.metadata_key}.label', valid_type=str, required=False, help='Label to set on the process node.'
        )
        spec.input(
            f'{spec.metadata_key}.call_link_label',
            valid_type=str,
            default='CALL',
            help='The label to use for the `CALL` link if the process is called by another process.',
        )
        spec.input(
            'metadata.disable_cache',
            required=False,
            valid_type=bool,
            help='Do not consider the cache for this process, ignoring all other caching configuration rules.',
        )
        spec.inputs.valid_type = (orm.Data,)
        spec.inputs.dynamic = False  # Settings a ``valid_type`` automatically makes it dynamic, so we reset it again
        spec.exit_code(
            1, 'ERROR_UNSPECIFIED', invalidates_cache=True, message='The process has failed with an unspecified error.'
        )
        spec.exit_code(
            2, 'ERROR_LEGACY_FAILURE', invalidates_cache=True, message='The process failed with legacy failure mode.'
        )
        spec.exit_code(
            10, 'ERROR_INVALID_OUTPUT', invalidates_cache=True, message='The process returned an invalid output.'
        )
        spec.exit_code(
            11,
            'ERROR_MISSING_OUTPUT',
            invalidates_cache=True,
            message='The process did not register a required output.',
        )

    @classmethod
    def get_builder(cls) -> ProcessBuilder:
        return ProcessBuilder(cls)

    @classmethod
    def get_or_create_db_record(cls) -> orm.ProcessNode:
        """Create a process node that represents what happened in this process.

        :return: A process node
        """
        return cls._node_class()

    def __init__(
        self,
        inputs: dict[str, t.Any] | None = None,
        logger: logging.Logger | None = None,
        runner: Runner | None = None,
        parent_pid: int | None = None,
        enable_persistence: bool = True,
    ) -> None:
        """Process constructor.

        :param inputs: process inputs
        :param logger: aiida logger
        :param runner: process runner
        :param parent_pid: id of parent process
        :param enable_persistence: whether to persist this process

        """
        from aiida.manage import manager

        self._runner = runner if runner is not None else manager.get_manager().get_runner()
        self._input_sources: AttributesFrozendict = AttributesFrozendict({})
        self._provenance_inputs: dict[str, t.Any] | None = None
        # assert self._runner.communicator is not None, 'communicator not set for runner'

        super().__init__(
            inputs=inputs,
            logger=logger,
            loop=self._runner.loop,
            communicator=self._runner.communicator,
        )

        self._node: orm.ProcessNode | None = None
        self._parent_pid = parent_pid
        self._enable_persistence = enable_persistence
        if self._enable_persistence and self.runner.persister is None:
            self.logger.warning('Disabling persistence, runner does not have a persister')
            self._enable_persistence = False

    def init(self) -> None:
        super().init()
        if self._logger is None:
            self._set_logger(self.node.logger)

    @classmethod
    def get_exit_statuses(cls, exit_code_labels: Iterable[str]) -> list[int]:
        """Return the exit status (integers) for the given exit code labels.

        :param exit_code_labels: a list of strings that reference exit code labels of this process class
        :return: list of exit status integers that correspond to the given exit code labels
        :raises AttributeError: if at least one of the labels does not correspond to an existing exit code
        """
        exit_codes = cls.exit_codes
        return [getattr(exit_codes, label).status for label in exit_code_labels]

    @classproperty
    def exit_codes(cls) -> ExitCodesNamespace:  # noqa: N805
        """Return the namespace of exit codes defined for this WorkChain through its ProcessSpec.

        The namespace supports getitem and getattr operations with an ExitCode label to retrieve a specific code.
        Additionally, the namespace can also be called with either the exit code integer status to retrieve it.

        :returns: ExitCodesNamespace of ExitCode named tuples

        """
        return cls.spec().exit_codes

    @classproperty
    def spec_metadata(cls) -> PortNamespace:  # noqa: N805
        """Return the metadata port namespace of the process specification of this process."""
        return cls.spec().inputs['metadata']  # type: ignore[return-value]

    @property
    def node(self) -> orm.ProcessNode:
        """Return the ProcessNode used by this process to represent itself in the database.

        :return: instance of sub class of ProcessNode
        """
        assert self._node is not None
        return self._node

    @property
    def uuid(self) -> str:  # type: ignore[override]
        """Return the UUID of the process which corresponds to the UUID of its associated `ProcessNode`.

        :return: the UUID associated to this process instance
        """
        return self.node.uuid

    @property
    def inputs(self) -> AttributesFrozendict:
        """Return the inputs attribute dictionary or an empty one.

        This overrides the property of the base class because that can also return ``None``. This override ensures
        calling functions that they will always get an instance of ``AttributesFrozenDict``.
        """
        return super().inputs or AttributesFrozendict()

    @property
    def metadata(self) -> AttributeDict:
        """Return the metadata that were specified when this process instance was launched.

        :return: metadata dictionary

        """
        try:
            return self.inputs.metadata
        except (AssertionError, AttributeError):
            return AttributeDict()

    def _save_checkpoint(self) -> None:
        """Save the current state in a chechpoint if persistence is enabled and the process state is not terminal

        If the persistence call excepts with a PersistenceError after the `CREATED` state, it will be caught and a
        warning will be logged.

        :raises ~aiida.engine.processes.exceptions.PersistenceError: If the first checkpoint, saved in
            the `CREATED` state, fails. The daemon loads a submitted process from that checkpoint.
        """
        if self._enable_persistence and not self._state.is_terminal():
            if self.runner.persister is None:
                self.logger.exception(
                    'No persister set to save checkpoint, this means you will '
                    'not be able to restart in case of a crash until the next successful checkpoint.'
                )
                return None
            try:
                self.runner.persister.save_checkpoint(self)
            except process_exceptions.PersistenceError:
                if self._state.LABEL is ProcessState.CREATED:
                    raise
                self.logger.exception(
                    'Exception trying to save checkpoint, this means you will '
                    'not be able to restart in case of a crash until the next successful checkpoint.'
                )

    @override
    def save_instance_state(
        self, out_state: MutableMapping[str, t.Any], save_context: process_persistence.CheckpointContext
    ) -> None:
        """Save instance state.

        See documentation of :meth:`!ProcessBase.save_instance_state`.
        """
        super().save_instance_state(out_state, save_context)

        if self.metadata.store_provenance:
            assert self.node.is_stored

        out_state[self.SaveKeys.CALC_ID.value] = self.pid
        out_state['provenance_inputs'] = self._flat_inputs()

    def get_provenance_inputs_iterator(self) -> Iterator[tuple[str, InputPort | PortNamespace]]:
        """Get provenance input iterator.

        :rtype: filter
        """
        return filter(lambda kv: not kv[0].startswith('_'), self.inputs.items())

    @override
    def load_instance_state(
        self, saved_state: MutableMapping[str, t.Any], load_context: process_persistence.CheckpointContext | None
    ) -> None:
        """Load instance state.

        :param saved_state: saved instance state
        :param load_context:

        """
        from aiida.manage import manager

        load_context = load_context or process_persistence.CheckpointContext()
        if 'runner' in load_context:
            self._runner = load_context.runner
        else:
            self._runner = manager.get_manager().get_runner()

        load_context = load_context.copyextend(loop=self._runner.loop, communicator=self._runner.communicator)
        super().load_instance_state(saved_state, load_context)
        self._input_sources = self.raw_inputs if self.raw_inputs is not None else self.inputs
        runtime = self.spec().inputs.prepare(self.inputs).runtime
        assert isinstance(runtime, AttributesFrozendict)
        self._parsed_inputs = runtime
        if 'provenance_inputs' in saved_state:
            self._provenance_inputs = dict(saved_state['provenance_inputs'])
        else:
            # Checkpoints predating provenance inputs carry only converted values: keep the
            # original nodes from the raw inputs so provenance links still point at them.
            self._provenance_inputs = None
            inputs = self.spec().inputs.serialize(dict(self._input_sources))
            self._provenance_inputs = dict(self._flatten_inputs(self.spec().inputs, inputs))

        if self.SaveKeys.CALC_ID.value in saved_state:
            self._bind_node(orm.load_node(saved_state[self.SaveKeys.CALC_ID.value]))  # type: ignore[arg-type]
            self._pid = self.node.pk
        else:
            self._pid = self._create_and_setup_db_record()

        self.node.logger.info(f'Loaded process<{self.node.pk}> from saved state')

    def kill(self, msg_text: str | None = None, force_kill: bool = False) -> bool | futures.Future:
        """Kill the process and all the children calculations it called

        :param msg: message
        """
        self.node.logger.info(f'Request to kill Process<{self.node.pk}>')

        if self.killed():
            # Already killed
            return True

        if self.has_terminated():
            # Can't kill
            return False

        # Cancel scheduler job
        if not force_kill and isinstance(self.node, CalcJobNode):
            if self._killing:
                self._killing.cancel()

            if self._cancelling_scheduler_job:
                self._cancelling_scheduler_job.cancel()
                self.node.logger.report('Found active scheduler job cancelation that will be rescheduled.')

            from aiida.engine.processes.calcjobs.tasks import task_kill_job

            coro = self._launch_task(task_kill_job, self.node, self.runner.transport)
            self._cancelling_scheduler_job = asyncio.create_task(coro)
            try:
                run_until_complete(self.loop, self._cancelling_scheduler_job)
            except Exception as exc:
                self.node.logger.error(f'While cancelling the scheduler job an error was raised: {exc}')
                return False

        result = super().kill(msg_text, force_kill)

        had_been_terminated = self.has_terminated()

        # Only kill children if we could be killed ourselves
        if result is not False and not had_been_terminated:
            killing = []
            for child in self.node.called:
                if self.runner.controller is None:
                    self.logger.info('no controller available to kill child<%s>', child.pk)
                    continue
                try:
                    kill_request = self.runner.controller.kill_process(
                        child.pk, msg_text=f'Killed by parent<{self.node.pk}>'
                    )
                    wrapped_kill = asyncio.wrap_future(kill_request)
                    if asyncio.isfuture(wrapped_kill):
                        killing.append(wrapped_kill)
                except ConnectionClosed:
                    self.logger.info('no connection available to kill child<%s>', child.pk)
                except UnroutableError:
                    self.logger.info('kill signal was unable to reach child<%s>', child.pk)

            if asyncio.isfuture(result):
                # We ourselves are waiting to be killed so add it to the list
                killing.append(result)

            if killing:
                # We are waiting for things to be killed, so return the 'gathered' future
                kill_future = futures.gather(*killing)
                result = self.loop.create_future()

                def done(done_future: futures.Future):
                    is_all_killed = all(done_future.result())
                    result.set_result(is_all_killed)

                kill_future.add_done_callback(done)

        return result

    async def _launch_task(self, coro, *args, **kwargs):
        """Launch a coroutine as a task, making sure to make it interruptable."""
        import functools

        from aiida.engine.utils import interruptable_task

        self._task: InterruptableFuture | None

        task_fn = functools.partial(coro, *args, **kwargs)
        try:
            self._task = interruptable_task(task_fn)
            result = await self._task
            return result
        finally:
            self._task = None

    @override
    async def step_until_terminated(self) -> None:
        """Keep a greenback portal open for as long as this process is being stepped.

        Ensuring the portal here covers every way a process is driven, including the continuation tasks that the
        broker creates and that never pass through the runner.
        """
        from aiida.engine.processes.greenback import ensure_portal

        await ensure_portal()
        await super().step_until_terminated()

    @override
    def out(self, output_port: str, value: t.Any = None) -> None:
        """Attach output to output port.

        The name of the port will be used as the link label.

        :param output_port: name of output port
        :param value: value to put inside output port

        """
        if value is None:
            # In this case assume that output_port is the actual value and there is just one return value
            value = output_port
            output_port = self.SINGLE_OUTPUT_LINKNAME

        return super().out(output_port, value)

    def out_many(self, out_dict: dict[str, t.Any]) -> None:
        """Attach outputs to multiple output ports.

        Keys of the dictionary will be used as output port names, values as outputs.

        :param out_dict: output dictionary
        :type out_dict: dict
        """
        for key, value in out_dict.items():
            self.out(key, value)

    @classmethod
    def _prepare(cls, inputs: dict[str, t.Any], *, runner: Runner) -> _PreparedProcess:
        """Prepare a process without creating its node or entering its initial state.

        Engine-internal and not part of the user API. If preparation fails, the constructed process
        is closed and the original failure propagates unchanged.

        :param inputs: the process inputs.
        :param runner: the runner the process is submitted to.
        :return: a context manager owning the process until it is submitted, closing it otherwise.
        """
        process = cls._construct(inputs=inputs, runner=runner)
        assert isinstance(process, Process)
        try:
            process._prepare_inputs()
            process._serialize_provenance_inputs()
        except BaseException:
            # The failing object never reaches a caller-owned handle, so close it here
            # and let the original preparation failure propagate unchanged.
            with contextlib.suppress(Exception):
                process.close()
            raise
        return _PreparedProcess(process)

    @override
    def _pre_process_inputs(self, inputs: dict[str, t.Any]) -> AttributesFrozendict:
        """Keep provenance sources separate from the values validated and consumed at runtime."""
        prepared = super()._pre_process_inputs(inputs)
        resolved = self.spec().inputs.prepare(prepared)
        namespace = self.spec().inputs
        assert isinstance(resolved.sources, AttributesFrozendict)
        self._input_sources = resolved.sources
        self._raw_inputs = _with_runtime_values(
            namespace, self.raw_inputs if self.raw_inputs is not None else {}, resolved.runtime
        )
        self._provenance_inputs = None
        assert isinstance(resolved.runtime, AttributesFrozendict)
        return resolved.runtime

    def on_create(self) -> None:
        """Called when a Process is created."""
        super().on_create()
        # If parent PID hasn't been supplied try to get it from the stack
        if self._parent_pid is None and Process.current():
            current = Process.current()
            if isinstance(current, Process):
                self._parent_pid = current.pid  # type: ignore[assignment]
        self._pid = self._create_and_setup_db_record()

    @override
    def transition_failed(
        self, initial_state: Hashable, final_state: Hashable, exception: Exception, trace: TracebackType
    ) -> None:
        """Finalize a stored node before the base class reraises a failed CREATED entry.

        `on_create` stores the node before the `CREATED` checkpoint commits, so a checkpoint failure
        would otherwise leave a stored, unsealed, checkpoint-less node. Each finalization write is
        best-effort and the original error is always reraised.
        """
        node: orm.ProcessNode | None = self._node
        if final_state == ProcessState.CREATED and node is not None and node.is_stored:
            formatted: str = ''.join(traceback.format_exception(type(exception), exception, trace)).rstrip()
            for finalize in (
                partial(node.set_process_state, ProcessState.EXCEPTED),
                partial(node.set_exception, formatted),
                node.seal,
            ):
                try:
                    finalize()
                except Exception:  # Best-effort: a finalization failure must not mask the original error.
                    self.logger.exception('Failed to finalize process node<%s> after failed creation.', node.pk)
        super().transition_failed(initial_state, final_state, exception, trace)

    @override
    def on_entered(self, from_state: process_states.State | None) -> None:
        """After entering a new state, save a checkpoint and update the latest process state change timestamp."""
        from aiida.engine.utils import set_process_state_change_timestamp

        if self._state.LABEL is ProcessState.EXCEPTED:
            # The process is already excepted so simply update the process state on the node and let the process
            # complete the state transition to the terminal state. If another exception is raised during this exception
            # handling, the process transitioning is cut short and never makes it to the terminal state.
            self.node.set_process_state(self._state.LABEL)
            super().on_entered(from_state)
            return

        # We need to guarantee that the process state gets updated even if the ``update_outputs`` call excepts, for
        # example if the process implementation attaches an invalid output through ``Process.out``, and so we call the
        # ``ProcessNode.set_process_state`` in the finally-clause. This way the state gets properly set on the node even
        # if the process is transitioning to the terminal excepted state.
        try:
            self.update_outputs()
        except ValueError:
            raise
        finally:
            self.node.set_process_state(self._state.LABEL)  # type: ignore[arg-type]

        self._save_checkpoint()
        set_process_state_change_timestamp(self.node)

        # The updating of outputs and state has to be performed before the super is called because the super will
        # broadcast state changes and parent processes may start running again before the state change is completed. It
        # is possible that they will read the old process state and outputs that they check may not yet have been
        # attached.
        super().on_entered(from_state)

    @override
    def on_terminated(self) -> None:
        """Called when a Process enters a terminal state."""
        super().on_terminated()
        if self._enable_persistence:
            try:
                assert self.runner.persister is not None
                self.runner.persister.delete_checkpoint(self.pid)
            except Exception as error:
                self.logger.exception('Failed to delete checkpoint: %s', error)

        try:
            self.node.seal()
        except exceptions.ModificationNotAllowed:
            pass

    @override
    def on_except(self, exc_info: tuple[t.Any, Exception, TracebackType]) -> None:
        """Log the exception by calling the report method with formatted stack trace from exception info object
        and store the exception string as a node attribute

        :param exc_info: the sys.exc_info() object (type, value, traceback)
        """
        super().on_except(exc_info)
        self.node.set_exception(''.join(traceback.format_exception(exc_info[0], exc_info[1], None)).rstrip())
        self.report(''.join(traceback.format_exception(*exc_info)))

    @override
    def on_finish(self, result: int | ExitCode | None, successful: bool) -> None:
        """Set the finish status on the process node.

        :param result: result of the process
        :param successful: whether execution was successful

        """
        super().on_finish(result, successful)

        if result is None:
            if not successful:
                result = self.exit_codes.ERROR_MISSING_OUTPUT
            else:
                result = ExitCode()

        if isinstance(result, int):
            self.node.set_exit_status(result)
        elif isinstance(result, ExitCode):
            self.node.set_exit_status(result.status)
            self.node.set_exit_message(result.message)
        else:
            msg = f'the result should be an integer, ExitCode or None, got {type(result)} {result} {self.pid}'
            raise ValueError(msg)

    @override
    def on_paused(self, msg: str | None = None) -> None:
        """The Process was paused so set the paused attribute on the process node

        :param msg: message

        """
        super().on_paused(msg)
        try:
            self._save_checkpoint()
        except process_exceptions.PersistenceError:
            self.logger.exception(
                'Exception trying to save checkpoint, this means you will '
                'not be able to restart in case of a crash until the next successful checkpoint.'
            )
        self.node.pause()

    @override
    def on_playing(self) -> None:
        """The Process was unpaused so remove the paused attribute on the process node"""
        super().on_playing()
        self.node.unpause()

    @override
    def on_output_emitting(self, output_port: str, value: t.Any) -> None:
        """The process has emitted a value on the given output port.

        :param output_port: The output port name the value was emitted on
        :param value: The value emitted

        """
        super().on_output_emitting(output_port, value)

        # Note that `PortNamespaces` should be able to receive non `Data` types such as a normal dictionary
        if isinstance(output_port, OutputPort) and not isinstance(value, orm.Data):
            msg = f'Processes can only return `orm.Data` instances as output, got {value.__class__}'
            raise TypeError(msg)

    def set_status(self, status: str | None) -> None:
        """The status of the Process is about to be changed, so we reflect this is in node's attribute proxy.

        :param status: the status message

        """
        super().set_status(status)
        self.node.set_process_status(status)

    def submit(self, process: type[Process], inputs: dict[str, t.Any] | None = None, **kwargs) -> orm.ProcessNode:
        """Submit process for execution.

        :param process: The process class.
        :param inputs: The dictionary of process inputs.
        :return: The process node.
        """
        return self.runner.submit(process, inputs, **kwargs)

    @property
    def runner(self) -> Runner:
        """Get process runner."""
        return self._runner

    def get_parent_calc(self) -> orm.ProcessNode | None:
        """Get the parent process node

        :return: the parent process node if there is one

        """
        # Can't get it if we don't know our parent
        if self._parent_pid is None:
            return None

        return orm.load_node(pk=self._parent_pid)  # type: ignore[return-value]

    @classmethod
    def build_process_type(cls) -> str:
        """The process type.

        :return: string of the process type

        Note: This could be made into a property 'process_type' but in order to have it be a property of the class
        it would need to be defined in the metaclass, see https://bugs.python.org/issue20659
        """
        from aiida.plugins.entry_point import get_entry_point_string_from_class

        class_module = cls.__module__
        class_name = cls.__name__

        # If the process is a registered plugin the corresponding entry point will be used as process type
        process_type = get_entry_point_string_from_class(class_module, class_name)

        # If no entry point was found, default to fully qualified path name
        if process_type is None:
            return f'{class_module}.{class_name}'

        return process_type

    def _bind_node(self, node: orm.ProcessNode) -> None:
        """Attach the node instance and bind the runtime class when enabled."""
        self._node = node

        if self._binds_process_class:
            node._bind_process_class(process_class=type(self))

    def report(self, msg: str, *args, **kwargs) -> None:
        """Log a message to the logger, which should get saved to the database through the attached DbLogHandler.

        The pk, class name and function name of the caller are prepended to the given message

        :param msg: message to log
        :param args: args to pass to the log call
        :param kwargs: kwargs to pass to the log call

        """
        message = f'[{self.node.pk}|{self.__class__.__name__}|{inspect.stack()[1][3]}]: {msg}'
        self.logger.log(LOG_LEVEL_REPORT, message, *args, **kwargs)

    def _create_and_setup_db_record(self) -> int | UUID:
        """Create and setup the database record for this process

        :return: the uuid or pk of the process

        """
        self._bind_node(self.get_or_create_db_record())
        self._setup_db_record()
        if self.metadata.store_provenance:
            try:
                self.node.store_all()
                if self.node.is_finished_ok:
                    self._state = Finished(self, None, True)
                    for entry in self.node.base.links.get_outgoing(
                        link_type=LinkType.RETURN, include_container_members=False
                    ):
                        if entry.link_label.endswith(f'_{entry.node.pk}'):
                            continue
                        label = entry.link_label.replace(PORT_NAMESPACE_SEPARATOR, self.spec().namespace_separator)
                        self.out(label, entry.node)
                    # This is needed for CalcJob. In that case, the outputs are
                    # returned regardless of whether they end in '_pk'
                    for entry in self.node.base.links.get_outgoing(
                        link_type=LinkType.CREATE, include_container_members=False
                    ):
                        label = entry.link_label.replace(PORT_NAMESPACE_SEPARATOR, self.spec().namespace_separator)
                        self.out(label, entry.node)
            except exceptions.ModificationNotAllowed:
                # The calculation was already stored
                pass
        else:
            # Cannot persist the process if were not storing provenance because that would require a stored node
            self._enable_persistence = False

        if self.node.pk is not None:
            return self.node.pk

        return UUID(self.node.uuid)

    @override
    def _encode_input_args(self, inputs: t.Any) -> t.Any:
        """Return a copy of the nested input mappings.

        The checkpoint pickler stores nodes by reference, so copying the mappings keeps the payload
        independent of the live process without cloning the stored nodes.

        :param inputs: A mapping of the inputs as passed to the process
        :return: A copy of the nested mappings
        """
        return _copy_nested_mappings(inputs)

    @override
    def _decode_input_args(self, encoded: t.Any) -> t.Any:
        """Return a copy of the nested restored mappings.

        The decoded process must not alias the retained payload, so emitting an output after one decode
        does not leak into a later decode of the same payload.

        :param encoded: The inputs from the checkpoint payload
        :return: A copy of the nested mappings
        """
        return _copy_nested_mappings(encoded)

    def update_outputs(self) -> None:
        """Attach new outputs to the node since the last call.

        Does nothing, if self.metadata.store_provenance is False.
        """
        from aiida.orm.nodes.data.container import is_owned

        if self.metadata.store_provenance is False:
            return

        outputs_flat = {
            PORT_NAMESPACE_SEPARATOR.join(path): output
            for path, output in self._flatten_outputs(self.output_ports, self.outputs)
        }
        outputs_stored = self.node.base.links.get_outgoing(
            link_type=(LinkType.CREATE, LinkType.RETURN), include_container_members=False
        ).all_link_labels()
        outputs_new = set(outputs_flat) - set(outputs_stored)

        for link_label, output in outputs_flat.items():
            if link_label not in outputs_new:
                continue

            if isinstance(self.node, orm.TaskNode) and output.is_stored:
                output.base.links.add_incoming(self.node, LinkType.RETURN, link_label)
                continue

            if isinstance(output, orm.Data) and is_owned(output):
                if isinstance(self.node, orm.CalculationNode):
                    hint = 'call clone() explicitly to create an independent output'
                else:
                    hint = 'return the whole standalone container instead'
                msg = f'processes cannot return an owned container member ({output!r}); {hint}'
                raise exceptions.InvalidOperation(msg)

            if isinstance(self.node, orm.CalculationNode):
                if isinstance(output, orm.DataContainer) and output.is_stored:
                    msg = 'calculations must return a new container; clone a stored container before returning it'
                    raise exceptions.ValidationError(msg)
                output.base.links.add_incoming(self.node, LinkType.CREATE, link_label)
                output.store()
            elif isinstance(self.node, orm.WorkflowNode):
                output.base.links.add_incoming(self.node, LinkType.RETURN, link_label)
                output.store()

    def _build_process_label(self) -> str:
        """Construct the process label that should be set on ``ProcessNode`` instances for this process class.

        .. note:: By default this returns the name of the process class itself. It can be overridden by ``Process``
            subclasses to provide a more specific label.

        :returns: The process label to use for ``ProcessNode`` instances.
        """
        return self.__class__.__name__

    def _setup_db_record(self) -> None:
        """Create the database record for this process and the links with respect to its inputs

        This function will set various attributes on the node that serve as a proxy for attributes of the Process.
        This is essential as otherwise this information could only be introspected through the Process itself, which
        is only available to the interpreter that has it in memory. To make this data introspectable from any
        interpreter, for example for the command line interface, certain Process attributes are proxied through the
        calculation node.

        In addition, the parent calculation will be setup with a CALL link if applicable and all inputs will be
        linked up as well.
        """
        assert not self.node.is_sealed, 'process node cannot be sealed when setting up the database record'

        # Store important process attributes in the node proxy
        self.node.set_process_state(None)
        self.node.set_process_label(self._build_process_label())
        self.node.set_process_type(self.__class__.build_process_type())

        parent_calc = self.get_parent_calc()

        if parent_calc and self.metadata.store_provenance:
            if isinstance(parent_calc, orm.CalculationNode):
                raise exceptions.InvalidOperation('calling processes from a calculation type process is forbidden.')

            if isinstance(parent_calc, orm.GraphNode) or isinstance(self.node, (orm.TaskNode, orm.GraphNode)):
                self.node.base.links.add_incoming(parent_calc, LinkType.CALL, self.metadata.call_link_label)

            elif isinstance(self.node, orm.CalculationNode):
                self.node.base.links.add_incoming(parent_calc, LinkType.CALL_CALC, self.metadata.call_link_label)

            elif isinstance(self.node, orm.WorkflowNode):
                self.node.base.links.add_incoming(parent_calc, LinkType.CALL_WORK, self.metadata.call_link_label)

        self._setup_metadata(copy.copy(dict(self.inputs.metadata)))
        self._setup_version_info()
        self._setup_class_record()
        self._setup_inputs()

    def _setup_version_info(self) -> dict[str, t.Any]:
        """Store relevant plugin version information."""
        version_info = self.runner.plugin_version_provider.get_version_info(self.__class__)
        self.node.base.attributes.set_many(version_info)
        return version_info

    @classmethod
    def _source_to_record(cls) -> type | t.Callable[..., t.Any]:
        """Return the process definition for source recording."""
        return cls

    def _setup_class_record(self) -> None:
        """Record available source for a process defined in `__main__`.

        The repository retains the source after checkpoint deletion.
        """
        # Any other module may or may not be installed where the node is read, which is the situation of every
        # plugin that was uninstalled, so it is left alone.
        if self.__class__.__module__ != '__main__':
            return

        source: str | None = callables.source_of(value=self.__class__._source_to_record())

        # Nothing here is worth failing a run for.
        if source is None:
            return

        try:
            self.node.base.repository.put_object_from_bytes(
                content=source.encode(encoding='utf-8'), path=orm.ProcessNode.KEY_OBJECT_CLASS_SOURCE
            )
        except (OSError, exceptions.ModificationNotAllowed):
            return

    def _setup_metadata(self, metadata: dict) -> None:
        """Store the metadata on the ProcessNode."""
        for name, value in metadata.items():
            if name in ['store_provenance', 'dry_run', 'call_link_label', 'disable_cache']:
                continue

            if name == 'label':
                self.node.label = value
            elif name == 'description':
                self.node.description = value
            else:
                msg = f'unsupported metadata key: {name}'
                raise RuntimeError(msg)

        # Store JSON-serializable values of ``metadata`` ports in the node's attributes. Note that instead of passing in
        # the ``metadata`` inputs directly, the entire namespace of raw inputs is passed. The reason is that although
        # currently in ``aiida-core`` all input ports with ``is_metadata=True`` in the port specification are located
        # within the ``metadata`` port namespace, this may not always be the case. The ``_filter_serializable_metadata``
        # method will filter out all ports that set ``is_metadata=True`` no matter where in the namespace they are
        # defined so this approach is more robust for the future.
        raw_inputs = self.raw_inputs if self.raw_inputs is not None else {}
        provided = self.spec().inputs.prepare(raw_inputs).runtime
        serializable_inputs = self._filter_serializable_metadata(self.spec().inputs, provided)
        pruned = prune_mapping(serializable_inputs)
        self.node.set_metadata_inputs(pruned)

    def _setup_inputs(self) -> None:
        """Create the links between the input nodes and the ProcessNode that represents this process."""
        for name, node in self._flat_inputs().items():
            # Certain processes allow to specify ports with `None` as acceptable values
            if node is None:
                continue

            # Need this special case for tests that use ProcessNodes as classes
            if isinstance(self.node, (orm.TaskNode, orm.GraphNode)):
                self.node.base.links.add_incoming(node, LinkType.INPUT, name)

            elif isinstance(self.node, orm.CalculationNode):
                self.node.base.links.add_incoming(node, LinkType.INPUT_CALC, name)

            elif isinstance(self.node, orm.WorkflowNode):
                self.node.base.links.add_incoming(node, LinkType.INPUT_WORK, name)

    def _filter_serializable_metadata(
        self,
        port: InputPort | PortNamespace | None,
        port_value: t.Any,
    ) -> t.Any | None:
        """Return the inputs that correspond to ports with ``is_metadata=True`` and that are JSON serializable.

        The function is called recursively for any port namespaces.

        :param port: An ``InputPort`` or ``PortNamespace``. If an ``InputPort`` that specifies ``is_metadata=True`` the
            ``port_value`` is returned. For a ``PortNamespace`` this method is called recursively for the keys within
            the namespace and the resulting dictionary is returned, omitting ``None`` values. If either ``port`` or
            ``port_value`` is ``None``, ``None`` is returned.
        :return: The ``port_value`` where all inputs that do no correspond to a metadata port or are not JSON
            serializable, have been filtered out.
        """
        if port is None or port_value is None:
            return None

        if isinstance(port, InputPort):
            if not port.is_metadata:
                return None

            try:
                clean_value(port_value)
            except exceptions.ValidationError:
                return None
            return port_value

        result = {}

        for key, value in port_value.items():
            if key not in port:
                continue

            metadata_value = self._filter_serializable_metadata(port[key], value)  # type: ignore[arg-type]

            if metadata_value is None:
                continue

            result[key] = metadata_value

        return result or None

    def _flat_inputs(self) -> dict[str, t.Any]:
        """Return flattened provenance inputs, serializing database leaves after runtime validation.

        Original nodes are retained separately from the runtime values they supply.
        Metadata and non-database ports are omitted according to their declarations.

        :return: flat dictionary of provenance inputs.

        """
        self._serialize_provenance_inputs()
        assert self._provenance_inputs is not None
        return dict(self._provenance_inputs)

    def _serialize_provenance_inputs(self) -> None:
        """Serialize the provenance inputs once, after runtime validation."""
        if self._provenance_inputs is None:
            inputs = self.spec().inputs.serialize(dict(self._input_sources))
            self._provenance_inputs = dict(self._flatten_inputs(self.spec().inputs, inputs))

    def _flatten_inputs(
        self,
        port: InputPort | PortNamespace | None,
        port_value: t.Any,
        parent_name: str = '',
        separator: str = PORT_NAMESPACE_SEPARATOR,
    ) -> list[tuple[str, t.Any]]:
        """Function that will recursively flatten the inputs dictionary, omitting inputs for ports that
        are marked as being non database storable

        :param port: port against which to map the port value, can be InputPort or PortNamespace
        :param port_value: value for the current port, can be a Mapping
        :param parent_name: the parent key with which to prefix the keys
        :param separator: character to use for the concatenation of keys
        :return: flat list of inputs

        """
        if (port is None and isinstance(port_value, orm.Node)) or (
            isinstance(port, InputPort) and not (port.is_metadata or port.non_db)
        ):
            return [(parent_name, port_value)]

        if (port is None and isinstance(port_value, Mapping)) or isinstance(port, PortNamespace):
            items = []
            for name, value in port_value.items():
                prefixed_key = parent_name + separator + name if parent_name else name

                try:
                    nested_port = t.cast(InputPort | PortNamespace, port[name]) if port else None
                except (KeyError, TypeError):
                    nested_port = None

                if nested_port is None and isinstance(port, PortNamespace) and (port.is_metadata or port.non_db):
                    continue

                sub_items = self._flatten_inputs(
                    port=nested_port, port_value=value, parent_name=prefixed_key, separator=separator
                )
                items.extend(sub_items)
            return items

        assert (port is None) or (
            isinstance(port, InputPort) and (port.is_metadata or port.non_db)  # type: ignore[redundant-expr]
        )
        return []

    def _flatten_outputs(
        self,
        port: OutputPort | PortNamespace | None,
        port_value: t.Any,
        path: tuple[str, ...] = (),
    ) -> Iterator[tuple[tuple[str, ...], t.Any]]:
        """Yield output leaves with their original port paths."""
        if (port is None and isinstance(port_value, orm.Node)) or isinstance(port, OutputPort):
            yield path, port_value
            return

        if (port is None and isinstance(port_value, Mapping)) or isinstance(port, PortNamespace):
            for name, value in port_value.items():
                try:
                    nested_port = t.cast(OutputPort | PortNamespace, port[name]) if port else None
                except (KeyError, TypeError):
                    nested_port = None

                yield from self._flatten_outputs(nested_port, value, (*path, name))
            return

        assert port is None, port

    def exposed_inputs(
        self, process_class: type[Process], namespace: str | None = None, agglomerate: bool = True
    ) -> AttributeDict:
        """Gather a dictionary of the inputs that were exposed for a given Process class under an optional namespace.

        :param process_class: Process class whose inputs to try and retrieve
        :param namespace: PortNamespace in which to look for the inputs
        :param agglomerate: If set to true, all parent namespaces of the given ``namespace`` will also be
            searched for inputs. Inputs in lower-lying namespaces take precedence.

        :returns: exposed inputs

        """
        exposed_inputs = {}

        namespace_list = self._get_namespace_list(namespace=namespace, agglomerate=agglomerate)
        for sub_namespace in namespace_list:
            # The sub_namespace None indicates the base level sub_namespace
            if sub_namespace is None:
                inputs = self.inputs
                port_namespace = self.spec().inputs
            else:
                inputs = self.inputs
                for part in sub_namespace.split('.'):
                    inputs = inputs[part]
                try:
                    port_namespace = self.spec().inputs.get_port(sub_namespace)  # type: ignore[assignment]
                except KeyError:
                    msg = f'this process does not contain the "{sub_namespace}" input namespace'
                    raise ValueError(msg)

            # Get the list of ports that were exposed for the given Process class in the current sub_namespace
            exposed_inputs_list = self.spec()._exposed_inputs[sub_namespace][process_class]

            for name in port_namespace.ports.keys():
                if inputs and name in inputs and name in exposed_inputs_list:
                    exposed_inputs[name] = inputs[name]

        return AttributeDict(exposed_inputs)

    def exposed_outputs(
        self,
        node: orm.ProcessNode,
        process_class: type[Process],
        namespace: str | None = None,
        agglomerate: bool = True,
    ) -> AttributeDict:
        """Return the outputs which were exposed from the ``process_class`` and emitted by the specific ``node``

        :param node: process node whose outputs to try and retrieve
        :param namespace: Namespace in which to search for exposed outputs.
        :param agglomerate: If set to true, all parent namespaces of the given ``namespace`` will also
            be searched for outputs. Outputs in lower-lying namespaces take precedence.

        :returns: exposed outputs

        """
        namespace_separator = self.spec().namespace_separator

        output_key_map = {}
        # maps the exposed name to all outputs that belong to it
        top_namespace_map = collections.defaultdict(list)
        link_types = (LinkType.CREATE, LinkType.RETURN)
        process_outputs_dict = node.base.links.get_outgoing(
            link_type=link_types, include_container_members=False
        ).nested()

        for port_name in process_outputs_dict:
            top_namespace = port_name.split(namespace_separator)[0]
            top_namespace_map[top_namespace].append(port_name)

        for port_namespace in self._get_namespace_list(namespace=namespace, agglomerate=agglomerate):
            # only the top-level key is stored in _exposed_outputs
            for top_name in top_namespace_map:
                if namespace is not None and namespace not in self.spec()._exposed_outputs:
                    msg = f'the namespace `{namespace}` is not an exposed namespace.'
                    raise KeyError(msg)
                if top_name in self.spec()._exposed_outputs[port_namespace][process_class]:
                    output_key_map[top_name] = port_namespace

        result = {}

        for top_name, port_namespace in output_key_map.items():
            # collect all outputs belonging to the given top_name
            for port_name in top_namespace_map[top_name]:
                if port_namespace is None:
                    result[port_name] = process_outputs_dict[port_name]
                else:
                    result[port_namespace + namespace_separator + port_name] = process_outputs_dict[port_name]

        return AttributeDict(result)

    @staticmethod
    def _get_namespace_list(namespace: str | None = None, agglomerate: bool = True) -> list[str | None]:
        """Get the list of namespaces in a given namespace.

        :param namespace: name space
        :param agglomerate: If set to true, all parent namespaces of the given ``namespace`` will also
            be searched.

        :returns: namespace list

        """
        if not agglomerate:
            return [namespace]

        namespace_list: list[str | None] = [None]
        if namespace is not None:
            split_ns = namespace.split('.')
            namespace_list.extend(['.'.join(split_ns[:i]) for i in range(1, len(split_ns) + 1)])
        return namespace_list

    @classmethod
    def is_valid_cache(cls, node: orm.ProcessNode) -> bool:
        """Check if the given node can be cached from.

        Overriding this method allows ``Process`` sub-classes to modify when
        corresponding process nodes are considered as a cache.

        .. warning :: When overriding this method, make sure to return ``False``
            *at least* in all cases when ``super()._node.base.caching.is_valid_cache(node)``
            returns ``False``. Otherwise, the ``invalidates_cache`` keyword on exit
            codes may have no effect.

        """
        exit_status = node.exit_status
        if exit_status is None:
            return True
        try:
            return not cls.spec().exit_codes(exit_status).invalidates_cache
        except ValueError:
            return True


@t.final
class _PreparedProcess:
    """A process with validated inputs that is owned by its holder until it is submitted.

    Leaving the context closes a process that was not submitted.
    """

    def __init__(self, process: Process) -> None:
        self._process = process
        self._submitted = False

    def submit(self) -> orm.ProcessNode:
        """Enter the initial state and submit the process to its runner, which owns it from then on.

        :return: the process node.
        """
        self._process._initialize_state_machine()
        node: orm.ProcessNode = self._process.runner.submit(self._process)
        self._submitted = True
        return node

    def close(self) -> None:
        """Close the process unless it was submitted."""
        if not self._submitted:
            self._process.close()

    def __enter__(self) -> _PreparedProcess:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc_type is None:
            self.close()
            return
        try:
            self.close()
        except Exception:
            # A cleanup failure must not replace the failure being unwound; report it instead.
            LOGGER.exception('Closing a prepared process failed while unwinding another failure.')


def get_query_string_from_process_type_string(process_type_string: str) -> str:
    """Take the process type string of a Node and create the queryable type string.

    :param process_type_string: the process type string
    :type process_type_string: str

    :return: string that can be used to query for subclasses of the process type using 'LIKE <string>'
    :rtype: str
    """
    if ':' in process_type_string:
        return f'{process_type_string}.'

    path = process_type_string.rsplit('.', 2)[0]
    return f'{path}.'
