###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Checkpointable scheduling decisions for static task graphs."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping, Set
from dataclasses import dataclass, field

from aiida.common.exceptions import GraphMaxIterationsError, GraphRuntimeError, GraphValidationError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.bindings import (
    BindingMutability,
    check_write_permissions,
    declared_input_mutability,
    expression_mutability,
    output_mutability,
    process_output_mutability,
    select_mutability,
    set_binding_mutability,
)
from aiida.engine.processes.graphs.expressions import evaluate_expression
from aiida.engine.processes.graphs.inputs import _at, _drops_none_value, _place, _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    CheckpointTask,
    Endpoint,
    ExprStep,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OutputTree,
    ProcessCall,
    TaskCall,
    _input_ports_at,
    _require_version,
    input_shapes_at,
)
from aiida.engine.processes.graphs.shapes import LeafPortDeclaration, LeafType, PortNamespaceDeclaration
from aiida.engine.processes.graphs.tasks import TaskProcess, _task_argument
from aiida.engine.processes.port_model import _namespace_value
from aiida.engine.processes.ports import PortNamespace, _runtime_value, checkpoint_leaves
from aiida.orm import Data, EnumData, GraphNode, Node, ProcessNode, from_aiida_type, load_node, to_aiida_type
from aiida.orm.nodes.data.bool import Bool

__all__ = ('GraphRun',)

_STATE_VERSION = '0.1'


def _holds(condition: t.Any) -> bool:
    """Return whether a condition holds, accepting only `bool` and `Bool` values.
    Anything else fails loudly: truthiness coercion would silently treat `Int(0)` as false.
    """
    if isinstance(condition, bool):
        return condition
    if isinstance(condition, Bool):
        return bool(condition.value)
    msg = f'graph condition must be a `bool` or `Bool`, not `{type(condition)}`.'
    raise GraphRuntimeError(msg)


def _missing_declared_outputs(declared: PortNamespaceDeclaration, node: Node) -> list[str]:
    """Return the declared dynamic outputs a finished task did not produce.

    The process spec leaves these outputs dynamic, so the process itself never enforces them.
    """
    produced = set(node.base.links.get_outgoing(include_container_members=False).all_link_labels())
    return [name for name, _ in declared.fields if name not in produced]


def _mistyped_declared_outputs(declared: PortNamespaceDeclaration, node: Node) -> list[str]:
    """Return a message per declared output that a finished task produced with another node type.

    Declared types narrow the process spec, which keeps its broad ports and so accepts the value.
    """
    produced: dict[str, Node] = {
        entry.link_label: entry.node
        for entry in node.base.links.get_outgoing(
            link_type=(LinkType.CREATE, LinkType.RETURN), include_container_members=False
        ).all()
    }
    messages: list[str] = []
    for name, shape in declared.fields:
        value: Node | None = produced.get(name)
        if (
            value is None
            or not isinstance(shape, LeafPortDeclaration)
            or not shape.types
            or isinstance(value, shape.types)
        ):
            continue
        expected: str = ', '.join(kind.__name__ for kind in shape.types)
        messages.append(f'returned `{type(value).__name__}` for port `{name}`, expected `{expected}`')
    return messages


def _child_outputs(task: GraphStep, node: Node) -> dict[str, t.Any]:
    """Read a finished child's recorded outputs across both storage channels."""
    if isinstance(task, ProcessCall):
        ports = task.output_ports()
    else:
        assert isinstance(task, (BranchControl, LoopControl))
        ports = task.body.build_output_namespace()
    values = {key: node.outputs[key] for key in ports if key in node.outputs}
    if next(checkpoint_leaves(ports), None) is not None:
        from aiida.engine.processes.graphs._checkpoint_outputs import read_outputs

        assert isinstance(node, ProcessNode)
        for path, value in read_outputs(node).items():
            _place(values, path, value)
    return values


def _durable_helper_output(port: t.Any, value: t.Any) -> t.Any:
    """Convert synchronous durable outputs into data nodes before validating the result."""
    if isinstance(port, PortNamespace):
        value = _namespace_value(value)
        if not isinstance(value, Mapping):
            return value
        return {name: _durable_helper_output(port[name], child) for name, child in value.items()}
    return value if value is None or isinstance(value, Data) else to_aiida_type(value)


def _store_helper_output(value: t.Any) -> None:
    """Store a synchronous durable result without creating a child process."""
    if isinstance(value, Mapping):
        for child in value.values():
            _store_helper_output(child)
    elif isinstance(value, Data) and not value.is_stored:
        value.store()


def _regroup_returned(tree: dict[str, OutputTree], values: Mapping[str, t.Any]) -> dict[str, t.Any]:
    """Restore absent nested loop leaves as None instead of reusing stale state."""
    return {
        name: _regroup_returned(child, values.get(name) or {}) if isinstance(child, dict) else values.get(name)
        for name, child in tree.items()
    }


def _at_or_default(container: t.Any, path: str, *, default: object = None) -> t.Any:
    """Read a value and distinguish an absent key from an explicit `None` when needed."""
    try:
        return _at(container, path)
    except KeyError:
        return default


def _holds_member(task: BranchControl, condition: t.Any) -> bool:
    """Return whether a condition is the member a branch test names."""
    assert task.condition_member is not None
    identifier, name = task.condition_member
    expected = get_object_loader().load_object(identifier).__members__[name]
    actual = from_aiida_type(condition) if isinstance(condition, EnumData) else condition
    return actual is expected


def _error_member(task: TaskCall, node: Node) -> t.Any:
    """Return the declared member matching a failed process task's exit status."""
    for identifier in task.spec.error_enums:
        kind = get_object_loader().load_object(identifier)
        for member in kind:
            if member.value.status == node.exit_status:
                return to_aiida_type(member)
    msg = f'task `{task.name}` failed with an unmapped exit status {node.exit_status}.'
    raise GraphRuntimeError(msg)


@dataclass(frozen=True)
class _Start:
    """A run to dispatch under an explicit provenance call-link name."""

    instance: str
    task: ProcessCall | BranchControl | LoopControl
    inputs: dict[str, t.Any]
    body: GraphIR | None = None
    mutability: dict[str, BindingMutability] | None = None


def _drops_none(step: GraphStep, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    contracts = _input_ports_at(step, path) if isinstance(step, ProcessCall) else input_shapes_at(step, path)
    return bool(contracts) and all(_drops_none_value(contract) for contract in contracts)


@dataclass
class _Step:
    """The dispatches decided by one scheduling step."""

    starts: list[_Start] = field(default_factory=list)
    checkpoint: bool = False

    def begin(
        self,
        instance: str,
        task: ProcessCall | BranchControl | LoopControl,
        inputs: dict[str, t.Any],
        body: GraphIR | None = None,
        *,
        mutability: dict[str, BindingMutability] | None = None,
    ) -> None:
        """Record the dispatch of one task instance within this step."""
        self.starts.append(_Start(instance=instance, task=task, inputs=inputs, body=body, mutability=mutability))


class _GraphRunState(t.TypedDict, total=False):
    """The checkpointable scheduling progress of a graph run."""

    version: str
    instances: dict[str, list[str]]
    dispatched: dict[str, int]
    done: dict[str, int]
    passed: dict[str, dict[str, t.Any]]


@dataclass
class GraphRun:
    """How far a graph has progressed; dispatch itself belongs to GraphProcess."""

    graph: GraphIR
    given: dict[str, t.Any] = field(default_factory=dict)
    mutability: dict[str, BindingMutability] = field(default_factory=dict)
    instances: dict[str, list[str]] = field(default_factory=dict)
    dispatched: dict[str, int] = field(default_factory=dict)
    done: dict[str, int] = field(default_factory=dict)
    passed: dict[str, dict[str, t.Any]] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)

    @property
    def pending(self) -> dict[str, int]:
        """Return the dispatched instances that have not completed yet."""
        return {instance: pk for instance, pk in self.dispatched.items() if instance not in self.done}

    @property
    def finished(self) -> set[str]:
        """Return the tasks whose instances all completed or passed state through."""
        return {
            name
            for name, runs in self.instances.items()
            if name in self.passed or all(instance in self.done for instance in runs)
        }

    def _is_finished_ok(self, pk: int) -> bool:
        """Return whether a finished node succeeded, caching the answer per node."""
        if pk not in self._ok:
            self._ok[pk] = load_node(pk).is_finished_ok
        return self._ok[pk]

    @property
    def succeeded(self) -> set[str]:
        """Return the finished tasks whose outputs all completed successfully.

        A declared `Result` failure counts as completed: the error arm carries the
        declared outcome, so dependents still run and branch on it.
        """
        return {
            name
            for name in self.finished
            if name in self.passed
            or (
                all(self._has_result(name, self.done[instance]) for instance in self.instances[name])
                and not self.missing_outputs(name)
                and not self.mistyped_outputs(name)
            )
        }

    def _has_result(self, name: str, pk: int) -> bool:
        """Return whether a finished task completed, counting declared failures as completed.

        Function tasks store the declared member on an `error` output. Process
        tasks cannot gain outputs, so their declaration matches the child exit
        status alone; the member is synthesized when the arm is read.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self.graph.task(name)
        if not isinstance(task, TaskCall) or not task.spec.exit_codes or not node.is_failed:
            return False
        if 'error' not in node.outputs:
            return bool(task.spec.error_enums) and node.exit_status in {
                code.status for code in task.spec.exit_codes.values()
            }
        error = node.outputs['error']
        if not isinstance(error, EnumData):
            return False
        value: ExitCode = error.get_member().value
        return value in task.spec.exit_codes.values() and value.status == node.exit_status

    def _is_mapped_failure(self, name: str) -> bool:
        """Return whether the latest instance of a finished task failed with a declared error mapping.

        The success arms of such a failure are absent by design, like the missing
        arm of a `Result` task, so they read as `None` downstream.
        """
        node = self._produced_by(name)
        assert node.pk is not None
        return node.is_failed and self._has_result(name, node.pk)

    def missing_outputs(self, name: str) -> list[str]:
        """Return the declared outputs the latest instance of a finished task did not produce.

        A mapped failure carries its outcome on the `error` arm; its absent
        success arms are not missing outputs.
        """
        task = self.graph.task(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        if self._is_mapped_failure(name):
            return []
        return _missing_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    def mistyped_outputs(self, name: str) -> list[str]:
        """Return a message per declared output the latest instance of a finished task produced with another type."""
        task = self.graph.task(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        return _mistyped_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    @property
    def failed(self) -> list[str]:
        """Return the finished tasks with at least one unsuccessful output, in graph order."""
        finished, succeeded = self.finished, self.succeeded
        return [name for name in self.graph.task_names if name in finished and name not in succeeded]

    def step(self) -> _Step:
        """Advance scheduling: continue loops, then dispatch every ready task."""
        step = _Step()
        for task in self.graph.steps:
            if isinstance(task, LoopControl) and task.name in self.instances:
                self._continue_loop(task, step)
        succeeded = self.succeeded
        while ready := self._ready(succeeded | self.passed.keys()):
            for name in ready:
                self._begin(name, step)
                if step.checkpoint:
                    return step
        return step

    def _ready(self, done: Set[str]) -> list[str]:
        """Return the undispatched tasks whose predecessors are all done."""
        return [
            name
            for name in self.graph.task_names
            if name not in self.instances and self.graph.predecessors(name) <= done
        ]

    def started(self, instance: str, pk: int) -> None:
        """Record the node dispatched for one task instance."""
        self.dispatched[instance] = pk

    def completed(self, instance: str, pk: int) -> None:
        """Record the node produced by one task instance."""
        self.done[instance] = pk

    def outputs(self) -> dict[str, t.Any]:
        """Collect the graph outputs from passthrough inputs and task results."""
        return self._resolve_output_tree(self.graph.outputs)

    def output_mutability(self) -> BindingMutability:
        """Collect permissions for the outputs as they were actually bound."""
        return output_mutability(
            self.graph.outputs,
            lambda end: select_mutability(
                self.mutability if end.task is None else self._step_output_mutability(end.task), end.port
            ),
        )

    def _step_output_mutability(self, name: str) -> BindingMutability:
        task = self.graph.task(name)
        if isinstance(task, TaskCall):
            return process_output_mutability(task)
        if isinstance(task, ExprStep):
            _, mutability = self._bindings_for(task)
            return {'result': expression_mutability(task.expression, mutability)}
        if name in self.passed:
            _, mutability = self._bindings_for(task)
            return mutability
        node = self._produced_by(name)
        return node.base.attributes.get(GraphNode.OUTPUT_MUTABILITY_KEY, False)

    def _resolve_output_tree(self, tree: OutputTree) -> t.Any:
        """Resolve one output leaf or nested mapping to its stored nodes.

        Leaves without a node stay out of the emitted outputs; a `None` value
        means the source was legitimately absent, never a stored node.
        """
        if isinstance(tree, dict):
            regrouped = {}
            for name, child in tree.items():
                resolved = self._resolve_output_tree(child)
                if resolved is not None:
                    regrouped[name] = resolved
            return regrouped
        assert isinstance(tree, Endpoint)
        if tree.task is None:
            return _at_or_default(self.given, tree.port)
        if tree.task in self.passed:
            return _at_or_default(self.passed[tree.task], tree.port)
        return self._produced_value(tree.task, tree.port)

    def to_dict(self) -> _GraphRunState:
        """Return the checkpointable scheduling progress, without the graph or inputs."""
        return {
            'version': _STATE_VERSION,
            'instances': {name: list(runs) for name, runs in self.instances.items()},
            'dispatched': dict(self.dispatched),
            'done': dict(self.done),
            'passed': {name: dict(outputs) for name, outputs in self.passed.items()},
        }

    @classmethod
    def from_dict(
        cls,
        graph: GraphIR,
        given: dict[str, t.Any],
        data: Mapping[str, t.Any],
        *,
        inherited_mutability: dict[str, BindingMutability] | None = None,
    ) -> GraphRun:
        """Rebuild the scheduling progress from a checkpoint."""
        _require_version(data.get('version', _STATE_VERSION), _STATE_VERSION, 'graph run')
        return cls(
            graph=graph,
            given=given,
            mutability=(
                declared_input_mutability(graph.build_input_namespace())
                if graph.identifier is not None
                else inherited_mutability or {}
            ),
            instances={name: list(runs) for name, runs in data.get('instances', {}).items()},
            dispatched=dict(data.get('dispatched', {})),
            done=dict(data.get('done', {})),
            passed={name: dict(outputs) for name, outputs in data.get('passed', {}).items()},
        )

    def _begin(self, name: str, step: _Step) -> None:
        """Dispatch one ready task."""
        task = self.graph.task(name)
        if isinstance(task, CheckpointTask):
            self.instances[name] = [name]
            self.passed[name] = {}
            step.checkpoint = True
            return
        inputs, mutability = self._bindings_for(task)
        if isinstance(task, BranchControl):
            self._begin_branch(task, inputs, mutability, step)
        elif isinstance(task, LoopControl):
            self._begin_loop(task, inputs, mutability, step)
        elif isinstance(task, ExprStep):
            self._evaluate_expression(task, inputs)
        else:
            assert isinstance(task, ProcessCall)
            for ports in task.input_ports():
                check_write_permissions(ports, mutability, name, values=inputs)
            if (isinstance(task, TaskCall) and task.spec.helper) or (
                isinstance(task, GraphCall) and task.body.helper
            ):
                self._evaluate_helper(task, inputs)
            else:
                self.instances[name] = [name]
                step.begin(name, task, inputs, task.body if isinstance(task, GraphCall) else None)

    def _evaluate_expression(self, step: ExprStep, inputs: dict[str, t.Any]) -> None:
        """Evaluate inline without dispatching a process or storing an output node."""
        result_type = step.output_type.select('result')
        assert isinstance(result_type, LeafType)
        types = result_type.types
        value = _runtime_value(types, evaluate_expression(step.expression, inputs))
        if types is not None and not isinstance(value, types):
            expected = ', '.join(kind.__name__ for kind in types)
            msg = f'expression step `{step.name}` expected {expected}, got {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        self.instances[step.name] = [step.name]
        self.passed[step.name] = {'result': value}

    def _evaluate_helper(self, task: TaskCall | GraphCall, inputs: dict[str, t.Any]) -> None:
        """Evaluate without a child process, holding results only in parent scheduling state."""
        if isinstance(task, TaskCall):
            ports = task.spec.inputs
            given = _prepare_graph_inputs(ports, inputs, task.name)
            arguments = ports.prepare(given).runtime
            assert isinstance(arguments, Mapping)
            if error := ports.validate(arguments):
                raise GraphValidationError(error)
            process_class = t.cast(type[TaskProcess], task.spec.process_class)
            result = process_class._func(
                **{name: _task_argument(ports[name], value) for name, value in arguments.items()}
            )
            if process_class._named_outputs:
                value = _namespace_value(result)
                if not isinstance(value, Mapping):
                    msg = f'helper task `{task.name}` must return its named outputs as a mapping.'
                    raise GraphRuntimeError(msg)
                outputs = dict(value)
            elif task.spec.result_port:
                outputs = {task.spec.result_port: result}
            else:
                outputs = {}
        else:
            ports = task.body.build_input_namespace()
            given = _prepare_graph_inputs(ports, inputs, task.name)
            runtime = ports.prepare(given).runtime
            assert isinstance(runtime, Mapping)
            nested = GraphRun(task.body, given=dict(runtime))
            if nested.step().starts:
                msg = f'helper graph `{task.name}` attempted to dispatch a child process.'
                raise GraphRuntimeError(msg)
            outputs = nested.outputs()
        if isinstance(task, ProcessTask) and not task.spec.checkpoint_only:
            ports = task.output_ports()
            outputs = {name: _durable_helper_output(ports[name], value) for name, value in outputs.items()}
        if error := task.output_ports().validate(outputs):
            raise GraphValidationError(error)
        if isinstance(task, ProcessTask) and not task.spec.checkpoint_only:
            for value in outputs.values():
                _store_helper_output(value)
        self.instances[task.name] = [task.name]
        self.passed[task.name] = outputs

    def _begin_branch(
        self, task: BranchControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Dispatch the taken side of a branch, testing presence without truthiness coercion."""
        condition = inputs.pop(task.condition_port, None)
        if task.condition_test == 'is_none':
            selected = condition is None
        elif task.condition_test == 'is_not_none':
            selected = condition is not None
        elif task.condition_test in ('is_member', 'is_not_member'):
            matched = _holds_member(task, condition)
            selected = matched if task.condition_test == 'is_member' else not matched
        else:
            selected = _holds(condition)
        taken = task.body if selected else task.otherwise
        self.instances[task.name] = [task.name]
        # Each side may consume a different subset of the enclosing inputs.
        step.begin(
            task.name,
            task,
            {key: value for key, value in inputs.items() if key in taken.input_names},
            taken,
            mutability=mutability,
        )

    def _begin_loop(
        self, task: LoopControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Start iterating a loop, or pass through never-entered initial state."""
        if task.condition_port not in inputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(inputs[task.condition_port]):
            self._pass_initial_state(task, inputs)
            return
        self.instances[task.name] = []
        self._begin_iteration(task, inputs, mutability, step)

    def _pass_initial_state(self, task: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Complete a never-entered loop with its initial state, like Python would."""
        self.instances[task.name] = [task.name]
        self.passed[task.name] = {name: inputs[name] for name in task.body.outputs if name in inputs}

    def _continue_loop(self, task: LoopControl, step: _Step) -> None:
        """Dispatch the next iteration once the previous one finished successfully."""
        runs = self.instances[task.name]
        if not runs or any(instance not in self.done for instance in runs):
            return
        if not self._is_finished_ok(self.done[runs[-1]]):
            return
        last = load_node(self.done[runs[-1]])
        outputs = _child_outputs(task, last)
        outputs.update(
            {
                name: _regroup_returned(tree, outputs.get(name) or {})
                for name, tree in task.body.outputs.items()
                if isinstance(tree, dict)
            }
        )
        if task.condition_port not in outputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[task.condition_port]):
            return
        if len(runs) >= task.max_iterations:
            msg = f'loop `{task.name}` exceeded {task.max_iterations} iterations; check that its condition terminates.'
            raise GraphMaxIterationsError(msg)
        # Rebind absent arms so the next iteration cannot reuse stale state.
        absent = {name: None for name in task.body.outputs if name not in outputs}
        inputs, mutability = self._bindings_for(task)
        updated = last.base.attributes.get(GraphNode.OUTPUT_MUTABILITY_KEY, False)
        mutability.update({name: select_mutability(updated, name) for name in task.body.outputs})
        self._begin_iteration(task, {**inputs, **absent, **outputs}, mutability, step)

    def _begin_iteration(
        self, task: LoopControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Dispatch one numbered loop iteration over the loop body."""
        instance = f'{task.name}_iteration_{len(self.instances[task.name])}'
        self.instances[task.name].append(instance)
        step.begin(
            instance,
            task,
            {name: value for name, value in inputs.items() if name in task.body.input_names},
            task.body,
            mutability=mutability,
        )

    def _bindings_for(self, task: GraphStep) -> tuple[dict[str, t.Any], dict[str, BindingMutability]]:
        """Resolve declared task inputs and their permissions from value dependencies."""

        # Namespace dictionaries are mutable during wiring; never mutate the saved declaration.
        def copy(value: t.Any) -> t.Any:
            return {name: copy(item) for name, item in value.items()} if isinstance(value, dict) else value

        inputs = copy(task.inputs)
        mutability: dict[str, BindingMutability] = {}
        for edge in self.graph.dependencies:
            if edge.target != task.name:
                continue
            source, target = edge.source_port, edge.target_port
            if isinstance(edge.source, str):
                default = UNSPECIFIED if isinstance(task, ExprStep) else None
                if edge.source in self.passed:
                    value = _at_or_default(self.passed[edge.source], source, default=default)
                else:
                    value = self._produced_value(edge.source, source, default=default)
                origin = self._step_output_mutability(edge.source)
            else:
                value = _at_or_default(self.given, source, default=UNSPECIFIED)
                origin = self.mutability
            if value is UNSPECIFIED or (value is None and _drops_none(task, target)):
                continue
            _place(inputs, target, value)
            set_binding_mutability(mutability, target, select_mutability(origin, source))
        return inputs, mutability

    def _produced_value(self, name: str, path: str, *, default: object = None) -> t.Any:
        """Return the value one task produced at a path, or the fallback for an omitted output.

        An empty path names the whole declared outputs namespace, resolved to
        a plain mapping so region inputs receive values instead of a link
        manager. Undeclared outputs of a dynamic namespace stay behind, since
        validation checked the edge against the declared ports only. Process
        tasks declare no error output, so a mapped failure synthesizes its
        member from the child exit status. Absent success arms read as `None`,
        like the missing arm of a `Result` task.
        """
        if name in self.passed:
            return _at_or_none(self.passed[name], path)
        node = self._produced_by(name)
        task = self.graph.task(name)
        values = _child_outputs(task, node)
        if isinstance(task, TaskCall) and 'error' not in values and self._is_mapped_failure(name):
            values['error'] = _error_member(task, node)
            values['error'] = _error_member(task, node)
        return _at_or_default(values, path, default=default)

    def _produced_by(self, name: str) -> Node:
        """Return the node produced by the latest instance of one task."""
        return load_node(self.done[self.instances[name][-1]])
