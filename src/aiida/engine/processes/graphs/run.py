###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Checkpointable scheduling decisions for static graphs."""

from __future__ import annotations

import typing as t
from collections.abc import Collection, Mapping, Set
from dataclasses import dataclass, field, replace

from aiida.common.exceptions import GraphMaxIterationsError, GraphRuntimeError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.common.process_failure import Failure
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.expressions import Literal, evaluate_expression
from aiida.engine.processes.graphs.inputs import TaskProcessSpec, _at, _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    ExprStep,
    FailureCapture,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OutputTree,
    ProcessCall,
    Source,
    StepId,
    TaskCall,
    _input_ports_at,
    _require_version,
    input_declarations_at,
)
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    PortNamespaceDeclaration,
    value_type_at,
)
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR, _runtime_value
from aiida.orm import EnumData, Node, from_aiida_type, load_node
from aiida.orm.nodes.data.bool import Bool
from aiida.orm.nodes.data.int import Int

__all__ = ('GraphRun', 'InstanceKey')

_STATE_VERSION = '0.1'

# An execution is identified within its parent graph run, independently of its call-link label.
InstanceKey: t.TypeAlias = tuple[StepId, int]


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
    for name, declaration in declared.fields:
        value: Node | None = produced.get(name)
        if (
            value is None
            or not isinstance(declaration, LeafPortDeclaration)
            or not declaration.types
            or isinstance(value, declaration.types)
        ):
            continue
        expected: str = ', '.join(kind.__name__ for kind in declaration.types)
        messages.append(f'returned `{type(value).__name__}` for port `{name}`, expected `{expected}`')
    return messages


def _returned(node: Node) -> dict[str, t.Any]:
    """Read the returned outputs of one loop iteration."""
    links = node.base.links.get_outgoing(link_type=LinkType.RETURN, include_container_members=False)
    return {entry.link_label: entry.node for entry in links}


def _regroup_returned_outputs(body: GraphIR, returned: dict[str, t.Any]) -> dict[str, t.Any]:
    """Regroup nested loop outputs from their flat iteration link labels.

    A finished iteration stores nested outputs under separator-joined
    labels (`pair__sum`), but the next iteration receives whole namespaces.
    Without regrouping, the carried name keeps its initial value and a
    second iteration reuses stale namespace state.
    """
    return {
        name: _regroup_returned(tree, name, returned) for name, tree in body.outputs.items() if isinstance(tree, dict)
    }


def _regroup_returned(tree: dict[str, OutputTree], prefix: str, returned: dict[str, t.Any]) -> dict[str, t.Any]:
    """Regroup one nested output from its separator-joined iteration labels.

    An iteration omits absent leaves; each regroups as `None`, which input
    filling resolves per port to absent, a default, or a nullable value.
    """
    regrouped = {}
    for name, child in tree.items():
        label = f'{prefix}{PORT_NAMESPACE_SEPARATOR}{name}'
        regrouped[name] = _regroup_returned(child, label, returned) if isinstance(child, dict) else returned.get(label)
    return regrouped


def _at_or_default(container: t.Any, path: str, *, default: object = None) -> t.Any:
    """Read a value and distinguish an absent key from an explicit `None` when needed."""
    try:
        return _at(container, path)
    except KeyError:
        return default


def _holds_member(graph_step: BranchControl, condition: t.Any) -> bool:
    """Return whether a condition is the member a branch test names."""
    assert graph_step.condition_member is not None
    identifier, name = graph_step.condition_member
    expected = get_object_loader().load_object(identifier).__members__[name]
    actual = from_aiida_type(condition) if isinstance(condition, EnumData) else condition
    return actual is expected


def _matches_predicate(branch: BranchControl, condition: object) -> bool:
    """Apply the branch's declared test to the resolved predicate."""
    if branch.condition_test == 'is_none':
        return condition is None
    if branch.condition_test == 'is_not_none':
        return condition is not None
    if branch.condition_test in ('is_member', 'is_not_member'):
        matched = _holds_member(branch, condition)
        return matched if branch.condition_test == 'is_member' else not matched
    if branch.condition_test in ('is_instance', 'is_not_instance'):
        assert branch.condition_type is not None
        matched = isinstance(condition, get_object_loader().load_object(branch.condition_type))
        return matched if branch.condition_test == 'is_instance' else not matched
    return _holds(condition)


def _caught_failure(task: ProcessCall, node: Node) -> Failure:
    """Read a caught failure from the child's outcome metadata."""
    if (failure := node.failure) is not None:
        return failure
    for identifier, status in task.failure_types.items():
        if isinstance(task, TaskCall) and status is not None and status == node.exit_status:
            kind = get_object_loader().load_object(identifier)
            code = task.spec.process_class.spec().exit_codes(status)
            return kind(
                message=node.exit_message, invalidates_cache=node.exit_invalidates_cache or code.invalidates_cache
            )
    msg = f'task `{task.name}` failed with an unmapped exit status {node.exit_status}.'
    raise GraphRuntimeError(msg)


@dataclass(frozen=True)
class _Start:
    """A run to dispatch under an explicit provenance call-link name."""

    step: ProcessCall | BranchControl | LoopControl
    inputs: dict[str, t.Any]
    body: GraphIR | None = None
    index: int = 0

    @property
    def key(self) -> InstanceKey:
        """Return the scheduler identity of this execution."""
        return self.step.id, self.index

    @property
    def call_link_label(self) -> str:
        """Return the label used in provenance, not in scheduler state."""
        if isinstance(self.step, LoopControl):
            return f'{self.step.name}_iteration_{self.index}'
        return self.step.name


def _drops_none(step: GraphStep, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    contracts = _input_ports_at(step, path) if isinstance(step, ProcessCall) else input_declarations_at(step, path)
    return bool(contracts) and all(_drops_none_value(contract) for contract in contracts)


@dataclass
class _Step:
    """The dispatches decided by one scheduling step."""

    starts: list[_Start] = field(default_factory=list)

    def begin(
        self,
        step: ProcessCall | BranchControl | LoopControl,
        inputs: dict[str, t.Any],
        body: GraphIR | None = None,
        *,
        index: int = 0,
    ) -> None:
        """Record one graph step instance to dispatch."""
        self.starts.append(_Start(step=step, inputs=inputs, body=body, index=index))


class _GraphRunState(t.TypedDict, total=False):
    """The checkpointable scheduling progress of a graph run."""

    version: str
    instances: dict[str, int]
    dispatched: list[tuple[int, int, int]]
    done: list[tuple[int, int, int]]
    passed: dict[str, dict[str, t.Any]]


@dataclass
class GraphRun:
    """How far a graph has progressed; dispatch itself belongs to GraphProcess."""

    graph: GraphIR
    given: dict[str, t.Any] = field(default_factory=dict)
    instances: dict[StepId, int] = field(default_factory=dict)
    dispatched: dict[InstanceKey, int] = field(default_factory=dict)
    done: dict[InstanceKey, int] = field(default_factory=dict)
    passed: dict[StepId, dict[str, t.Any]] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)

    @property
    def pending(self) -> dict[InstanceKey, int]:
        """Return the dispatched instances that have not completed yet."""
        return {instance: pk for instance, pk in self.dispatched.items() if instance not in self.done}

    @property
    def finished(self) -> set[StepId]:
        """Return the steps whose instances all completed or passed state through."""
        return {
            name
            for name, runs in self.instances.items()
            if name in self.passed or all((name, index) in self.done for index in range(runs))
        }

    def _is_finished_ok(self, pk: int) -> bool:
        """Return whether a finished node succeeded, caching the answer per node."""
        if pk not in self._ok:
            self._ok[pk] = load_node(pk).is_finished_ok
        return self._ok[pk]

    @property
    def succeeded(self) -> set[StepId]:
        """Return the finished steps whose outputs all completed successfully.

        A caught failure counts as completed, so dependents can branch on the
        child's recorded outcome even though its success outputs are absent.
        """
        return {
            name
            for name in self.finished
            if name in self.passed
            or (
                all(self._has_result(name, self.done[name, index]) for index in range(self.instances[name]))
                and not self.missing_outputs(name)
                and not self.mistyped_outputs(name)
            )
        }

    def _has_result(self, name: StepId, pk: int) -> bool:
        """Return whether a finished step produced a usable graph result.

        A function task may publish its exit code as data. For caught failures,
        Python tasks record a failure type and wrapped processes map their status to one.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self.graph.step(name)
        if not isinstance(task, ProcessCall) or not node.is_failed:
            return False
        if not task.catch:
            if not isinstance(task, TaskCall):
                return False
            spec = task.spec.process_class.spec()
            if not isinstance(spec, TaskProcessSpec) or not spec.returns_exit_code:
                return False
            # An engine failure alone is not an exit code returned by the task.
            outputs = node.outputs
            status = outputs['status'] if 'status' in outputs else None
            return isinstance(status, Int) and status.value == node.exit_status
        if (identifier := node.failure_type) is not None:
            return identifier in task.failure_types
        return node.exit_status in (status for status in task.failure_types.values() if status is not None)

    def _is_mapped_failure(self, name: StepId) -> bool:
        """Return whether the latest instance of a finished task failed with a declared error mapping.

        The success arms of such a failure are absent by design, like the missing
        arm of a `Result` task, so they read as `None` downstream.
        """
        node = self._produced_by(name)
        assert node.pk is not None
        task = self.graph.step(name)
        return isinstance(task, ProcessCall) and task.catch and node.is_failed and self._has_result(name, node.pk)

    def missing_outputs(self, name: StepId) -> list[str]:
        """Return the declared outputs the latest instance of a finished task did not produce.

        A caught failure may legitimately produce no success outputs.
        """
        task = self.graph.step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        if self._is_mapped_failure(name):
            return []
        return _missing_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    def failure(self, name: StepId) -> Failure | None:
        """Return the typed failure recorded by a completed step, if any."""
        return self._produced_by(name).failure

    def mistyped_outputs(self, name: StepId) -> list[str]:
        """Return a message per declared output the latest instance of a finished task produced with another type."""
        task = self.graph.step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        return _mistyped_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    @property
    def failed(self) -> list[StepId]:
        """Return the finished steps with at least one unsuccessful output, in graph order."""
        failed = self.finished - self.succeeded
        return [step.id for step in self.graph.steps if step.id in failed]

    def step(self) -> _Step:
        """Advance scheduling: continue loops, then dispatch every ready step."""
        step = _Step()
        for graph_step in self.graph.steps:
            if isinstance(graph_step, LoopControl) and graph_step.id in self.instances:
                self._continue_loop(graph_step, step)
        succeeded = self.succeeded
        # Each productive pass starts at least one previously undispatched step.
        for _ in range(len(self.graph.steps)):
            done = succeeded | self.passed.keys()
            advanced = False
            for graph_step in self.graph.steps:
                if graph_step.id not in self.instances and self._try_begin(graph_step, done, step):
                    advanced = True
            if not advanced:
                break
        return step

    def started(self, instance: InstanceKey, pk: int) -> None:
        """Record the node dispatched for one step instance."""
        self.dispatched[instance] = pk

    def completed(self, instance: InstanceKey, pk: int) -> None:
        """Record the node produced by one step instance."""
        self.done[instance] = pk

    def bind_failure_captures(self, body: GraphIR) -> GraphIR:
        """Bind enclosing failure tests in the dispatched template, not in its input ports.

        The chosen booleans become part of the stored template, so they survive
        checkpoints and participate in its cache identity.
        """

        def bind(region: GraphIR, depth: int) -> GraphIR:
            if not any(capture.depth == depth for capture in region.failure_captures):
                return region
            return replace(region, steps=tuple(bind_step(step, depth) for step in region.steps))

        def bind_step(step: GraphStep, depth: int) -> GraphStep:
            if isinstance(step, LoopControl):
                return replace(step, body=bind(step.body, depth + 1))
            if not isinstance(step, BranchControl):
                return step
            body, otherwise = bind(step.body, depth + 1), bind(step.otherwise, depth + 1)
            predicate = step.predicate
            if not isinstance(predicate, FailureCapture) or predicate.depth != depth:
                return replace(step, body=body, otherwise=otherwise)
            producer = self.graph.step(predicate.step)
            assert isinstance(producer, ProcessCall) and producer.failure_output is not None
            failure = self._produced_value(predicate.step, producer.failure_output.path)
            return replace(
                step,
                body=body,
                otherwise=otherwise,
                predicate=Literal(value=_matches_predicate(step, failure)),
                condition_test='truthy',
                condition_type=None,
            )

        return bind(body, depth=1)

    def outputs(self) -> dict[str, t.Any]:
        """Collect the graph outputs from passthrough inputs and step outputs."""
        return self._resolve_output_tree(self.graph.outputs)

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
        if tree.step is None:
            return _at_or_default(self.given, tree.port)
        if tree.step in self.passed:
            return _at_or_default(self.passed[tree.step], tree.port)
        return self._produced_value(tree.step, tree.port)

    def to_dict(self) -> _GraphRunState:
        """Return the checkpointable scheduling progress, without the graph or inputs."""
        return {
            'version': _STATE_VERSION,
            'instances': {str(step_id): count for step_id, count in self.instances.items()},
            'dispatched': [(step_id, index, pk) for (step_id, index), pk in self.dispatched.items()],
            'done': [(step_id, index, pk) for (step_id, index), pk in self.done.items()],
            'passed': {str(step_id): dict(outputs) for step_id, outputs in self.passed.items()},
        }

    @classmethod
    def from_dict(
        cls,
        graph: GraphIR,
        given: dict[str, t.Any],
        data: Mapping[str, t.Any],
    ) -> GraphRun:
        """Rebuild the scheduling progress from a checkpoint."""
        _require_version(data.get('version'), _STATE_VERSION, 'graph run')

        def step_id(key: str | int) -> StepId:
            try:
                return graph.step(StepId(int(key))).id
            except (KeyError, ValueError) as exception:
                msg = f'graph run checkpoint refers to unknown step `{key}`.'
                raise GraphRuntimeError(msg) from exception

        run = cls(graph=graph, given=given)
        run.instances = {step_id(key): count for key, count in data.get('instances', {}).items()}
        run.dispatched = {(step_id(key), index): pk for key, index, pk in data.get('dispatched', [])}
        run.done = {(step_id(key), index): pk for key, index, pk in data.get('done', [])}
        run.passed = {step_id(key): dict(outputs) for key, outputs in data.get('passed', {}).items()}
        return run

    def _try_begin(self, graph_step: GraphStep, done: Set[StepId], step: _Step) -> bool:
        """Advance one step if the upstream values it needs are ready."""
        if isinstance(graph_step, BranchControl):
            return self._try_begin_branch(graph_step, done, step)
        step_id = graph_step.id
        if not self.graph.predecessors(step_id) <= done:
            return False
        inputs = self._bindings_for(graph_step)
        if isinstance(graph_step, LoopControl):
            self._begin_loop(graph_step, inputs, step)
        elif isinstance(graph_step, ExprStep):
            self._evaluate_expression(graph_step, inputs)
        else:
            assert isinstance(graph_step, ProcessCall)
            self.instances[step_id] = 1
            step.begin(graph_step, inputs, graph_step.body if isinstance(graph_step, GraphCall) else None)
        return True

    def _evaluate_expression(self, step: ExprStep, inputs: dict[str, t.Any]) -> None:
        """Evaluate an expression without dispatching a process or storing an output node."""
        result_type = step.output_type.select('result')
        assert isinstance(result_type, LeafType)
        types = result_type.types
        value = _runtime_value(types, evaluate_expression(step.expression, inputs))
        if types is not None and not isinstance(value, types):
            expected = ', '.join(kind.__name__ for kind in types)
            msg = f'expression step `{step.name}` expected {expected}, got {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        self.instances[step.id] = 0
        self.passed[step.id] = {'result': value}

    def _try_begin_branch(self, graph_step: BranchControl, done: Set[StepId], step: _Step) -> bool:
        """Wait for the predicate, then for inputs of the chosen arm only."""
        if not self.graph.ordering_predecessors(graph_step.id) <= done:
            return False
        predicate = graph_step.predicate
        if isinstance(predicate, Endpoint):
            if predicate.step is not None and predicate.step not in done:
                return False
            condition = self._resolve_output_tree(predicate)
        elif isinstance(predicate, Literal):
            condition = predicate.value
        else:
            msg = f'branch `{graph_step.name}` has an unbound failure capture.'
            raise GraphRuntimeError(msg)
        taken = graph_step.body if _matches_predicate(graph_step, condition) else graph_step.otherwise
        if not taken.enclosing_failure_steps <= done:
            return False
        ports = taken.input_names
        if any(
            edge.source is not Source.GRAPH_INPUT and edge.source not in done
            for edge in self.graph.incoming(graph_step.id, inputs=ports)
        ):
            return False
        inputs = self._bindings_for(graph_step, ports=ports)
        self.instances[graph_step.id] = 1
        step.begin(graph_step, inputs, taken)
        return True

    def _begin_loop(self, graph_step: LoopControl, inputs: dict[str, t.Any], step: _Step) -> None:
        """Start iterating a loop, or pass through never-entered initial state."""
        if graph_step.condition_port not in inputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(inputs[graph_step.condition_port]):
            self._pass_initial_state(graph_step, inputs)
            return
        self.instances[graph_step.id] = 0
        self._begin_iteration(graph_step, inputs, step)

    def _pass_initial_state(self, graph_step: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Complete a never-entered loop with its initial state, like Python would."""
        self.instances[graph_step.id] = 0
        self.passed[graph_step.id] = {name: inputs[name] for name in graph_step.body.outputs if name in inputs}

    def _continue_loop(self, graph_step: LoopControl, step: _Step) -> None:
        """Dispatch the next iteration once the previous one finished successfully."""
        count = self.instances[graph_step.id]
        last_pk = self.done.get((graph_step.id, count - 1))
        if last_pk is None or not self._is_finished_ok(last_pk):
            return
        last = load_node(last_pk)
        outputs = _returned(last)
        if graph_step.condition_port not in outputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[graph_step.condition_port]):
            return
        if count >= graph_step.max_iterations:
            msg = (
                f'loop `{graph_step.name}` exceeded {graph_step.max_iterations} iterations; '
                'check that its condition terminates.'
            )
            raise GraphMaxIterationsError(msg)
        # An iteration stores only the arms it produces; rebind every other body output
        # to `None` so the next iteration cannot read stale state from before the loop,
        # and regroup nested outputs from their flat iteration labels.
        carried = _regroup_returned_outputs(graph_step.body, outputs)
        absent = {name: None for name in graph_step.body.outputs if name not in outputs and name not in carried}
        inputs = self._bindings_for(graph_step)
        self._begin_iteration(graph_step, {**inputs, **absent, **outputs, **carried}, step)

    def _begin_iteration(self, graph_step: LoopControl, inputs: dict[str, t.Any], step: _Step) -> None:
        """Dispatch one numbered loop iteration over the loop body."""
        index = self.instances[graph_step.id]
        self.instances[graph_step.id] += 1
        step.begin(
            graph_step,
            {name: value for name, value in inputs.items() if name in graph_step.body.input_names},
            graph_step.body,
            index=index,
        )

    def _bindings_for(self, graph_step: GraphStep, *, ports: Collection[str] | None = None) -> dict[str, t.Any]:
        """Resolve the requested step inputs from their dependencies."""

        # Namespace dictionaries are mutable during wiring; never mutate the saved declaration.
        def copy(value: t.Any) -> t.Any:
            return {name: copy(item) for name, item in value.items()} if isinstance(value, dict) else value

        inputs = {name: copy(value) for name, value in graph_step.inputs.items() if ports is None or name in ports}
        for edge in self.graph.incoming(graph_step.id, inputs=ports):
            source, target = edge.source_port, edge.target_port
            if edge.source is not Source.GRAPH_INPUT:
                default = UNSPECIFIED if isinstance(graph_step, ExprStep) else None
                if edge.source in self.passed:
                    value = _at_or_default(self.passed[edge.source], source, default=default)
                else:
                    value = self._produced_value(edge.source, source, default=default)
            else:
                value = _at_or_default(self.given, source, default=UNSPECIFIED)
            if value is UNSPECIFIED or (value is None and _drops_none(graph_step, target)):
                continue
            if isinstance(graph_step, ExprStep) and isinstance(
                leaf := value_type_at(graph_step.input_type, target), LeafType
            ):
                # Graph inputs retain stored nodes for provenance; expressions read the declared runtime type.
                value = _runtime_value(leaf.types, value)
            _place(inputs, target, value)
        return inputs

    def _produced_value(self, name: StepId, path: str, *, default: object = None) -> t.Any:
        """Return the value one step produced at a path, or the fallback for an omitted output.

        An empty path names the whole declared outputs namespace, resolved to
        a plain mapping so region inputs receive values instead of a link
        manager. Only declared outputs can supply dependencies.
        """
        node = self._produced_by(name)
        step = self.graph.step(name)
        if isinstance(step, ProcessCall) and step.catch:
            if step.is_failure_path(path):
                return _caught_failure(step, node) if self._is_mapped_failure(name) else None
            if self._is_mapped_failure(name):
                return default
        outputs = node.outputs
        values = {key: outputs[key] for key, _ in step.output_type.fields if key in outputs}
        return _at_or_default(values, path, default=default)

    def _produced_by(self, name: StepId) -> Node:
        """Return the node produced by the latest instance of one step."""
        return load_node(self.done[name, self.instances[name] - 1])
