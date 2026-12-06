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
from aiida.engine.processes.graphs.inputs import _at, _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    ExprStep,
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
from aiida.engine.processes.graphs.tasks import is_calcjob_call
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR, _runtime_value
from aiida.orm import EnumData, GraphNode, Node, from_aiida_type, load_node, to_aiida_type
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
    step: ProcessCall | BranchControl | LoopControl
    inputs: dict[str, t.Any]
    body: GraphIR | None = None
    mutability: dict[str, BindingMutability] | None = None


def _drops_none(step: GraphStep, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    contracts = _input_ports_at(step, path) if isinstance(step, ProcessCall) else input_declarations_at(step, path)
    return bool(contracts) and all(_drops_none_value(contract) for contract in contracts)


@dataclass(frozen=True, kw_only=True)
class ConcurrencyConfig:
    """Limits for the direct children of a single graph run."""

    max_processes: int | None = None
    max_calcjobs: int | None = None

    @classmethod
    def from_mapping(cls, value: object) -> ConcurrencyConfig:
        """Validate launch configuration; omitted limits are unlimited."""
        if not isinstance(value, Mapping):
            msg = '`concurrency_config` must be a mapping.'
            raise GraphValidationError(msg)
        limits: dict[str, int] = {}
        for key, limit in value.items():
            if key not in ('max_processes', 'max_calcjobs'):
                msg = f'unknown `concurrency_config` key {key!r}.'
                raise GraphValidationError(msg)
            if type(limit) is not int or limit < 1:
                msg = f'`concurrency_config.{key}` must be a positive integer, got {limit!r}.'
                raise GraphValidationError(msg)
            limits[key] = limit
        return cls(**limits)


@dataclass(kw_only=True)
class _Step:
    """Dispatches decided in one scheduling pass and their remaining capacity."""

    process_slots: int | None = None
    calcjob_slots: int | None = None
    starts: list[_Start] = field(default_factory=list)

    def can_start(self, step: GraphStep) -> bool:
        """Return whether there is room to submit this child."""
        if self.process_slots is not None and self.process_slots <= 0:
            return False
        return self.calcjob_slots is None or self.calcjob_slots > 0 or not is_calcjob_call(step)

    def begin(
        self,
        instance: str,
        step: ProcessCall | BranchControl | LoopControl,
        inputs: dict[str, t.Any],
        body: GraphIR | None = None,
        *,
        mutability: dict[str, BindingMutability] | None = None,
    ) -> None:
        """Reserve capacity and record one graph step instance to dispatch."""
        if self.process_slots is not None:
            self.process_slots -= 1
        if self.calcjob_slots is not None and is_calcjob_call(step):
            self.calcjob_slots -= 1
        self.starts.append(_Start(instance=instance, step=step, inputs=inputs, body=body, mutability=mutability))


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
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig, kw_only=True)
    instances: dict[StepId, list[str]] = field(default_factory=dict)
    dispatched: dict[str, int] = field(default_factory=dict)
    done: dict[str, int] = field(default_factory=dict)
    passed: dict[StepId, dict[str, t.Any]] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)

    @property
    def pending(self) -> dict[str, int]:
        """Return the dispatched instances that have not completed yet."""
        return {instance: pk for instance, pk in self.dispatched.items() if instance not in self.done}

    @property
    def finished(self) -> set[StepId]:
        """Return the steps whose instances all completed or passed state through."""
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
    def succeeded(self) -> set[StepId]:
        """Return the finished steps whose outputs all completed successfully.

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

    def _has_result(self, name: StepId, pk: int) -> bool:
        """Return whether a finished step completed, counting declared failures as completed.

        Function tasks store the declared member on an `error` output. Process
        tasks cannot gain outputs, so their declaration matches the child exit
        status alone; the member is synthesized when the arm is read.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self.graph.step(name)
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

    def _is_mapped_failure(self, name: StepId) -> bool:
        """Return whether the latest instance of a finished task failed with a declared error mapping.

        The success arms of such a failure are absent by design, like the missing
        arm of a `Result` task, so they read as `None` downstream.
        """
        node = self._produced_by(name)
        assert node.pk is not None
        return node.is_failed and self._has_result(name, node.pk)

    def missing_outputs(self, name: StepId) -> list[str]:
        """Return the declared outputs the latest instance of a finished task did not produce.

        A mapped failure carries its outcome on the `error` arm; its absent
        success arms are not missing outputs.
        """
        task = self.graph.step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        if self._is_mapped_failure(name):
            return []
        return _missing_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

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
        """Continue loops, then dispatch ready steps with available capacity."""
        step = self._dispatch_plan()
        # A continuing loop reuses the slot freed by its previous iteration.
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

    def _dispatch_plan(self) -> _Step:
        """Account for already-submitted children before reserving slots for new ones."""
        max_processes, max_calcjobs = self.concurrency.max_processes, self.concurrency.max_calcjobs
        if max_processes is None and max_calcjobs is None:
            return _Step()
        pending = self.pending
        calcjob_slots = None
        if max_calcjobs is not None:
            calcjob_slots = max_calcjobs - sum(
                instance in pending
                for step in self.graph.steps
                if is_calcjob_call(step)
                for instance in self.instances.get(step.id, ())
            )
        return _Step(
            process_slots=None if max_processes is None else max_processes - len(pending),
            calcjob_slots=calcjob_slots,
        )

    def started(self, instance: str, pk: int) -> None:
        """Record the node dispatched for one step instance."""
        self.dispatched[instance] = pk

    def completed(self, instance: str, pk: int) -> None:
        """Record the node produced by one step instance."""
        self.done[instance] = pk

    def outputs(self) -> dict[str, t.Any]:
        """Collect the graph outputs from passthrough inputs and step outputs."""
        return self._resolve_output_tree(self.graph.outputs)

    def output_mutability(self) -> BindingMutability:
        """Collect permissions for the outputs as they were actually bound."""
        return output_mutability(
            self.graph.outputs,
            lambda end: select_mutability(
                self.mutability if end.step is None else self._step_output_mutability(end.step), end.port
            ),
        )

    def _step_output_mutability(self, name: StepId) -> BindingMutability:
        step = self.graph.step(name)
        if isinstance(step, TaskCall):
            return process_output_mutability(step)
        if isinstance(step, ExprStep):
            _, mutability = self._bindings_for(step)
            return {'result': expression_mutability(step.expression, mutability)}
        if name in self.passed:
            _, mutability = self._bindings_for(step)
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
        if tree.step is None:
            return _at_or_default(self.given, tree.port)
        if tree.step in self.passed:
            return _at_or_default(self.passed[tree.step], tree.port)
        return self._produced_value(tree.step, tree.port)

    def to_dict(self) -> _GraphRunState:
        """Return the checkpointable scheduling progress, without the graph or inputs."""
        return {
            'version': _STATE_VERSION,
            'instances': {str(step_id): list(runs) for step_id, runs in self.instances.items()},
            'dispatched': dict(self.dispatched),
            'done': dict(self.done),
            'passed': {str(step_id): dict(outputs) for step_id, outputs in self.passed.items()},
        }

    @classmethod
    def start(
        cls,
        graph: GraphIR,
        given: dict[str, t.Any],
        *,
        inherited_mutability: dict[str, BindingMutability] | None = None,
        concurrency: ConcurrencyConfig = ConcurrencyConfig(),
    ) -> GraphRun:
        """Initialize scheduling progress without a checkpoint."""
        mutability = (
            declared_input_mutability(graph.build_input_namespace())
            if graph.identifier is not None
            else inherited_mutability or {}
        )
        return cls(graph=graph, given=given, mutability=mutability, concurrency=concurrency)

    @classmethod
    def from_dict(
        cls,
        graph: GraphIR,
        given: dict[str, t.Any],
        data: Mapping[str, t.Any],
        *,
        inherited_mutability: dict[str, BindingMutability] | None = None,
        concurrency: ConcurrencyConfig = ConcurrencyConfig(),
    ) -> GraphRun:
        """Rebuild the scheduling progress from a checkpoint."""
        _require_version(data.get('version'), _STATE_VERSION, 'graph run')

        def step_id(key: str) -> StepId:
            try:
                return graph.step(StepId(int(key))).id
            except (KeyError, ValueError) as exception:
                msg = f'graph run checkpoint refers to unknown step `{key}`.'
                raise GraphRuntimeError(msg) from exception

        run = cls.start(graph, given, inherited_mutability=inherited_mutability, concurrency=concurrency)
        run.instances = {step_id(key): list(runs) for key, runs in data.get('instances', {}).items()}
        run.dispatched = dict(data.get('dispatched', {}))
        run.done = dict(data.get('done', {}))
        run.passed = {step_id(key): dict(outputs) for key, outputs in data.get('passed', {}).items()}
        return run

    def _try_begin(self, graph_step: GraphStep, done: Set[StepId], step: _Step) -> bool:
        """Advance one step if the upstream values it needs are ready."""
        if not isinstance(graph_step, ExprStep) and not step.can_start(graph_step):
            return False
        if isinstance(graph_step, BranchControl):
            return self._try_begin_branch(graph_step, done, step)
        step_id = graph_step.id
        if not self.graph.predecessors(step_id) <= done:
            return False
        inputs, mutability = self._bindings_for(graph_step)
        if isinstance(graph_step, LoopControl):
            self._begin_loop(graph_step, inputs, mutability, step)
        elif isinstance(graph_step, ExprStep):
            self._evaluate_expression(graph_step, inputs)
        else:
            assert isinstance(graph_step, ProcessCall)
            for ports in graph_step.input_ports():
                check_write_permissions(ports, mutability, graph_step.name, values=inputs)
            self.instances[step_id] = [graph_step.name]
            step.begin(
                graph_step.name, graph_step, inputs, graph_step.body if isinstance(graph_step, GraphCall) else None
            )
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
        self.instances[step.id] = []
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
        else:
            condition = predicate.value
        if graph_step.condition_test == 'is_none':
            selected = condition is None
        elif graph_step.condition_test == 'is_not_none':
            selected = condition is not None
        elif graph_step.condition_test in ('is_member', 'is_not_member'):
            matched = _holds_member(graph_step, condition)
            selected = matched if graph_step.condition_test == 'is_member' else not matched
        else:
            selected = _holds(condition)
        taken = graph_step.body if selected else graph_step.otherwise
        ports = taken.input_names
        if any(
            edge.source is not Source.GRAPH_INPUT and edge.source not in done
            for edge in self.graph.incoming(graph_step.id, inputs=ports)
        ):
            return False
        inputs, mutability = self._bindings_for(graph_step, ports=ports)
        self.instances[graph_step.id] = [graph_step.name]
        step.begin(graph_step.name, graph_step, inputs, taken, mutability=mutability)
        return True

    def _begin_loop(
        self, graph_step: LoopControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Start iterating a loop, or pass through never-entered initial state."""
        if graph_step.condition_port not in inputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(inputs[graph_step.condition_port]):
            self._pass_initial_state(graph_step, inputs)
            return
        self.instances[graph_step.id] = []
        self._begin_iteration(graph_step, inputs, mutability, step)

    def _pass_initial_state(self, graph_step: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Complete a never-entered loop with its initial state, like Python would."""
        self.instances[graph_step.id] = []
        self.passed[graph_step.id] = {name: inputs[name] for name in graph_step.body.outputs if name in inputs}

    def _continue_loop(self, graph_step: LoopControl, step: _Step) -> None:
        """Dispatch the next iteration once the previous one finished successfully."""
        runs = self.instances[graph_step.id]
        if not runs or any(instance not in self.done for instance in runs):
            return
        if not self._is_finished_ok(self.done[runs[-1]]):
            return
        last = load_node(self.done[runs[-1]])
        outputs = _returned(last)
        if graph_step.condition_port not in outputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[graph_step.condition_port]):
            return
        if len(runs) >= graph_step.max_iterations:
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
        inputs, mutability = self._bindings_for(graph_step)
        updated = last.base.attributes.get(GraphNode.OUTPUT_MUTABILITY_KEY, False)
        mutability.update({name: select_mutability(updated, name) for name in graph_step.body.outputs})
        self._begin_iteration(graph_step, {**inputs, **absent, **outputs, **carried}, mutability, step)

    def _begin_iteration(
        self, graph_step: LoopControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Dispatch one numbered loop iteration over the loop body."""
        instance = f'{graph_step.name}_iteration_{len(self.instances[graph_step.id])}'
        self.instances[graph_step.id].append(instance)
        step.begin(
            instance,
            graph_step,
            {name: value for name, value in inputs.items() if name in graph_step.body.input_names},
            graph_step.body,
            mutability=mutability,
        )

    def _bindings_for(
        self, graph_step: GraphStep, *, ports: Collection[str] | None = None
    ) -> tuple[dict[str, t.Any], dict[str, BindingMutability]]:
        """Resolve the requested step inputs and permissions from their dependencies."""

        # Namespace dictionaries are mutable during wiring; never mutate the saved declaration.
        def copy(value: t.Any) -> t.Any:
            return {name: copy(item) for name, item in value.items()} if isinstance(value, dict) else value

        inputs = {name: copy(value) for name, value in graph_step.inputs.items() if ports is None or name in ports}
        mutability: dict[str, BindingMutability] = {}
        for edge in self.graph.incoming(graph_step.id, inputs=ports):
            source, target = edge.source_port, edge.target_port
            if edge.source is not Source.GRAPH_INPUT:
                default = UNSPECIFIED if isinstance(graph_step, ExprStep) else None
                if edge.source in self.passed:
                    value = _at_or_default(self.passed[edge.source], source, default=default)
                else:
                    value = self._produced_value(edge.source, source, default=default)
                origin = self._step_output_mutability(edge.source)
            else:
                value = _at_or_default(self.given, source, default=UNSPECIFIED)
                origin = self.mutability
            if value is UNSPECIFIED or (value is None and _drops_none(graph_step, target)):
                continue
            if isinstance(graph_step, ExprStep) and isinstance(
                leaf := value_type_at(graph_step.input_type, target), LeafType
            ):
                # Graph inputs retain stored nodes for provenance; expressions read the declared runtime type.
                value = _runtime_value(leaf.types, value)
            _place(inputs, target, value)
            set_binding_mutability(mutability, target, select_mutability(origin, source))
        return inputs, mutability

    def _produced_value(self, name: StepId, path: str, *, default: object = None) -> t.Any:
        """Return the value one step produced at a path, or the fallback for an omitted output.

        An empty path names the whole declared outputs namespace, resolved to
        a plain mapping so region inputs receive values instead of a link
        manager. Undeclared outputs of a dynamic namespace stay behind, since
        validation checked the edge against the declared ports only. Process
        tasks declare no error output, so a mapped failure synthesizes its
        member from the child exit status. Absent success arms read as `None`,
        like the missing arm of a `Result` task.
        """
        node = self._produced_by(name)
        step = self.graph.step(name)
        outputs = node.outputs
        values = {key: outputs[key] for key, _ in step.output_type.fields if key in outputs}
        if isinstance(step, TaskCall) and 'error' not in values and self._is_mapped_failure(name):
            values['error'] = _error_member(step, node)
        return _at_or_default(values, path, default=default)

    def _produced_by(self, name: StepId) -> Node:
        """Return the node produced by the latest instance of one step."""
        return load_node(self.done[self.instances[name][-1]])
