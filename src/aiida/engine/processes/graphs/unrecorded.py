###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Unrecorded execution of pure experimental Python-block graphs."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping, MutableMapping

from typing_extensions import override

from aiida.common.exceptions import GraphRuntimeError, GraphValidationError
from aiida.engine.processes.execution import ExecutionProcess
from aiida.engine.processes.generic.spec import ProcessSpec
from aiida.engine.processes.graphs.inputs import _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import GraphIR, PythonBlock
from aiida.engine.processes.graphs.port_declarations import LeafPortDeclaration
from aiida.engine.processes.graphs.process import GraphSchedulingDriver
from aiida.engine.processes.graphs.run import GraphRun, _Start
from aiida.engine.processes.persistence import CheckpointContext
from aiida.engine.processes.states import Continue


def unrecorded_launch_inputs(graph: GraphIR, inputs: Mapping[str, object]) -> dict[str, object]:
    """Validate unrecorded inputs/configuration before creating a process or checkpoint."""
    if any(not isinstance(step, PythonBlock) for step in graph.steps):
        msg: str = (
            'Unrecorded experimental graphs currently support pure Python blocks only; '
            'mixed task/subgraph placement requires explicit capability inheritance and value-flow policy.'
        )
        raise GraphValidationError(msg)
    namespace = graph.build_input_namespace()
    prepared = _prepare_graph_inputs(namespace, inputs, graph.identifier)
    runtime = namespace.prepare(prepared).runtime
    if not isinstance(runtime, Mapping):
        msg = 'Unrecorded graph inputs must prepare to a namespace mapping.'
        raise GraphValidationError(msg)
    error = namespace.validate(runtime)
    if error is not None:
        raise GraphValidationError(error)
    for name, value in runtime.items():
        declaration = graph.input_declaration.select(name)
        if not isinstance(declaration, LeafPortDeclaration) or type(value) not in (declaration.types or ()):
            msg = f'Unrecorded graph input `{name}` requires its exact declared scalar type, got {type(value)!r}.'
            raise GraphValidationError(msg)
    return {'graph': graph.to_dict(), 'graph_inputs': dict(runtime)}


class UnrecordedGraphProcess(GraphSchedulingDriver, ExecutionProcess):
    """Reuse the canonical GraphRun scheduling loop without scientific nodes or links."""

    @classmethod
    @override
    def define(cls, spec: ProcessSpec) -> None:
        super().define(spec)
        spec.input('graph', valid_type=dict)
        spec.input('graph_inputs', valid_type=dict)
        spec.output('result', valid_type=(bool, int, float, str))

    @property
    @override
    def _driver_run(self) -> GraphRun:
        return self._run

    @override
    def on_create(self) -> None:
        super().on_create()
        assert self.inputs is not None
        graph: GraphIR = GraphIR.from_dict(self.inputs.graph)
        validated = unrecorded_launch_inputs(graph, self.inputs.graph_inputs)
        self._run: GraphRun = GraphRun(graph=graph, given=t.cast(dict[str, t.Any], validated['graph_inputs']))

    @override
    def save_instance_state(self, out_state: MutableMapping[str, t.Any], save_context: CheckpointContext) -> None:
        super().save_instance_state(out_state, save_context)
        # The checkpoint key predates the `NativeGraphProcess` rename; keep it so
        # experimental unrecorded checkpoints recorded under the old name still restore.
        out_state['native_graph_run'] = self._driver_run.to_dict()

    @override
    def load_instance_state(self, saved_state: MutableMapping[str, t.Any], load_context: CheckpointContext) -> None:
        super().load_instance_state(saved_state, load_context)
        assert self.inputs is not None
        graph: GraphIR = GraphIR.from_dict(self.inputs.graph)
        validated = unrecorded_launch_inputs(graph, self.inputs.graph_inputs)
        self._run = GraphRun.from_dict(
            graph=graph,
            given=t.cast(dict[str, t.Any], validated['graph_inputs']),
            data=saved_state['native_graph_run'],
        )

    @override
    async def run(self) -> Continue | None:
        return self._do_step()

    @override
    def _dispatch_start(self, start: _Start) -> None:
        msg: str = 'Unrecorded pure graph unexpectedly requested child dispatch.'
        raise GraphRuntimeError(msg)

    @override
    def _wait_for_pending(self) -> t.NoReturn:
        msg: str = 'Unrecorded pure graph has no pending dispatches to wait for.'
        raise GraphRuntimeError(msg)

    @override
    def _finish_run(self) -> Continue | None:
        outputs = self._driver_run.outputs()
        value = outputs['result']
        expected = self._driver_run.graph.output_typehints['result']
        if type(value) not in expected:
            msg = f'Unrecorded graph output violates its return annotation: {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        self.out('result', value)
        return None
