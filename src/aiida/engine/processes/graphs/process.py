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
from dataclasses import dataclass

from aiida.common.exceptions import GraphTypeCheckError, GraphValidationError
from aiida.common.extendeddicts import AttributesFrozendict
from aiida.common.lang import override
from aiida.common.loaders import get_object_loader
from aiida.common.process_failure import Failure
from aiida.common.processes import ProcessState
from aiida.engine.processes.exit_code import ExitCode, ExitCodesNamespace
from aiida.engine.processes.graphs.inputs import _at, _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import Dependency, GraphCall, GraphIR, Source, TaskCall, _input_ports_at
from aiida.engine.processes.graphs.run import GraphRun, InstanceKey, _Start
from aiida.engine.processes.graphs.runtime_config import (
    bind_runtime_config,
    copy_config,
    merge_runtime_inputs,
    subconfig_for_body,
)
from aiida.engine.processes.ports import PortNamespace
from aiida.engine.processes.process import Process
from aiida.engine.processes.process_spec import GraphProcessSpec, ProcessSpec
from aiida.engine.processes.states import Wait
from aiida.orm import Dict, GraphNode, Node
from aiida.orm.utils.serialize import serialize_data

__all__ = ('GraphProcess', 'GraphSpec')


def _store_run_nodes(data: t.Any) -> None:
    """Store every unstored node in checkpointable run state, without adding provenance links."""
    if isinstance(data, Node):
        if not data.is_stored:
            data.store()
    elif isinstance(data, Mapping):
        for value in data.values():
            _store_run_nodes(value)
    elif isinstance(data, (list, tuple)):
        for value in data:
            _store_run_nodes(value)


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


@dataclass(frozen=True)
class GraphSpec:
    """The declaration of one graph, independent of the shared process launch spec."""

    _template: GraphIR

    @property
    def inputs(self) -> PortNamespace:
        """Return the graph's declared input ports."""
        return self._template.build_input_namespace()

    @property
    def outputs(self) -> PortNamespace:
        """Return the graph's declared output ports."""
        return self._template.build_output_namespace()

    @property
    def exit_codes(self) -> ExitCodesNamespace:
        """Return the numeric exit codes of the graph process."""
        return ExitCodesNamespace(dict(GraphProcess.spec().exit_codes))

    @property
    def errors(self) -> tuple[type[Failure], ...]:
        """Return the failure classes that can propagate out of this graph."""
        loader = get_object_loader()
        failures: list[type[Failure]] = []
        for identifier in self._template.failure_types:
            kind = loader.load_object(identifier)
            if not isinstance(kind, type) or not issubclass(kind, Failure):
                msg = f'graph failure type {identifier!r} is not a Failure subclass.'
                raise GraphTypeCheckError(msg)
            failures.append(kind)
        return tuple(failures)


class GraphProcess(Process):
    """Dispatch the runs chosen by GraphRun and return their existing data nodes."""

    _node_class = GraphNode
    _spec_class = GraphProcessSpec
    _GRAPH = 'graph'
    _GRAPH_INPUTS = 'graph_inputs'
    _RUNTIME_CONFIG = 'runtime_config'

    @classmethod
    def define(cls, spec: ProcessSpec) -> None:  # type: ignore[override]
        """Declare the engine launch envelope, distinct from the scientific input links."""
        super().define(spec)
        spec.input(cls._GRAPH, valid_type=Dict)
        # The stored graph supplies the fixed contract for these per-instance ports.
        spec.input_namespace(cls._GRAPH_INPUTS, dynamic=True, required=False)
        spec.input_namespace(cls._RUNTIME_CONFIG, dynamic=True, required=False, non_db=True)
        spec.outputs.dynamic = True
        spec.exit_code(400, 'ERROR_TASK_FAILED', message='The step `{task}` did not finish successfully.')

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        self._run: GraphRun | None = None
        self._watched_pks: set[int] = set()
        self._body_nodes: dict[int, Dict] = {}
        super().__init__(*args, **kwargs)

    @override
    def _create_and_setup_db_record(self) -> t.Any:
        graph = GraphIR.from_dict(self.inputs[self._GRAPH].get_dict())
        stored = _serialize_graph_inputs(graph, dict(self.inputs.get(self._GRAPH_INPUTS, {})))
        config = bind_runtime_config(graph, self.inputs.get(self._RUNTIME_CONFIG, {}))
        _store_run_nodes(config)
        self._input_sources = AttributesFrozendict({**self._input_sources, self._GRAPH_INPUTS: stored})
        self._parsed_inputs = AttributesFrozendict(
            {
                **self.inputs,
                self._GRAPH_INPUTS: graph.build_input_namespace().prepare(stored).runtime,
                self._RUNTIME_CONFIG: config,
            }
        )
        self._run = GraphRun(graph=graph, given=stored)
        return super()._create_and_setup_db_record()

    @override
    def _setup_db_record(self) -> None:
        super()._setup_db_record()
        if config := self.inputs.get(self._RUNTIME_CONFIG):
            self.node.base.attributes.set(GraphNode.RUNTIME_CONFIG_KEY, serialize_data(config))

    @classmethod
    def _launch_inputs(
        cls, body: GraphIR, inputs: dict[str, t.Any], runtime_config: Mapping[str, t.Any] | None = None
    ) -> dict[str, t.Any]:
        """Fill workflow arguments and snapshot execution configuration before process setup."""
        if body.failure_captures:
            msg = 'cannot launch a graph body with unbound failure captures.'
            raise GraphTypeCheckError(msg)
        prepared = _prepare_graph_inputs(body.build_input_namespace(), inputs, body.identifier)
        return {
            cls._GRAPH: Dict(dict=body.to_dict()),
            cls._GRAPH_INPUTS: prepared,
            cls._RUNTIME_CONFIG: copy_config(runtime_config) if runtime_config is not None else {},
        }

    @property
    @override
    def output_ports(self) -> PortNamespace:
        """Return the static outputs declared by the stored graph."""
        return self._graph.build_output_namespace()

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
        out_state['run'] = self._run_state.to_dict()
        out_state['graph_input_sources'] = self._encode_input_args(
            dict(self._input_sources.get(self._GRAPH_INPUTS, {}))
        )

    @override
    def load_instance_state(self, saved_state: MutableMapping[str, t.Any], load_context: t.Any) -> None:
        """Restore the scheduling progress and the graph input sources."""
        super().load_instance_state(saved_state, load_context)
        self._watched_pks = set()
        self._body_nodes = {}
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
        return await self._do_step()

    async def _do_step(self) -> t.Any:
        """Dispatch the ready steps, then wait for them or finish the graph."""
        step = self._run_state.step()
        for start in step.starts:
            self._submit(start)
        if self._run_state.pending:
            return Wait(self._do_step, 'waiting for dispatched steps')
        return self._finish()

    def _submit(self, start: _Start) -> None:
        """Submit one step instance as a child process with an explicit call link."""
        process_class: type[Process]
        configured = self.inputs.get(self._RUNTIME_CONFIG, {})
        if start.body is not None:
            process_class = GraphProcess
            body = start.body
            if isinstance(start.step, GraphCall):
                configured = configured.get(start.step.name, {})
            else:
                configured = subconfig_for_body(body, configured)
                body = self._run_state.bind_failure_captures(body)
            inputs = self._launch_inputs(body, start.inputs, runtime_config=configured)
            if body is start.body:
                inputs[self._GRAPH] = self._stored_body(body, inputs[self._GRAPH])
        elif isinstance(start.step, TaskCall):
            process_class, inputs = start.step.spec.process_class, start.inputs
            if bindings := configured.get(start.step.name):
                inputs = merge_runtime_inputs(start.step, bindings, inputs)
        else:
            msg = f'unsupported step `{start.step.name}`.'
            raise GraphTypeCheckError(msg)
        metadata = {**inputs.get('metadata', {}), 'call_link_label': start.call_link_label}
        node = self.submit(process_class, **{**inputs, 'metadata': metadata})
        assert node.pk is not None
        self._run_state.started(start.key, node.pk)
        self.report(f'dispatched step `{start.call_link_label}` as {node.pk}')

    def _stored_body(self, body: GraphIR, declaration: Dict) -> Dict:
        """Return the stored declaration node for a body, storing it on first dispatch.

        Loop iterations redispatch the same body object, so they share one node. Bodies stay
        alive on the run graph, so `id` keys cannot be reused. A restored process resets the
        cache and stores one extra copy at most.
        """
        key: int = id(body)
        if key not in self._body_nodes:
            self._body_nodes[key] = declaration.store()
        return self._body_nodes[key]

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

    def _on_step_finished(self, instance: InstanceKey, pk: int) -> None:
        """Record one finished step instance and resume a waiting graph."""
        self._run_state.completed(instance, pk)
        if self.state == ProcessState.WAITING:
            self.resume()

    def _finish(self) -> ExitCode | None:
        """Return the step failure exit code, or expose the graph outputs."""
        state = self._run_state
        if failures := state.failed:
            failed = failures[0]
            label = state.graph.step(failed).name
            if missing := state.missing_outputs(failed):
                self.report(f'step `{label}` finished without its declared outputs {missing}')
            for message in state.mistyped_outputs(failed):
                self.report(f'step `{label}` {message}')
            code = self.exit_codes.ERROR_TASK_FAILED.format(task=label)
            if (failure := state.failure(failed)) is not None:
                self.report(code.message)
                self.node.set_failure_type(type(failure))
                return ExitCode(code.status, failure.message, failure.invalidates_cache)
            return code
        self._emit_graph_outputs(state.outputs())
        return None

    def _emit_graph_outputs(self, outputs: Mapping[str, t.Any], prefix: str = '') -> None:
        """Return existing data nodes from the graph."""
        for name, value in outputs.items():
            path = f'{prefix}.{name}' if prefix else name
            if isinstance(value, Mapping):
                self._emit_graph_outputs(value, path)
            else:
                self.out(path, value)

    @override
    def _build_process_label(self) -> str:
        if self._graph.identifier:
            return self._graph.identifier
        # Control-flow children carry no identifier; they take the step name they were dispatched under.
        label = (self.inputs.get('metadata', {}) or {}).get('call_link_label')
        if self.get_parent_calc() is not None and isinstance(label, str) and label:
            return label
        return super()._build_process_label()
