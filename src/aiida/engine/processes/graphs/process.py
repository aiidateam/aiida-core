###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Execute static graphs and Python-valued task functions on the process engine."""

from __future__ import annotations

import functools
import typing as t
from collections.abc import Mapping, MutableMapping

from aiida.common.exceptions import GraphTypeCheckError, GraphValidationError
from aiida.common.extendeddicts import AttributesFrozendict
from aiida.common.lang import override
from aiida.common.links import LinkType
from aiida.common.processes import ProcessState
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.graphs.inputs import _at, _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import Dependency, GraphIR, Source, TaskCall, _input_ports_at
from aiida.engine.processes.graphs.run import GraphRun, _Start
from aiida.engine.processes.graphs.tasks import TaskProcess, _merge_task_metadata, _needs_metadata
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR, PortNamespace, checkpoint_leaves
from aiida.engine.processes.process import Process
from aiida.engine.processes.process_spec import GraphProcessSpec, ProcessSpec
from aiida.engine.processes.states import Wait
from aiida.orm import Dict, GraphNode, Node, ProcessNode

__all__ = ('GraphProcess',)


def _store_run_nodes(data: t.Any) -> None:
    """Store every unstored node in checkpointable run state, without adding provenance links.

    Nested scopes normalize their inputs into ORM nodes (defaults included), mirroring what a nested
    child process used to store as its own inputs. The single root process never links these scope
    inputs: workflows must not `CREATE` scientific outputs, and scope labels would collide with the
    root inputs. Standalone storage keeps the nodes checkpoint-serializable while leaving provenance
    to the child tasks that consume them.
    """
    if isinstance(data, Node):
        if not data.is_stored:
            data.store()
    elif isinstance(data, Mapping):
        for value in data.values():
            _store_run_nodes(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            _store_run_nodes(value)


def _flatten_scope_nodes(data: t.Any, prefix: str = '') -> dict[str, Node]:
    """Flatten nested scope values to link labels, keeping node values only."""
    flattened: dict[str, Node] = {}
    if isinstance(data, Node):
        if prefix:
            flattened[prefix] = data
    elif isinstance(data, Mapping):
        for name, value in data.items():
            label = f'{prefix}{PORT_NAMESPACE_SEPARATOR}{name}' if prefix else str(name)
            flattened.update(_flatten_scope_nodes(value, label))
    return flattened


def _durable_scope_outputs(ports: PortNamespace, values: Mapping[str, t.Any]) -> dict[str, t.Any]:
    """Keep only the durable leaves of a scope's resolved outputs."""
    durable: dict[str, t.Any] = {}
    for name, port in ports.items():
        if name not in values:
            continue
        value = values[name]
        if isinstance(port, PortNamespace):
            if isinstance(value, Mapping):
                nested = _durable_scope_outputs(port, value)
                if nested:
                    durable[name] = nested
        elif port.durable:
            durable[name] = value
    return durable


def _serialize_graph_inputs(graph: GraphIR, given: Mapping[str, t.Any]) -> dict[str, t.Any]:
    """Validate the graph's launch inputs and inputs routed directly to process calls."""
    namespace = graph.build_input_namespace()
    prepared = _prepare_graph_inputs(namespace, given, graph.identifier)
    serialized = namespace.serialize(prepared)
    if serialized is None:
        msg = 'graph inputs serialized to `None`; expected a mapping.'
        raise GraphValidationError(msg)
    runtime = namespace.prepare(serialized).runtime
    assert isinstance(runtime, Mapping)
    error = namespace.validate(runtime)
    if error is not None:
        raise GraphValidationError(error)
    for edge in graph.dependencies:
        if not isinstance(edge, Dependency) or edge.source is not Source.GRAPH_INPUT:
            continue
        name, path = edge.source_port, edge.target_port
        try:
            value = _at(serialized, name)
        except KeyError:
            continue
        step = graph.step(edge.target)
        for port in _input_ports_at(step, path):
            prepared_value = port.prepare(value).runtime
            if isinstance(port, PortNamespace):
                if prepared_value is not None and not isinstance(prepared_value, Mapping):
                    msg = f'process input `{step.name}.{path}` expects a namespace.'
                    raise GraphValidationError(msg)
                error = port.validate(prepared_value)
            else:
                error = port.validate(prepared_value)
            if error is not None:
                raise GraphValidationError(error)
    return serialized


class GraphProcess(Process):
    """Dispatch the runs chosen by GraphRun and return their existing data nodes."""

    _node_class = GraphNode
    _spec_class = GraphProcessSpec
    _GRAPH = 'graph'
    _GRAPH_INPUTS = 'graph_inputs'
    _TASK_METADATA = 'task_metadata'

    @classmethod
    def define(cls, spec: ProcessSpec) -> None:  # type: ignore[override]
        """Declare the stored graph and its per-instance inputs namespace."""
        super().define(spec)
        spec.input(cls._GRAPH, valid_type=Dict)
        # The stored graph supplies the fixed contract for these per-instance ports.
        spec.input_namespace(cls._GRAPH_INPUTS, dynamic=True, required=False)
        # `CalcJob` metadata keyed by call site name, separate from graph inputs.
        spec.input(cls._TASK_METADATA, valid_type=Dict, required=False, is_metadata=False)
        spec.outputs.dynamic = True
        spec.exit_code(400, 'ERROR_TASK_FAILED', message='The step `{task}` did not finish successfully.')

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        self._run: GraphRun | None = None
        self._scope_nodes: dict[str, GraphNode] = {}
        self._watched_pks: set[int] = set()
        super().__init__(*args, **kwargs)

    @override
    def _create_and_setup_db_record(self) -> t.Any:
        graph = GraphIR.from_dict(self.inputs[self._GRAPH].get_dict())
        if self.get_parent_calc() is None:
            self._validate_root_outputs(graph)
        stored = _serialize_graph_inputs(graph, dict(self.inputs.get(self._GRAPH_INPUTS, {})))
        self._input_sources = AttributesFrozendict({**self._input_sources, self._GRAPH_INPUTS: stored})
        self._parsed_inputs = AttributesFrozendict(
            {**self.inputs, self._GRAPH_INPUTS: graph.build_input_namespace().prepare(stored).runtime}
        )
        self._run = GraphRun(graph=graph, given=stored)
        return super()._create_and_setup_db_record()

    @override
    def _setup_db_record(self) -> None:
        super()._setup_db_record()
        if self._graph.has_checkpoint_ports:
            self.node.base.caching.is_valid_cache = False

    @classmethod
    def _launch_inputs(
        cls, body: GraphIR, inputs: dict[str, t.Any], task_metadata: Mapping[str, Mapping[str, t.Any]] | None = None
    ) -> dict[str, t.Any]:
        """Fill graph arguments and stash `CalcJob` metadata by call site."""
        prepared = _prepare_graph_inputs(body.build_input_namespace(), inputs, body.identifier)
        return {
            cls._GRAPH: Dict(dict=body.to_dict()),
            cls._GRAPH_INPUTS: prepared,
            **({cls._TASK_METADATA: Dict(dict=dict(task_metadata))} if task_metadata else {}),
        }

    @property
    @override
    def output_ports(self) -> PortNamespace:
        """Return the static outputs declared by the stored graph."""
        return self._graph.build_output_namespace()

    @staticmethod
    def _validate_root_outputs(body: GraphIR) -> None:
        if body.checkpoint_outputs:
            msg = f'root graph outputs cannot be checkpoint-only: {list(body.checkpoint_outputs)}.'
            raise GraphValidationError(msg)

    @override
    def _flat_inputs(self) -> dict[str, t.Any]:
        """Link durable graph inputs under the launch envelope, omitting checkpoint-only leaves."""
        if self._provenance_inputs is None:
            inputs = self.spec().inputs.serialize(dict(self._input_sources))
            flattened = dict(self._flatten_inputs(self.spec().inputs, inputs))
            prefix = f'{self._GRAPH_INPUTS}{PORT_NAMESPACE_SEPARATOR}'
            flattened = {name: value for name, value in flattened.items() if not name.startswith(prefix)}
            boundary = self._graph.build_input_namespace()
            boundary_inputs = dict(self._flatten_inputs(boundary, self._input_sources.get(self._GRAPH_INPUTS, {})))
            flattened.update({f'{prefix}{name}': value for name, value in boundary_inputs.items()})
            self._provenance_inputs = flattened
        return dict(self._provenance_inputs)

    @property
    def _run_state(self) -> GraphRun:
        """Return the scheduling progress initialized at launch or restored from a checkpoint."""
        assert self._run is not None
        return self._run

    @property
    def _graph(self) -> GraphIR:
        """Return the static graph this process executes."""
        return self._run_state.graph

    @override
    def save_instance_state(self, out_state: MutableMapping[str, t.Any], save_context: t.Any) -> None:
        """Checkpoint the scheduling progress and the graph input sources."""
        super().save_instance_state(out_state, save_context)
        run_state = self._run_state.to_dict()
        # Scope inputs must be stored before encoding: checkpoints reference nodes by UUID.
        _store_run_nodes(run_state)
        out_state['run'] = run_state
        out_state['graph_input_sources'] = self._encode_input_args(
            dict(self._input_sources.get(self._GRAPH_INPUTS, {}))
        )

    @override
    def load_instance_state(self, saved_state: MutableMapping[str, t.Any], load_context: t.Any) -> None:
        """Restore the scheduling progress and the graph input sources."""
        super().load_instance_state(saved_state, load_context)
        self._scope_nodes = {}
        self._watched_pks = set()
        self._input_sources = AttributesFrozendict(
            {**self._input_sources, self._GRAPH_INPUTS: self._decode_input_args(saved_state['graph_input_sources'])}
        )
        graph = GraphIR.from_dict(self.inputs[self._GRAPH].get_dict())
        self._run = GraphRun.from_dict(
            graph=graph,
            given=_serialize_graph_inputs(graph, dict(self._input_sources[self._GRAPH_INPUTS])),
            data=saved_state['run'],
        )
        self._parsed_inputs = AttributesFrozendict(
            {
                **self.inputs,
                self._GRAPH_INPUTS: self._graph.build_input_namespace()
                .prepare(self._input_sources[self._GRAPH_INPUTS])
                .runtime,
            }
        )
        # A restored `Waiting` state is not re-entered, so `on_wait` does not fire; re-arm the callbacks.
        if self._run_state.pending:
            self._watch_pending()

    @override
    async def run(self) -> t.Any:
        """Dispatch one scheduling step; the engine re-enters `_do_step` until no steps pend."""
        return self._do_step()

    def _do_step(self) -> t.Any:
        """Dispatch the ready tasks, running synchronous ones inline until children pend or settle."""
        while True:
            step = self._run_state.step()
            if self.node.is_stored:
                self._sync_scope_nodes()
            for start in step.starts:
                self._submit(start)
            if step.checkpoint:
                self._save_checkpoint()
                continue
            if self._run_state.pending:
                return Wait(self._do_step, 'waiting for dispatched tasks')
            if not step.starts:
                break
        return self._finish()

    def _submit(self, start: _Start) -> None:
        """Submit one task under the scope node that owns it, or run it inline."""
        process_class: type[Process]
        if isinstance(start.step, TaskCall):
            process_class, inputs = start.step.spec.execution_process_class, start.inputs
        else:
            msg = f'unsupported step `{start.step.name}`.'
            raise GraphTypeCheckError(msg)
        scope_key, _ = self._run_state._locate(start.instance)
        caller, prefix = self._scope_owner(scope_key)
        label = start.instance.removeprefix(prefix)
        if _needs_metadata(start.step):
            stored = self._stored_task_metadata()
            inputs = _merge_task_metadata(start.step, stored, inputs)
        metadata = {**inputs.get('metadata', {}), 'call_link_label': label}
        if issubclass(process_class, TaskProcess) and process_class.checkpoint_ports():
            metadata['disable_cache'] = True
        if issubclass(process_class, TaskProcess):
            self._run_inline(start, process_class, inputs, metadata, caller)
            return
        node = self._submit_for(caller, process_class, {**inputs, 'metadata': metadata})
        assert node.pk is not None
        self._run_state.started(start.instance, node.pk)
        self.report(f'dispatched step `{start.instance}` as {node.pk}')

    def _submit_for(self, caller: ProcessNode, process: type[Process], inputs: dict[str, t.Any]) -> ProcessNode:
        """Submit one task so its `CALL` link records the scope node, not the root."""
        if caller is self.node:
            return self.submit(process, **inputs)
        assert caller.pk is not None
        with self._call_as(caller.pk):
            return self.submit(process, **inputs)

    def _run_inline(
        self,
        start: _Start,
        process_class: type[TaskProcess],
        inputs: dict[str, t.Any],
        metadata: dict[str, t.Any],
        caller: ProcessNode,
    ) -> None:
        """Execute one function task synchronously, recording its node like a finished child.

        The task runs on this runner with its scope node as its parent, so its node carries
        the same input, output, and call links a submitted child would. A raising task
        excepts its node instead of the graph, so the run records the failure and exits
        with `ERROR_TASK_FAILED` like any unsuccessful task run.
        """
        parent = self.node if caller is self.node else caller
        assert parent.pk is not None
        process = process_class(inputs={**inputs, 'metadata': metadata}, runner=self.runner, parent_pid=parent.pk)
        try:
            process.execute()
        except Exception as exception:
            msg = f'task `{start.instance}` raised {type(exception).__name__}: {exception}'
            self.report(msg)
        else:
            self.report(f'ran task `{start.instance}` as {process.node.pk}')
        node = process.node
        assert node.pk is not None
        self._run_state.started(start.instance, node.pk)
        self._run_state.completed(start.instance, node.pk)

    def _scope_owner(self, scope_key: str) -> tuple[ProcessNode, str]:
        """Return the nearest scope node owning `scope_key` and its prefix in the label space."""
        state = self._run_state
        key = scope_key
        while True:
            scope = state.scopes[key]
            if self.node.is_stored and scope.get('kind') in ('subgraph', 'branch', 'loop'):
                if key not in self._scope_nodes:
                    self._scope_nodes[key] = self._enter_scope(key)
                return self._scope_nodes[key], scope['prefix']
            if (parent := scope['parent']) is None:
                return self.node, ''
            key = parent

    @staticmethod
    def _called_at(caller: ProcessNode, label: str) -> ProcessNode | None:
        """Return the child already called at one label, if any."""
        links = caller.base.links.get_outgoing(link_type=LinkType.CALL, link_label_filter=label)
        for entry in links:
            if entry.link_label == label:
                assert isinstance(entry.node, ProcessNode)
                return entry.node
        return None

    def _enter_scope(self, scope_key: str) -> GraphNode:
        """Record one in-process scope as a `GraphNode` called by its enclosing scope."""
        state = self._run_state
        scope = state.scopes[scope_key]
        parent = scope['parent']
        assert parent is not None
        caller, prefix = self._scope_owner(parent)
        label = scope['prefix'].removeprefix(prefix).removesuffix(PORT_NAMESPACE_SEPARATOR)
        given = scope.get('given', {})
        _store_run_nodes(given)
        node = self._called_at(caller, label)
        if node is None:
            template = state._template_of(scope_key)
            node = GraphNode(backend=self.node.backend)
            node.set_process_type(self.build_process_type())
            node.set_process_label(template.identifier or label)
            node.set_process_state(ProcessState.RUNNING)
            node.base.attributes.set_many(
                {GraphNode.GRAPH_DEFINITION_KEY: template.to_dict(), GraphNode.EXECUTOR_UUID_KEY: self.node.uuid}
            )
            node.base.links.add_incoming(caller, LinkType.CALL, label)
            for name, value in _flatten_scope_nodes(given).items():
                if not value.is_stored:
                    value.store()
                node.base.links.add_incoming(value, LinkType.INPUT, name)
            node.store()
            if template.has_checkpoint_ports:
                node.base.caching.is_valid_cache = False
        assert isinstance(node, GraphNode)
        return node

    def _sync_scope_nodes(self) -> None:
        """Record one `GraphNode` per in-process scope and publish the outputs of finished scopes."""
        state = self._run_state
        for key, scope in state.scopes.items():
            if scope.get('kind') in ('subgraph', 'branch', 'loop') and key not in self._scope_nodes:
                self._scope_nodes[key] = self._enter_scope(key)
        for key in reversed(list(self._scope_nodes)):
            if key not in state.scopes:
                continue
            node = self._scope_nodes[key]
            if node.is_sealed or not state._scope_complete(key):
                continue
            if state._scope_ok(key):
                self._publish_scope_outputs(key, node)

    def _publish_scope_outputs(self, key: str, node: GraphNode) -> None:
        """Link one finished scope's durable outputs back to its record, then seal it."""
        template = self._run_state._template_of(key)
        durable = _durable_scope_outputs(template.build_output_namespace(), self._run_state._scope_outputs(key))
        recorded = {entry.link_label for entry in node.base.links.get_outgoing(link_type=LinkType.RETURN)}
        for label, value in _flatten_scope_nodes(durable).items():
            if label in recorded:
                continue
            if not value.is_stored:
                value.store()
            value.base.links.add_incoming(node, LinkType.RETURN, label)
        if not node.is_sealed:
            self._finish_scope(node, ExitCode())

    @staticmethod
    def _finish_scope(node: GraphNode, exit_code: ExitCode) -> None:
        """Seal one scope record with its exit code."""
        node.set_exit_status(exit_code.status)
        node.set_exit_message(exit_code.message)
        node.set_process_state(ProcessState.FINISHED)
        node.seal()

    def _graph_calls(self) -> t.Iterator[tuple[ProcessNode, bool]]:
        """Walk calls through inline scope nodes, but not through independently scheduled children."""
        pending = list(self.node.called)
        while pending:
            child = pending.pop()
            inline = (
                isinstance(child, GraphNode)
                and child.base.attributes.get(GraphNode.EXECUTOR_UUID_KEY, None) == self.node.uuid
            )
            yield child, inline
            if inline:
                pending.extend(child.called)

    @override
    def _active_called_processes(self) -> list[ProcessNode]:
        return [child for child, inline in self._graph_calls() if not inline and not child.is_terminated]

    @override
    def on_terminated(self) -> None:
        """Seal any scope record still open when the graph process terminates."""
        if not self._enable_persistence and self.node.is_stored and self._graph.has_checkpoint_ports:
            self.node.backend.checkpoint_store.discard_all(node_uuid=self.node.uuid)
        if self.node.is_stored:
            for child, inline in self._graph_calls():
                if not inline or child.is_sealed:
                    continue
                assert isinstance(child, GraphNode)
                if self.node.is_failed:
                    exit_code = ExitCode(self.node.exit_status or 0, self.node.exit_message)
                    self._finish_scope(child, exit_code)
                else:
                    if (exception := self.node.exception) is not None:
                        child.set_exception(exception)
                    process_state = self.node.process_state
                    assert process_state is not None
                    child.set_process_state(ProcessState.KILLED if self.node.is_finished else process_state)
                    child.seal()
        super().on_terminated()

    def _stored_task_metadata(self) -> dict[str, t.Any]:
        """Return the launch metadata stored by call site name."""
        stored = self.inputs.get(self._TASK_METADATA, None)
        return stored.get_dict() if stored is not None else {}

    @override
    def on_wait(self, awaitables: t.Sequence[t.Awaitable]) -> None:
        """Watch the dispatched steps so their finish resumes this process."""
        super().on_wait(awaitables)
        self._watch_pending()

    def _watch_pending(self) -> None:
        """Register one finish callback per pending step."""
        for instance, pk in self._run_state.pending.items():
            if pk in self._watched_pks:
                continue
            self._watched_pks.add(pk)
            self.runner.call_on_process_finish(
                pk, functools.partial(self.call_soon, self._on_step_finished, instance, pk)
            )

    def _on_step_finished(self, instance: str, pk: int) -> None:
        """Record one finished step instance and resume a waiting graph."""
        self._run_state.completed(instance, pk)
        if self.state == ProcessState.WAITING:
            self.resume()

    def _finish(self) -> ExitCode | None:
        """Return the step failure exit code, or expose the graph outputs."""
        self._sync_scope_nodes()
        state = self._run_state
        if state.failed:
            failed = state.failed[0]
            if missing := state.missing_outputs(failed):
                self.report(f'step `{failed}` finished without its declared outputs {missing}')
            for message in state.mistyped_outputs(failed):
                self.report(f'step `{failed}` {message}')
            return self.exit_codes.ERROR_TASK_FAILED.format(task=failed)
        self._store_outputs(state.outputs())
        return None

    def _store_outputs(self, values: Mapping[str, t.Any]) -> None:
        """Store graph outputs, publishing checkpoint-only leaves to the caller."""
        from aiida.engine._checkpoint_pickle import validate_port_value
        from aiida.engine.processes.graphs._checkpoint_outputs import publish_outputs

        checkpoint: dict[str, t.Any] = {}
        skip = object()

        def separate(port: t.Any, value: t.Any, path: str) -> t.Any:
            if isinstance(port, PortNamespace):
                if value is None:
                    if port.required:
                        msg = f'graph output `{path}` is required but missing.'
                        raise GraphValidationError(msg)
                    return None
                if not isinstance(value, Mapping):
                    msg = f'graph output `{path}` must match its declared namespace.'
                    raise GraphValidationError(msg)
                result: dict[str, t.Any] = {}
                for name, child in port.items():
                    if name in value:
                        nested = separate(child, value[name], f'{path}.{name}' if path else name)
                        if nested is not skip:
                            result[name] = nested
                return result or None
            if port.durable:
                return value
            validate_port_value(path, value)
            checkpoint[path] = value
            return skip

        for name, value in values.items():
            if name not in self.output_ports:
                self.out(name, value)
                continue
            separated = separate(self.output_ports[name], value, name)
            if separated is not skip and separated is not None:
                self.out(name, separated)
        if next(checkpoint_leaves(self.output_ports), None) is not None:
            publish_outputs(self.node, checkpoint)

    @override
    def _build_process_label(self) -> str:
        if self._graph.identifier:
            return self._graph.identifier
        # Control-flow children carry no identifier; they take the step name they were dispatched under.
        label = (self.inputs.get('metadata', {}) or {}).get('call_link_label')
        if self.get_parent_calc() is not None and isinstance(label, str) and label:
            return label
        return super()._build_process_label()
