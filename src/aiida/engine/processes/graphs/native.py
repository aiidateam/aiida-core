###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Native checkpointed execution of pure experimental Python-block graphs."""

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
from aiida.engine.processes.graphs.run import GraphRun
from aiida.engine.processes.persistence import CheckpointContext
from aiida.engine.processes.states import Continue


def native_launch_inputs(graph: GraphIR, inputs: Mapping[str, object]) -> dict[str, object]:
    """Validate native inputs/configuration before creating a process or checkpoint."""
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
        msg = 'Native graph inputs must prepare to a namespace mapping.'
        raise GraphValidationError(msg)
    error = namespace.validate(runtime)
    if error is not None:
        raise GraphValidationError(error)
    for name, value in runtime.items():
        declaration = graph.input_declaration.select(name)
        if not isinstance(declaration, LeafPortDeclaration) or type(value) not in (declaration.types or ()):
            msg = f'Native graph input `{name}` requires its exact declared scalar type, got {type(value)!r}.'
            raise GraphValidationError(msg)
    return {'graph': graph.to_dict(), 'graph_inputs': dict(runtime)}


class NativeGraphProcess(ExecutionProcess):
    """Reuse GraphRun and generic engine checkpoints without scientific nodes or links."""

    @classmethod
    @override
    def define(cls, spec: ProcessSpec) -> None:
        super().define(spec)
        spec.input('graph', valid_type=dict)
        spec.input('graph_inputs', valid_type=dict)
        spec.output('result', valid_type=(bool, int, float, str))

    @override
    def on_create(self) -> None:
        super().on_create()
        assert self.inputs is not None
        graph: GraphIR = GraphIR.from_dict(self.inputs.graph)
        validated = native_launch_inputs(graph, self.inputs.graph_inputs)
        self._run: GraphRun = GraphRun(graph=graph, given=t.cast(dict[str, t.Any], validated['graph_inputs']))

    @override
    def save_instance_state(self, out_state: MutableMapping[str, t.Any], save_context: CheckpointContext) -> None:
        super().save_instance_state(out_state, save_context)
        out_state['native_graph_run'] = self._run.to_dict()

    @override
    def load_instance_state(self, saved_state: MutableMapping[str, t.Any], load_context: CheckpointContext) -> None:
        super().load_instance_state(saved_state, load_context)
        assert self.inputs is not None
        graph: GraphIR = GraphIR.from_dict(self.inputs.graph)
        validated = native_launch_inputs(graph, self.inputs.graph_inputs)
        self._run = GraphRun.from_dict(
            graph=graph,
            given=t.cast(dict[str, t.Any], validated['graph_inputs']),
            data=saved_state['native_graph_run'],
        )

    @override
    async def run(self) -> Continue | None:
        return self.advance()

    def advance(self) -> Continue | None:
        """Yield at the scheduler's existing completed-block checkpoint boundary."""
        step = self._run.step()
        if step.starts:
            msg: str = 'Native pure graph unexpectedly requested child dispatch.'
            raise GraphRuntimeError(msg)
        if step.checkpoint_requested:
            return Continue(self.advance)
        outputs = self._run.outputs()
        value = outputs['result']
        expected = self._run.graph.output_typehints['result']
        if type(value) not in expected:
            msg = f'Native graph output violates its return annotation: {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        self.out('result', value)
        return None
