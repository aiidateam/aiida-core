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

import logging
import typing as t
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field

import cloudpickle

from aiida.common.exceptions import GraphMaxIterationsError, GraphRuntimeError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.expressions import evaluate_expression
from aiida.engine.processes.graphs.inputs import _at, _drops_none_value, _place, _prepare_graph_inputs
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Endpoint,
    ExprStep,
    GraphIR,
    GraphStep,
    HelperCall,
    LoopControl,
    MapCall,
    OutputTree,
    ProcessCall,
    Source,
    StepId,
    TaskCall,
    TaskIR,
    _input_ports_at,
    _require_version,
    input_declarations_at,
)
from aiida.engine.processes.graphs.maps import collector_inputs
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    PortNamespaceDeclaration,
    value_type_at,
)
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR, _runtime_value
from aiida.orm import (
    Data,
    EnumData,
    Node,
    from_aiida_type,
    load_node,
    to_aiida_type,
)
from aiida.orm.nodes.data.bool import Bool

__all__ = ('GraphRun', 'InstanceKey')

LOGGER = logging.getLogger(__name__)

_STATE_VERSION = '0.1'
_MAX_LABEL_LENGTH = 255

# One execution of a step within the run holding it: the step ID and the execution index.
_Execution: t.TypeAlias = tuple[StepId, int]

# A call is identified within its graph run, independently of its call-link label: by the body
# executions enclosing it, outermost first, followed by its own execution.
InstanceKey: t.TypeAlias = tuple[_Execution, ...]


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


def _helper_node_type(value: object, seen: set[int]) -> type[Data] | None:
    """Find nested Data without repeatedly visiting shared or cyclic containers."""
    if isinstance(value, Data):
        return type(value)
    if id(value) in seen:
        return None
    members: Iterable[object]
    if isinstance(value, Mapping):
        members = (item for pair in value.items() for item in pair)
    elif isinstance(value, Collection) and not isinstance(value, (str, bytes, bytearray)):
        members = value
    else:
        return None
    seen.add(id(value))
    for member in members:
        if kind := _helper_node_type(member, seen):
            return kind
    return None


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


def _mistyped_resolved_outputs(declared: PortNamespaceDeclaration, outputs: t.Any, path: str) -> list[str]:
    """Return a message per resolved frame output holding another node type.

    Absent leaves stay out of the resolved outputs; like task outputs, they read
    as legitimately omitted here and never as a mistyped value.
    """
    messages: list[str] = []
    values: Mapping[str, t.Any] = outputs if isinstance(outputs, Mapping) else {}
    for name, declaration in declared.fields:
        leaf: str = f'{path}.{name}' if path else name
        value: t.Any = values.get(name)
        if isinstance(declaration, PortNamespaceDeclaration):
            messages.extend(_mistyped_resolved_outputs(declaration, value, leaf))
            continue
        if value is None or not declaration.types or isinstance(value, declaration.types):
            continue
        expected: str = ', '.join(kind.__name__ for kind in declaration.types)
        messages.append(f'graph output `{leaf}` returned `{type(value).__name__}`, expected `{expected}`')
    return messages


def _absent_as_none(tree: OutputTree, value: t.Any) -> t.Any:
    """Return one body output with every absent leaf as `None`, keeping the namespace structure.

    A body run omits absent leaves from its outputs. Carrying the omission over
    would let the next iteration keep a stale earlier value, so each absent leaf
    becomes `None`, which input filling resolves per port to absent, a default,
    or a nullable value.
    """
    if not isinstance(tree, dict):
        return value
    values = value if isinstance(value, Mapping) else {}
    return {name: _absent_as_none(child, values.get(name)) for name, child in tree.items()}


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


def _instance_key(data: Iterable[Sequence[int]]) -> InstanceKey:
    """Rebuild an instance key from its checkpointed executions."""
    return tuple((StepId(int(step)), int(index)) for step, index in data)


@dataclass(frozen=True)
class _Start:
    """A process call to dispatch under an explicit provenance call-link name."""

    key: InstanceKey
    call_link_label: str
    step: ProcessCall
    inputs: dict[str, t.Any]


class _MapItem(t.NamedTuple):
    """One map item call together with its `dict` key, if the map iterates a mapping."""

    start: _Start
    key: str | None


@dataclass(frozen=True)
class _MapBatch:
    """The item calls of one map, which are all prepared before any is dispatched."""

    placement: str
    items: tuple[_MapItem, ...]

    def describe(self, item: _MapItem) -> str:
        """Return the placement, label, and `dict` key naming one item in a message."""
        position = f' (key `{item.key}`)' if item.key is not None else ''
        return f'map `{self.placement}` item `{item.start.call_link_label}`{position}'


def _drops_none(step: GraphStep, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    contracts = _input_ports_at(step, path) if isinstance(step, ProcessCall) else input_declarations_at(step, path)
    return bool(contracts) and all(_drops_none_value(contract) for contract in contracts)


@dataclass
class _Step:
    """The dispatches decided by one scheduling step."""

    dispatches: list[_Start | _MapBatch] = field(default_factory=list)

    @property
    def starts(self) -> list[_Start]:
        """Return every process call to dispatch, with map items in place; a test-only flattened view."""
        batches = (
            (item.start for item in entry.items) if isinstance(entry, _MapBatch) else (entry,)
            for entry in self.dispatches
        )
        return [start for batch in batches for start in batch]

    def begin(self, key: InstanceKey, call_link_label: str, step: ProcessCall, inputs: dict[str, t.Any]) -> None:
        """Record one process call to dispatch."""
        self.dispatches.append(_Start(key=key, call_link_label=call_link_label, step=step, inputs=inputs))

    def begin_map(self, batch: _MapBatch) -> None:
        """Record the item calls of one map to dispatch together."""
        self.dispatches.append(batch)


class _ScopeState(t.TypedDict):
    """The checkpointable progress of the steps of one graph or body run, keyed by step ID."""

    instances: dict[str, InstanceKey]
    passed: dict[str, dict[str, t.Any]]
    iterations: dict[str, int]
    bodies: dict[str, _BodyState]
    maps: dict[str, list[InstanceKey]]
    map_keys: dict[str, list[str]]


class _BodyState(_ScopeState, total=False):
    """The checkpointable progress of one branch arm or loop iteration run.

    `arm` names the taken side of a branch and is absent for a loop iteration.
    """

    given: t.Required[dict[str, t.Any]]
    arm: t.Literal['body', 'otherwise']


class _GraphRunState(_ScopeState):
    """The checkpointable scheduling progress of a graph run."""

    version: str
    dispatched: list[tuple[InstanceKey, int]]
    done: list[tuple[InstanceKey, int]]
    call_labels: list[tuple[str, InstanceKey, str]]


class _ItemProblem(t.NamedTuple):
    """Why one completed map item has no usable result."""

    index: int  # type: ignore[assignment]  # pyright: ignore[reportIncompatibleMethodOverride]
    pk: int
    problem: str


@dataclass(frozen=True)
class _MapRun:
    """The dispatched items of one map step, which read their progress from the shared `done` records."""

    step: MapCall
    items: tuple[InstanceKey, ...]
    keys: tuple[str, ...] | None = None

    def settled(self, done: Mapping[InstanceKey, int]) -> bool:
        """Return whether every item completed."""
        return all(instance in done for instance in self.items)

    def collected(self, done: Mapping[InstanceKey, int]) -> dict[str, t.Any]:
        """Return the collector inputs holding the result of every item, in item order."""
        port = self.step.callee.result_port
        return collector_inputs([_at(load_node(done[instance]).outputs, port) for instance in self.items], self.keys)


@dataclass
class GraphRun:
    """How far a graph has progressed; dispatch itself belongs to GraphProcess.

    Branch arms and loop iterations run as body runs of the graph that contains them:
    each is a `GraphRun` over the body template, keyed by its control step in `bodies`,
    with its own `given` inputs. Its `scope` holds the body executions enclosing it,
    which prefix the key of every call it dispatches, and its `address` prefixes their
    call-link labels. All runs of one graph share `dispatched`, `done`, and `call_labels`, which are
    keyed by those unique keys. A body run that finishes successfully collapses into
    the `passed` outputs of its control step, so finished iterations leave only the
    carried state and the iteration count.

    A map step dispatches one call per element, recorded in `maps`, and once every item
    succeeded a collector call, recorded in `instances` like any other process call.
    """

    graph: GraphIR
    given: dict[str, t.Any] = field(default_factory=dict)
    scope: tuple[_Execution, ...] = ()
    address: str = ''
    instances: dict[StepId, InstanceKey] = field(default_factory=dict)
    dispatched: dict[InstanceKey, int] = field(default_factory=dict)
    done: dict[InstanceKey, int] = field(default_factory=dict)
    frame: str = ''
    call_labels: dict[str, tuple[InstanceKey, str]] = field(default_factory=dict)
    passed: dict[StepId, dict[str, t.Any]] = field(default_factory=dict)
    iterations: dict[StepId, int] = field(default_factory=dict)
    bodies: dict[StepId, GraphRun] = field(default_factory=dict)
    maps: dict[StepId, _MapRun] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)
    _map_problems_cache: dict[StepId, tuple[_ItemProblem, ...]] = field(default_factory=dict, repr=False, compare=False)

    @property
    def pending(self) -> dict[InstanceKey, int]:
        """Return the dispatched instances that have not completed yet."""
        return {instance: pk for instance, pk in self.dispatched.items() if instance not in self.done}

    @property
    def settled(self) -> bool:
        """Return whether every begun call completed and every body run settled.

        Scheduling begins every ready step before this is checked, so a settled run
        cannot progress any further.
        """
        return (
            all(instance in self.done for instance in self.instances.values())
            and all(run.settled(self.done) for run in self.maps.values())
            and all(body.settled for body in self.bodies.values())
        )

    @property
    def finished(self) -> set[StepId]:
        """Return the steps that completed, passed state through, or hold a settled failed body or map run."""
        return (
            {name for name, instance in self.instances.items() if instance in self.done}
            | self.passed.keys()
            | {name for name, body in self.bodies.items() if body.settled and body.failed}
            | {
                name
                for name in self.maps
                if (run := self._uncollected_map(name)) is not None
                and run.settled(self.done)
                and self._map_problems(run)
            }
        )

    def _uncollected_map(self, name: StepId) -> _MapRun | None:
        """Return the run of a map step whose collector has not begun, or `None` for any other step."""
        return None if name in self.instances else self.maps.get(name)

    def _map_problems(self, run: _MapRun) -> tuple[_ItemProblem, ...]:
        """Return the index, pk, and problem of each completed item of a map without a usable result.

        An item that did not finish successfully reports only that, never its absent outputs. Completed items
        never change, so settled problems are cached here, keyed by step: a fresh map begun for the same step
        (a new loop iteration) or restored from a checkpoint replaces the entry, and the cache is derived
        progress, never checkpointed itself.
        """
        if (cached := self._map_problems_cache.get(run.step.id)) is not None:
            return cached
        port = run.step.callee.result_port
        declared = run.step.callee.declared_outputs if isinstance(run.step.callee, TaskIR) else None
        problems: list[_ItemProblem] = []
        for index, instance in enumerate(run.items):
            if instance not in self.done:
                continue
            pk = self.done[instance]
            if not self._is_finished_ok(pk):
                problems.append(_ItemProblem(index=index, pk=pk, problem='did not finish successfully'))
                continue
            node = load_node(pk)
            if _at_or_default(node.outputs, port) is None:
                problems.append(
                    _ItemProblem(index=index, pk=pk, problem=f'finished without its declared outputs {[port]}')
                )
            if declared is not None:
                mistyped = _mistyped_declared_outputs(declared, node)
                problems.extend(_ItemProblem(index=index, pk=pk, problem=message) for message in mistyped)
        settled = tuple(problems)
        if run.settled(self.done):
            self._map_problems_cache[run.step.id] = settled
        return settled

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
                name in self.instances
                and self._has_result(name, self.done[self.instances[name]])
                and not self.missing_outputs(name)
                and not self.mistyped_outputs(name)
            )
        }

    def _has_result(self, name: StepId, pk: int) -> bool:
        """Return whether a finished step produced its result or a caught failure.

        Function tasks store the declared member on an `error` output. For wrapped
        processes the declared member is synthesized from the child exit status.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self.graph.step(name)
        if not isinstance(task, TaskCall) or not task.catch or not node.is_failed:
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
        """Return whether a finished task failed with a declared error mapping.

        The success arms of such a failure are absent by design, like the missing
        arm of a `Result` task, so they read as `None` downstream.
        """
        node = self._produced_by(name)
        assert node.pk is not None
        return node.is_failed and self._has_result(name, node.pk)

    def missing_outputs(self, name: StepId) -> list[str]:
        """Return the declared outputs a finished task did not produce.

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
        """Return a message per declared output a finished task produced with another type."""
        task = self.graph.step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        return _mistyped_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    def failure_reports(self, name: StepId) -> list[str]:
        """Return a report line per reason a failed step has no usable result.

        A failed map names each item without a usable result by its label, its key for a
        `dict` map, and its pk; a task call names its missing and mistyped outputs.
        """
        label = self.call_link_label(name)
        if (run := self._uncollected_map(name)) is not None:
            return [f'map `{label}` {message}' for message in self._map_item_reports(run)]
        reports: list[str] = []
        if missing := self.missing_outputs(name):
            reports.append(f'step `{label}` finished without its declared outputs {missing}')
        reports.extend(f'step `{label}` {message}' for message in self.mistyped_outputs(name))
        return reports

    def _map_item_reports(self, run: _MapRun) -> list[str]:
        """Return a message per completed map item without a usable result, naming its label, key, and pk."""
        messages: list[str] = []
        for item in self._map_problems(run):
            position = f'key `{run.keys[item.index]}`, pk {item.pk}' if run.keys is not None else f'pk {item.pk}'
            label = self._qualify(self._map_label(run.step, str(item.index)))
            messages.append(f'item `{label}` ({position}) {item.problem}')
        return messages

    def mistyped_frame_outputs(self, outputs: Mapping[str, t.Any]) -> list[str]:
        """Return a message per resolved frame output holding another node type.

        Publishing resolves the output tree to existing nodes before linking
        them; without this check the first mistyped value raises from `out`,
        excepting the frame instead of failing it with a diagnostic.
        """
        return _mistyped_resolved_outputs(self.graph.output_declaration, outputs, '')

    @property
    def failed(self) -> list[StepId]:
        """Return the finished steps with at least one unsuccessful output, in graph order."""
        failed = self.finished - self.succeeded
        return [step.id for step in self.graph.steps if step.id in failed]

    def first_failure(self) -> tuple[GraphRun, StepId] | None:
        """Return the first failed process call and the run holding it, descending into failed body runs."""
        for name in self.failed:
            if name in self.bodies:
                return self.bodies[name].first_failure()
            return self, name
        return None

    def step(self) -> _Step:
        """Advance scheduling: begin every ready step and settle body runs, then return the dispatches."""
        step = _Step()
        self._advance(step)
        return step

    def started(self, instance: InstanceKey, pk: int) -> None:
        """Record the node dispatched for one step instance."""
        self.dispatched[instance] = pk

    def completed(self, instance: InstanceKey, pk: int) -> None:
        """Record the node produced by one step instance."""
        self.done[instance] = pk

    def call_link_label(self, name: StepId) -> str:
        """Return the name of one step qualified by this run's scope, the call-link label of a process call."""
        return self._qualify(self.graph.step(name).name)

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
        """Return the checkpointable scheduling progress, without the graph or its launch inputs."""
        return {
            'version': _STATE_VERSION,
            **self._scope_dict(),
            'dispatched': list(self.dispatched.items()),
            'done': list(self.done.items()),
            'call_labels': [(label, key, owner) for label, (key, owner) in self.call_labels.items()],
        }

    def _scope_dict(self) -> _ScopeState:
        """Return the progress of this run's own steps and of its body runs."""
        return {
            'instances': {str(name): instance for name, instance in self.instances.items()},
            'passed': {str(name): dict(outputs) for name, outputs in self.passed.items()},
            'iterations': {str(name): count for name, count in self.iterations.items()},
            'bodies': {str(name): self._body_dict(name, body) for name, body in self.bodies.items()},
            'maps': {str(name): list(run.items) for name, run in self.maps.items()},
            'map_keys': {str(name): list(run.keys) for name, run in self.maps.items() if run.keys is not None},
        }

    def _body_dict(self, name: StepId, body: GraphRun) -> _BodyState:
        """Return the progress of one body run with the inputs it was entered with."""
        scope = body._scope_dict()
        state: _BodyState = {
            'given': dict(body.given),
            'instances': scope['instances'],
            'passed': scope['passed'],
            'iterations': scope['iterations'],
            'bodies': scope['bodies'],
            'maps': scope['maps'],
            'map_keys': scope['map_keys'],
        }
        control = self.graph.step(name)
        if isinstance(control, BranchControl):
            state['arm'] = 'body' if body.graph is control.body else 'otherwise'
        return state

    @classmethod
    def from_dict(
        cls,
        graph: GraphIR,
        given: dict[str, t.Any],
        data: Mapping[str, t.Any],
    ) -> GraphRun:
        """Rebuild the scheduling progress from a checkpoint."""
        _require_version(data.get('version'), _STATE_VERSION, 'graph run')
        run = cls(
            graph=graph,
            given=given,
            dispatched={_instance_key(key): pk for key, pk in data.get('dispatched', [])},
            done={_instance_key(key): pk for key, pk in data.get('done', [])},
            call_labels={label: (_instance_key(key), owner) for label, key, owner in data.get('call_labels', [])},
        )
        run._restore(data)
        return run

    def _restore(self, data: Mapping[str, t.Any]) -> None:
        """Restore the progress of this run's own steps and rebuild its body runs."""
        self.instances = {
            self._step_id(key): _instance_key(instance) for key, instance in data.get('instances', {}).items()
        }
        self.passed = {self._step_id(key): dict(outputs) for key, outputs in data.get('passed', {}).items()}
        self.iterations = {self._step_id(key): count for key, count in data.get('iterations', {}).items()}
        self.maps = {}
        self._map_problems_cache = {}
        map_keys: Mapping[str, list[str]] = data.get('map_keys', {})
        for key, items in data.get('maps', {}).items():
            graph_step = self.graph.step(self._step_id(key))
            assert isinstance(graph_step, MapCall)
            keys = tuple(map_keys[key]) if key in map_keys else None
            self.maps[graph_step.id] = _MapRun(graph_step, tuple(_instance_key(instance) for instance in items), keys)
        for key, state in data.get('bodies', {}).items():
            control = self.graph.step(self._step_id(key))
            if isinstance(control, LoopControl):
                template = control.body
            elif isinstance(control, BranchControl):
                template = control.body if state.get('arm') == 'body' else control.otherwise
            else:
                msg = f'graph run checkpoint enters a body of step `{control.name}`, which holds none.'
                raise GraphRuntimeError(msg)
            body = self._body_run(control, template, dict(state['given']))
            body._restore(state)
            self.bodies[control.id] = body

    def _step_id(self, key: str) -> StepId:
        """Return the step ID a checkpoint key names, rejecting steps outside this run's graph."""
        try:
            return self.graph.step(StepId(int(key))).id
        except (KeyError, ValueError) as exception:
            msg = f'graph run checkpoint refers to unknown step `{key}`.'
            raise GraphRuntimeError(msg) from exception

    def _is_begun(self, name: StepId) -> bool:
        """Return whether a step started a call, passed state through, or entered a body run."""
        return name in self.instances or name in self.passed or name in self.bodies or name in self.maps

    def _advance(self, step: _Step) -> None:
        """Begin ready steps and settle body runs until no step changes without a dispatch.

        Each pass that reports progress begins a step, collapses a settled body run, or
        enters the next loop iteration, so the loop ends once only dispatched calls remain.
        """
        advanced = True
        while advanced:
            advanced = False
            ready = self.succeeded | self.passed.keys()
            for graph_step in self.graph.steps:
                advanced |= self._advance_step(graph_step, ready, step)

    def _advance_step(self, graph_step: GraphStep, ready: Set[StepId], step: _Step) -> bool:
        """Advance one step's body run or map, or begin the step; return whether it progressed."""
        if graph_step.id in self.bodies:
            assert isinstance(graph_step, (BranchControl, LoopControl))
            return self._advance_body(graph_step, step)
        if (run := self._uncollected_map(graph_step.id)) is not None:
            return self._continue_map(run, step)
        return not self._is_begun(graph_step.id) and self._try_begin(graph_step, ready, step)

    def _advance_body(self, graph_step: BranchControl | LoopControl, step: _Step) -> bool:
        """Advance one body run and collapse it once it settles successfully.

        A settled failed body run stays in `bodies`, which marks its control step failed.
        """
        body = self.bodies[graph_step.id]
        body._advance(step)
        if not body.settled or body.failed:
            return False
        outputs = body.outputs()
        body._forget()
        del self.bodies[graph_step.id]
        if isinstance(graph_step, LoopControl):
            self._continue_loop(graph_step, outputs)
        else:
            self.passed[graph_step.id] = outputs
        return True

    def _forget(self) -> None:
        """Drop the call records of this run and its body runs from the shared progress."""
        for instance in (*self.instances.values(), *(item for run in self.maps.values() for item in run.items)):
            self.dispatched.pop(instance, None)
            self.done.pop(instance, None)
        for body in self.bodies.values():
            body._forget()

    def _qualify(self, name: str) -> str:
        """Return a name behind this run's address, as a valid call-link label."""
        label = f'{self.address}{PORT_NAMESPACE_SEPARATOR}{name}' if self.address else name
        if len(label) > _MAX_LABEL_LENGTH:
            msg = (
                f'call site `{label}` exceeds {_MAX_LABEL_LENGTH} characters as a call-link label; '
                'nest fewer branches and loops or shorten their task names.'
            )
            raise GraphRuntimeError(msg)
        return label

    def _body_address(self, control: BranchControl | LoopControl, template: GraphIR) -> str:
        """Return the address of a loop iteration or the selected branch arm."""
        if isinstance(control, LoopControl):
            return self._qualify(f'{control.name}_iteration_{self.iterations[control.id] - 1}')
        arm = 'if' if template is control.body else 'else'
        return self._qualify(f'{control.name}{PORT_NAMESPACE_SEPARATOR}{arm}')

    def _body_run(self, control: BranchControl | LoopControl, template: GraphIR, inputs: dict[str, t.Any]) -> GraphRun:
        """Return a body run sharing this run's call records, entered with the given body inputs.

        A branch arm is the single execution of its branch; a loop iteration is the execution its index numbers.
        """
        index = self.iterations[control.id] - 1 if isinstance(control, LoopControl) else 0
        return GraphRun(
            graph=template,
            given=inputs,
            scope=(*self.scope, (control.id, index)),
            address=self._body_address(control, template),
            dispatched=self.dispatched,
            done=self.done,
            frame=self._body_frame(control, template, index),
            call_labels=self.call_labels,
        )

    def _body_frame(self, control: BranchControl | LoopControl, template: GraphIR, index: int) -> str:
        """Describe where a body run executes, for diagnostics that name both colliding frames."""
        if isinstance(control, LoopControl):
            segment = f'iteration {index} of loop `{control.name}`'
        else:
            arm = 'if' if template is control.body else 'else'
            segment = f'{arm} arm of branch `{control.name}`'
        return f'{self.frame} > {segment}' if self.frame else segment

    def _claim_call_label(self, label: str, key: InstanceKey, step: ProcessCall) -> None:
        """Claim a provenance call-link label before dispatching, rejecting a collision.

        A label-keyed provenance lookup cannot tell two calls under one label apart, so each
        dispatched call needs its own: a task alias can straddle a generated body address (for
        example `loop_1_iteration_0__decrement`). The clash is only known at dispatch, since
        loop iteration counts depend on the data, so the second claim raises instead. Claims are
        never released: the call links stay in provenance even after a body run collapses.
        """
        owner = self.call_labels.get(label)
        description = f'step `{step.name}`' if not self.frame else f'step `{step.name}` in {self.frame}'
        if owner is not None and owner[0] != key:
            msg = (
                f'call-link label `{label}` is already used by {owner[1]}; '
                f'{description} would reuse it under the same caller. '
                'Rename one call site so each keeps its own provenance.'
            )
            raise GraphRuntimeError(msg)
        self.call_labels[label] = (key, description)

    def _enter_body(self, control: BranchControl | LoopControl, template: GraphIR, inputs: dict[str, t.Any]) -> None:
        """Enter a body run, filling its declared inputs like a graph boundary does."""
        given = _prepare_graph_inputs(
            template.build_input_namespace(),
            {name: value for name, value in inputs.items() if name in template.input_names},
            template.identifier,
        )
        self.bodies[control.id] = self._body_run(control, template, given)

    def _try_begin(self, graph_step: GraphStep, done: Set[StepId], step: _Step) -> bool:
        """Advance one step if the upstream values it needs are ready."""
        if isinstance(graph_step, BranchControl):
            return self._try_begin_branch(graph_step, done)
        step_id = graph_step.id
        if not self.graph.predecessors(step_id) <= done:
            return False
        inputs = self._bindings_for(graph_step)
        if isinstance(graph_step, LoopControl):
            self._begin_loop(graph_step, inputs)
        elif isinstance(graph_step, ExprStep):
            self._evaluate_expression(graph_step, inputs)
        elif isinstance(graph_step, HelperCall):
            self._call_helper(graph_step, inputs)
        elif isinstance(graph_step, MapCall):
            self._begin_map(graph_step, inputs, step)
        else:
            assert isinstance(graph_step, ProcessCall)
            key = (*self.scope, (step_id, 0))
            label = self.call_link_label(step_id)
            self._claim_call_label(label, key, graph_step)
            self.instances[step_id] = key
            step.begin(key, label, graph_step, inputs)
        return True

    def _map_label(self, step: MapCall, suffix: str) -> str:
        """Return the label of a map item or collector, avoiding every step label of this graph.

        Item suffixes are indices and the collector suffix is `collect`, so they cannot clash with each other.
        The label derives from the graph alone, so a restored run finds the same calls.
        """
        taken = set(self.graph.step_names)
        candidate = f'{step.name}_{suffix}'
        while candidate in taken:
            candidate = f'{candidate}_map'
        return candidate

    def _map_members(self, step: MapCall, inputs: Mapping[str, t.Any]) -> tuple[list[t.Any], tuple[str, ...] | None]:
        """Return the members one map iterates with their keys for a mapping, failing loudly on any other kind."""
        given = inputs.get('collection')
        try:
            return step.container.members(given)
        except TypeError as exception:
            *others, last = (f'`{kind.__name__}`' for kind in step.container.collection_types)
            msg = (
                f'map `{step.name}` iterates a {step.container.value} collection ({", ".join(others)} or {last}) '
                f'but received `{type(given).__name__}`.'
            )
            raise GraphRuntimeError(msg) from exception

    def _begin_map(self, graph_step: MapCall, inputs: dict[str, t.Any], step: _Step) -> None:
        """Dispatch one call per element in a single step, collecting an empty container at once."""
        members, keys = self._map_members(graph_step, inputs)
        call = graph_step.item_call()
        items: list[_MapItem] = []
        for index, element in enumerate(members):
            key = (*self.scope, (graph_step.id, index))
            label = self._qualify(self._map_label(graph_step, str(index)))
            self._claim_call_label(label, key, call)
            start = _Start(key=key, call_link_label=label, step=call, inputs={graph_step.item_input_name: element})
            items.append(_MapItem(start=start, key=keys[index] if keys is not None else None))
        run = _MapRun(graph_step, tuple(item.start.key for item in items), keys)
        self.maps[graph_step.id] = run
        # A fresh map for this step supersedes any cached problems of a previous run of it.
        self._map_problems_cache.pop(graph_step.id, None)
        if items:
            step.begin_map(_MapBatch(placement=self._qualify(graph_step.name), items=tuple(items)))
        else:
            self._begin_collect(run, step)

    def _continue_map(self, run: _MapRun, step: _Step) -> bool:
        """Dispatch the collector of a map once every item finished successfully."""
        if not run.settled(self.done) or self._map_problems(run):
            return False
        self._begin_collect(run, step)
        return True

    def _begin_collect(self, run: _MapRun, step: _Step) -> None:
        """Dispatch the collector creating the result container from every item output."""
        graph_step = run.step
        collected = run.collected(self.done)
        key = (*self.scope, (graph_step.id, len(run.items)))
        label = self._qualify(self._map_label(graph_step, 'collect'))
        self._claim_call_label(label, key, graph_step)
        self.instances[graph_step.id] = key
        step.begin(key, label, graph_step, collected)

    def _evaluate_expression(self, step: ExprStep, inputs: dict[str, t.Any]) -> None:
        """Evaluate an expression without dispatching a process or storing an output node."""
        self._pass_result(step, evaluate_expression(step.expression, inputs), f'expression step `{step.name}`')

    def _call_helper(self, step: HelperCall, inputs: dict[str, t.Any]) -> None:
        """Call a helper function without dispatching a process or storing an output node.

        The task ports of the function prepare its inputs, as for a function task.
        """
        process_class = step.spec.process_class
        assert issubclass(process_class, TaskProcess)
        result: object = process_class.call_function(inputs)
        if kind := _helper_node_type(result, set()):
            msg: str = (
                f'helper `{step.name}` returned a `Data` node (`{kind.__name__}`), possibly nested in a collection; '
                'return only plain Python values, or drop `helper=True` to store the result as a task output.'
            )
            raise GraphRuntimeError(msg)
        try:
            _ = cloudpickle.dumps(result)
        except Exception as exception:
            msg = (
                f'helper `{step.name}` returned `{type(result).__name__}`, which cannot be checkpointed; '
                'return only checkpoint-serializable plain Python values, or drop `helper=True` to store the '
                'result as a task output.'
            )
            raise GraphRuntimeError(msg) from exception
        self._pass_result(step, result, f'helper `{step.name}`')
        LOGGER.debug('evaluated helper `%s`', self._qualify(step.name))

    def _pass_result(self, step: ExprStep | HelperCall, result: object, label: str) -> None:
        """Hold the plain result of a step evaluated without a process, as its declared runtime type."""
        result_type = step.output_type.select('result')
        assert isinstance(result_type, LeafType)
        types = result_type.types
        value = _runtime_value(types, result)
        if types is not None and not isinstance(value, types):
            expected = ', '.join(kind.__name__ for kind in types)
            msg = f'{label} expected {expected}, got {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        self.passed[step.id] = {'result': value}

    def _try_begin_branch(self, graph_step: BranchControl, done: Set[StepId]) -> bool:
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
        self._enter_body(graph_step, taken, self._bindings_for(graph_step, ports=ports))
        return True

    def _begin_loop(self, graph_step: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Start iterating a loop, or pass through never-entered initial state."""
        if graph_step.condition_port not in inputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(inputs[graph_step.condition_port]):
            self._pass_initial_state(graph_step, inputs)
            return
        self.iterations[graph_step.id] = 0
        self._begin_iteration(graph_step, inputs)

    def _pass_initial_state(self, graph_step: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Complete a never-entered loop with its initial state, like Python would."""
        self.passed[graph_step.id] = {name: inputs[name] for name in graph_step.body.outputs if name in inputs}

    def _continue_loop(self, graph_step: LoopControl, outputs: dict[str, t.Any]) -> None:
        """Enter the next iteration with the carried state, or complete the loop with it."""
        if graph_step.condition_port not in outputs:
            msg = f'loop `{graph_step.name}` is missing its condition port `{graph_step.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[graph_step.condition_port]):
            self.passed[graph_step.id] = outputs
            return
        if self.iterations[graph_step.id] >= graph_step.max_iterations:
            msg = (
                f'loop `{graph_step.name}` exceeded {graph_step.max_iterations} iterations; '
                'check that its condition terminates.'
            )
            raise GraphMaxIterationsError(msg)
        carried = {name: _absent_as_none(tree, outputs.get(name)) for name, tree in graph_step.body.outputs.items()}
        self._begin_iteration(graph_step, {**self._bindings_for(graph_step), **carried})

    def _begin_iteration(self, graph_step: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Enter the next numbered loop iteration as a body run."""
        self.iterations[graph_step.id] += 1
        self._enter_body(graph_step, graph_step.body, inputs)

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
        if isinstance(step, TaskCall) and step.catch:
            values = self._caught_outputs(step, node)
        else:
            outputs = node.outputs
            values = {key: outputs[key] for key, _ in step.output_type.fields if key in outputs}
        return _at_or_default(values, path, default=default)

    def _caught_outputs(self, step: TaskCall, node: Node) -> dict[str, t.Any]:
        """Project the child outputs onto one arm of the catch pair."""
        outputs = node.outputs
        if self._is_mapped_failure(step.id):
            return {'error': outputs['error'] if 'error' in outputs else _error_member(step, node)}
        success = {key: outputs[key] for key, _ in step.success_declaration.fields if key in outputs}
        value = _at_or_default(success, step.success_port, default=UNSPECIFIED)
        return {} if value is UNSPECIFIED else {'value': value}

    def _produced_by(self, name: StepId) -> Node:
        """Return the node produced by one step."""
        return load_node(self.done[self.instances[name]])
