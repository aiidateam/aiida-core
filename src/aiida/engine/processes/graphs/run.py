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
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from aiida.common.exceptions import GraphMaxIterationsError, GraphRuntimeError, GraphValidationError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCode
from aiida.engine.processes.generic.ports import UNSPECIFIED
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
from aiida.engine.processes.graphs.tasks import TaskProcess
from aiida.engine.processes.port_model import _namespace_value
from aiida.engine.processes.ports import PortNamespace, _runtime_value, checkpoint_leaves
from aiida.orm import Data, EnumData, Node, ProcessNode, from_aiida_type, load_node, to_aiida_type
from aiida.orm.nodes.data.bool import Bool

__all__ = ('GraphRun',)

_STATE_VERSION = '0.2'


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


def _regroup_carried_outputs(body_outputs: dict[str, OutputTree], resolved: dict[str, t.Any]) -> dict[str, t.Any]:
    """Rebuild carried loop state with explicit `None` for absent optional leaves.

    Scope outputs omit absent leaves; merging them over the loop inputs would
    keep the stale initial value. Walking the static output tree reintroduces
    each absent leaf as `None`, which input filling resolves per port to
    absent, a default, or a nullable value.
    """
    carried: dict[str, t.Any] = {}
    for name, tree in body_outputs.items():
        if isinstance(tree, dict):
            sub = resolved.get(name)
            carried[name] = _regroup_carried_tree(tree, sub if isinstance(sub, dict) else {})
        else:
            carried[name] = resolved.get(name)
    return carried


def _regroup_carried_tree(tree: dict[str, OutputTree], resolved: dict[str, t.Any]) -> dict[str, t.Any]:
    """Rebuild one nested carried output, marking omitted leaves as `None`."""
    regrouped: dict[str, t.Any] = {}
    for name, child in tree.items():
        if isinstance(child, dict):
            sub = resolved.get(name)
            regrouped[name] = _regroup_carried_tree(child, sub if isinstance(sub, dict) else {})
        else:
            regrouped[name] = resolved.get(name)
    return regrouped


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
    step: GraphStep
    inputs: dict[str, t.Any]


def _drops_none(step: GraphStep, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    contracts = _input_ports_at(step, path) if isinstance(step, ProcessCall) else input_declarations_at(step, path)
    return bool(contracts) and all(_drops_none_value(contract) for contract in contracts)


@dataclass
class _Step:
    """The dispatches decided by one scheduling step."""

    starts: list[_Start] = field(default_factory=list)
    checkpoint: bool = False

    def begin(
        self,
        instance: str,
        step: GraphStep,
        inputs: dict[str, t.Any],
    ) -> None:
        """Record one graph step instance to dispatch."""
        self.starts.append(_Start(instance=instance, step=step, inputs=inputs))


_ROOT_SCOPE = 'root'


class _ScopeState(t.TypedDict, total=False):
    """The checkpointable scheduling progress of one logical execution scope.

    The root scope schedules the stored graph; a nested graph or branch side
    schedules its template in a child scope of the same process. Loop
    iterations run as numbered child scopes, so every task dispatches with a
    hierarchical label under one process.
    """

    parent: str | None
    placement: StepId | None
    kind: str
    selector: str
    prefix: str
    given: dict[str, t.Any]
    instances: dict[StepId, list[str]]
    frames: dict[StepId, list[str]]
    passed: dict[StepId, dict[str, t.Any]]


class _StoredScopeState(t.TypedDict, total=False):
    """One scope's scheduling progress as stored in a checkpoint, with step IDs as strings."""

    parent: str | None
    placement: StepId | None
    kind: str
    selector: str
    prefix: str
    given: dict[str, t.Any]
    instances: dict[str, list[str]]
    frames: dict[str, list[str]]
    passed: dict[str, dict[str, t.Any]]


class _GraphRunState(t.TypedDict, total=False):
    """The checkpointable scheduling progress of a graph run."""

    version: str
    scopes: dict[str, _StoredScopeState]
    dispatched: dict[str, int]
    done: dict[str, int]


def _new_scope_state(
    *,
    parent: str | None,
    placement: StepId | None,
    kind: str,
    selector: str,
    prefix: str,
    given: dict[str, t.Any] | None = None,
) -> _ScopeState:
    """Return a fresh scope record with empty scheduling progress."""
    state: _ScopeState = {
        'parent': parent,
        'placement': placement,
        'kind': kind,
        'selector': selector,
        'prefix': prefix,
        'instances': {},
        'frames': {},
        'passed': {},
    }
    if given is not None:
        state['given'] = given
    return state


def _decode_step_id(template: GraphIR, key: str) -> StepId:
    """Return the step a checkpoint key names, failing loudly on stale references."""
    try:
        return template.step(StepId(int(key))).id
    except (KeyError, ValueError) as exception:
        msg = f'graph run checkpoint refers to unknown step `{key}`.'
        raise GraphRuntimeError(msg) from exception


@dataclass
class GraphRun:
    """How far a graph has progressed; dispatch itself belongs to GraphProcess."""

    graph: GraphIR
    given: dict[str, t.Any] = field(default_factory=dict)
    scopes: dict[str, _ScopeState] = field(default_factory=dict)
    dispatched: dict[str, int] = field(default_factory=dict)
    done: dict[str, int] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)
    _memo_outputs: dict[str, dict[str, t.Any]] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Ensure the root scope exists; its inputs live on the run, like the stored graph inputs."""
        if _ROOT_SCOPE not in self.scopes:
            self.scopes[_ROOT_SCOPE] = _new_scope_state(
                parent=None, placement=None, kind='root', selector='', prefix=''
            )
        else:
            self.scopes[_ROOT_SCOPE].setdefault('instances', {})
            self.scopes[_ROOT_SCOPE].setdefault('frames', {})
            self.scopes[_ROOT_SCOPE].setdefault('passed', {})

    @property
    def instances(self) -> dict[StepId, list[str]]:
        """Return the task runs dispatched in the root scope, keyed by step."""
        return self.scopes[_ROOT_SCOPE]['instances']

    @property
    def passed(self) -> dict[StepId, dict[str, t.Any]]:
        """Return the settled loop state of the root scope, keyed by step."""
        return self.scopes[_ROOT_SCOPE]['passed']

    @property
    def pending(self) -> dict[str, int]:
        """Return the dispatched task runs that have not completed yet."""
        return {label: pk for label, pk in self.dispatched.items() if label not in self.done}

    def _template_of(self, scope_key: str) -> GraphIR:
        """Return the static template one scope executes, resolved through its lineage.

        Templates are not checkpointed: every nested body is reachable from the stored root
        graph through the recorded placement lineage, so restores rebuild the same objects.
        """
        if scope_key == _ROOT_SCOPE:
            return self.graph
        scope = self.scopes[scope_key]
        parent_template = self._template_of(t.cast(str, scope['parent']))
        task = parent_template.step(t.cast(StepId, scope['placement']))
        if isinstance(task, GraphCall):
            return task.body
        if isinstance(task, BranchControl):
            return task.body if scope['selector'] == 'taken' else task.otherwise
        if isinstance(task, LoopControl):
            return task.body
        msg = f'scope `{scope_key}` descends from step `{task.name}`, which holds no nested graph.'
        raise GraphRuntimeError(msg)

    def _scope_given(self, scope_key: str) -> dict[str, t.Any]:
        """Return the input values one scope was entered with."""
        if scope_key == _ROOT_SCOPE:
            return self.given
        return self.scopes[scope_key].get('given', {})

    def _is_finished_ok(self, pk: int) -> bool:
        """Return whether a finished node succeeded, caching the answer per node."""
        if pk not in self._ok:
            self._ok[pk] = load_node(pk).is_finished_ok
        return self._ok[pk]

    def _invalidate(self) -> None:
        """Drop memoized scope outputs after scope progress changes."""
        self._memo_outputs = {}

    def _locate(self, label: str) -> tuple[str, StepId]:
        """Return the scope and placement that claimed one task label."""
        for scope_key, scope in self.scopes.items():
            for placement, labels in scope.get('instances', {}).items():
                if label in labels:
                    return scope_key, placement
        msg = f'unknown task label `{label}`.'
        raise GraphRuntimeError(msg)

    def _used_labels(self) -> set[str]:
        """Return every task label claimed so far, across all scopes."""
        used = set(self.dispatched) | set(self.done)
        for scope in self.scopes.values():
            used.update(scope.get('prefix', ''))
            for labels in scope.get('instances', {}).values():
                used.update(labels)
        return used

    def _claim(self, base: str) -> str:
        """Return a task label unused anywhere in the run, suffixing only on collision.

        Scope prefixes already separate ordinary placements; the suffix only guards
        pathological placement names containing the `__` scope separator.
        """
        used = self._used_labels()
        candidate = base
        count = 2
        while candidate in used:
            candidate = f'{base}_{count}'
            count += 1
        return candidate

    def _progress(self, starts: int) -> tuple[int, int, int, int, int]:
        """Return the scheduling progress one step round must advance."""
        scopes = list(self.scopes.values())
        return (
            starts,
            len(scopes),
            sum(len(labels) for scope in scopes for labels in scope.get('instances', {}).values()),
            sum(len(keys) for scope in scopes for keys in scope.get('frames', {}).values()),
            sum(len(scope.get('passed', {})) for scope in scopes),
        )

    def step(self) -> _Step:
        """Advance scheduling until synchronous control flow settles, then return dispatches."""
        result = _Step()
        # Scope outputs memoize for the call; scope progress invalidates them each round.
        self._invalidate()
        try:
            while True:
                self._invalidate()
                before = self._progress(len(result.starts))
                for scope_key in list(self.scopes):
                    template = self._template_of(scope_key)
                    for task in template.steps:
                        if isinstance(task, LoopControl) and task.id in self.scopes[scope_key].get('frames', {}):
                            self._continue_loop(scope_key, task)
                self._invalidate()
                for scope_key in list(self.scopes):
                    for step_id in self._ready(scope_key):
                        self._begin(scope_key, step_id, result)
                        if result.checkpoint:
                            return result
                if self._progress(len(result.starts)) == before:
                    break
            return result
        finally:
            self._invalidate()

    def _ready(self, scope_key: str) -> list[StepId]:
        """Return the undispatched placements of one scope whose predecessors all succeeded."""
        template = self._template_of(scope_key)
        scope = self.scopes[scope_key]
        begun = set(scope.get('instances', {})) | set(scope.get('frames', {})) | set(scope.get('passed', {}))
        succeeded = {step.id for step in template.steps if self._placement_ok(scope_key, step.id)}
        ready = []
        for step in template.steps:
            if step.id in begun:
                continue
            if isinstance(step, BranchControl):
                if self._branch_inputs_ready(scope_key, step, succeeded):
                    ready.append(step.id)
            elif template.predecessors(step.id) <= succeeded:
                ready.append(step.id)
        return ready

    def _taken_branch(self, scope_key: str, task: BranchControl) -> GraphIR:
        """Return the selected side of a branch, testing presence without truthiness coercion."""
        predicate = task.predicate
        if isinstance(predicate, Endpoint):
            condition = self._resolve_output_tree(scope_key, predicate)
        else:
            condition = predicate.value
        if task.condition_test == 'is_none':
            selected = condition is None
        elif task.condition_test == 'is_not_none':
            selected = condition is not None
        elif task.condition_test in ('is_member', 'is_not_member'):
            matched = _holds_member(task, condition)
            selected = matched if task.condition_test == 'is_member' else not matched
        else:
            selected = _holds(condition)
        return task.body if selected else task.otherwise

    def _branch_inputs_ready(self, scope_key: str, task: BranchControl, succeeded: set[StepId]) -> bool:
        """Return whether a branch can dispatch, waiting for the predicate and the chosen arm only."""
        template = self._template_of(scope_key)
        if not template.ordering_predecessors(task.id) <= succeeded:
            return False
        predicate = task.predicate
        if isinstance(predicate, Endpoint) and predicate.step is not None and predicate.step not in succeeded:
            return False
        taken = self._taken_branch(scope_key, task)
        ports = taken.input_names
        return not any(
            edge.source is not Source.GRAPH_INPUT and edge.source not in succeeded
            for edge in template.incoming(task.id, inputs=ports)
        )

    def _placement_ok(self, scope_key: str, name: StepId) -> bool:
        """Return whether one placement of one scope completed successfully."""
        scope = self.scopes[scope_key]
        task = self._template_of(scope_key).step(name)
        if name in scope.get('passed', {}):
            return True
        if isinstance(task, (GraphCall, BranchControl)):
            children = scope.get('frames', {}).get(name, [])
            return bool(children) and self._scope_ok(children[-1])
        if isinstance(task, LoopControl):
            if name in scope.get('passed', {}):
                return True
            children = scope.get('frames', {}).get(name, [])
            if not children or not self._scope_complete(children[-1]) or not self._scope_ok(children[-1]):
                return False
            return not self._loop_holds(scope_key, task)
        if isinstance(task, (ExprStep, CheckpointTask)):
            return task.id in scope.get('passed', {})
        if name not in scope.get('instances', {}):
            return False
        labels = scope['instances'][name]
        return all(label in self.done for label in labels) and all(
            self._run_ok(scope_key, name, label) for label in labels if label in self.done
        )

    def _scope_ok(self, scope_key: str) -> bool:
        """Return whether every placement of one scope completed successfully."""
        return all(self._placement_ok(scope_key, step.id) for step in self._template_of(scope_key).steps)

    def _loop_holds(self, scope_key: str, task: LoopControl) -> bool:
        """Return whether a loop with a finished last iteration runs again, naming a missing condition."""
        children = self.scopes[scope_key].get('frames', {}).get(task.id, [])
        outputs = self._scope_outputs(children[-1])
        if task.condition_port not in outputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        return _holds(outputs[task.condition_port])

    def _placement_complete(self, scope_key: str, name: StepId) -> bool:
        """Return whether a placement has nothing left to run, successfully or not."""
        scope = self.scopes[scope_key]
        task = self._template_of(scope_key).step(name)
        if name in scope.get('passed', {}):
            return True
        if isinstance(task, TaskCall):
            labels = scope.get('instances', {}).get(name, [])
            return bool(labels) and all(label in self.done for label in labels)
        if isinstance(task, (GraphCall, BranchControl)):
            children = scope.get('frames', {}).get(name, [])
            return len(children) == 1 and self._scope_complete(children[0])
        if isinstance(task, LoopControl):
            if name in scope.get('passed', {}):
                return True
            children = scope.get('frames', {}).get(name, [])
            if not children or not self._scope_complete(children[-1]):
                return False
            if not self._scope_ok(children[-1]):
                return True
            return not self._loop_holds(scope_key, task)
        if isinstance(task, (ExprStep, CheckpointTask)):
            return task.id in scope.get('passed', {})
        msg = f'unsupported step `{task.name}`.'
        raise GraphRuntimeError(msg)

    def _scope_complete(self, scope_key: str) -> bool:
        """Return whether a scope has nothing left to run, successfully or not."""
        scope = self.scopes[scope_key]
        begun = set(scope.get('instances', {})) | set(scope.get('frames', {})) | set(scope.get('passed', {}))
        return not self._ready(scope_key) and all(self._placement_complete(scope_key, name) for name in begun)

    def _run_ok(self, scope_key: str, name: StepId, label: str) -> bool:
        """Return whether one finished task run completed with successful outputs.

        A declared `Result` failure counts as completed: the error arm carries the
        declared outcome, so dependents still run and branch on it.
        """
        pk = self.done[label]
        node = load_node(pk)
        task = self._template_of(scope_key).step(name)
        if not isinstance(task, TaskCall):
            return node.is_finished_ok
        if node.is_finished_ok:
            missing, mistyped = self._placement_problems(scope_key, name, pk)
            return not missing and not mistyped
        if not self._has_result(scope_key, name, pk):
            return False
        missing, mistyped = self._placement_problems(scope_key, name, pk)
        return not missing and not mistyped

    def _has_result(self, scope_key: str, name: StepId, pk: int) -> bool:
        """Return whether a finished task run completed, counting declared failures as completed.

        Function tasks store the declared member on an `error` output. Process
        tasks cannot gain outputs, so their declaration matches the child exit
        status alone; the member is synthesized when the arm is read.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self._template_of(scope_key).step(name)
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

    def _is_mapped_failure(self, scope_key: str, name: StepId, label: str) -> bool:
        """Return whether one finished task run failed with a declared error mapping.

        The success arms of such a failure are absent by design, like the missing
        arm of a `Result` task, so they read as `None` downstream.
        """
        task = self._template_of(scope_key).step(name)
        if not isinstance(task, TaskCall) or not task.spec.exit_codes:
            return False
        pk = self.done[label]
        node = load_node(pk)
        return node.is_failed and self._has_result(scope_key, name, pk)

    def _placement_problems(self, scope_key: str, name: StepId, pk: int) -> tuple[list[str], list[str]]:
        """Return the missing and mistyped declared outputs of one finished task run."""
        task = self._template_of(scope_key).step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return ([], [])
        if self._is_mapped_failure(scope_key, name, self._label_of(scope_key, name, pk)):
            return ([], [])
        node = load_node(pk)
        return (
            _missing_declared_outputs(task.spec.declared_outputs, node),
            _mistyped_declared_outputs(task.spec.declared_outputs, node),
        )

    def _label_of(self, scope_key: str, name: StepId, pk: int) -> str:
        """Return the instance label that produced one node."""
        for label in self.scopes[scope_key].get('instances', {}).get(name, []):
            if self.done.get(label) == pk:
                return label
        msg = f'no recorded run of `{name}` produced node `{pk}`.'
        raise GraphRuntimeError(msg)

    def _instance_ok(self, scope_key: str, name: StepId, label: str) -> bool:
        """Return whether one task run finished with successful outputs."""
        if label not in self.done:
            return False
        task = self._template_of(scope_key).step(name)
        if isinstance(task, (GraphCall, BranchControl)):
            return self._scope_ok(self.scopes[scope_key]['frames'][name][-1])
        return self._run_ok(scope_key, name, label)

    @property
    def failed(self) -> list[str]:
        """Return the finished task runs with at least one unsuccessful output, in scope order."""
        failed: list[str] = []
        for scope_key, scope in self.scopes.items():
            template = self._template_of(scope_key)
            for step in template.steps:
                for label in scope.get('instances', {}).get(step.id, []):
                    if label in self.done and not self._instance_ok(scope_key, step.id, label):
                        failed.append(label)
        return failed

    def missing_outputs(self, label: str) -> list[str]:
        """Return the declared outputs the finished task run did not produce.

        A mapped failure carries its outcome on the `error` arm; its absent
        success arms are not missing outputs.
        """
        scope_key, name = self._locate(label)
        task = self._template_of(scope_key).step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        if self._is_mapped_failure(scope_key, name, label):
            return []
        return _missing_declared_outputs(task.spec.declared_outputs, load_node(self.done[label]))

    def mistyped_outputs(self, label: str) -> list[str]:
        """Return a message per declared output the finished task run produced with another type."""
        scope_key, name = self._locate(label)
        task = self._template_of(scope_key).step(name)
        if not isinstance(task, TaskCall) or not task.spec.declared_outputs.fields:
            return []
        return _mistyped_declared_outputs(task.spec.declared_outputs, load_node(self.done[label]))

    def started(self, instance: str, pk: int) -> None:
        """Record the node dispatched for one task run."""
        self.dispatched[instance] = pk
        self._invalidate()

    def completed(self, instance: str, pk: int) -> None:
        """Record the node produced by one task run."""
        self.done[instance] = pk
        self._invalidate()

    def outputs(self) -> dict[str, t.Any]:
        """Collect the graph outputs from passthrough inputs and task results."""
        return self._scope_outputs(_ROOT_SCOPE)

    def _scope_outputs(self, scope_key: str) -> dict[str, t.Any]:
        """Collect one scope's outputs from passthrough inputs and placement results."""
        if scope_key not in self._memo_outputs:
            self._memo_outputs[scope_key] = self._resolve_scope_outputs(scope_key)
        return self._memo_outputs[scope_key]

    def _resolve_scope_outputs(self, scope_key: str) -> dict[str, t.Any]:
        """Resolve one scope's outputs from passthrough inputs and placement results."""
        return self._resolve_output_tree(scope_key, self._template_of(scope_key).outputs)

    def _resolve_output_tree(self, scope_key: str, tree: OutputTree) -> t.Any:
        """Resolve one output leaf or nested mapping to its stored nodes.

        Leaves without a node stay out of the emitted outputs; a `None` value
        means the source was legitimately absent, never a stored node.
        """
        if isinstance(tree, dict):
            regrouped = {}
            for name, child in tree.items():
                resolved = self._resolve_output_tree(scope_key, child)
                if resolved is not None:
                    regrouped[name] = resolved
            return regrouped
        assert isinstance(tree, Endpoint)
        if tree.step is None:
            return _at_or_default(self._scope_given(scope_key), tree.port)
        if tree.step in self.scopes[scope_key].get('passed', {}):
            return _at_or_default(self.scopes[scope_key]['passed'][tree.step], tree.port)
        return self._placement_value(scope_key, tree.step, tree.port)

    def to_dict(self) -> _GraphRunState:
        """Return the checkpointable scheduling progress, without the graph or inputs."""
        return {
            'version': _STATE_VERSION,
            'scopes': {
                key: {
                    'parent': scope.get('parent'),
                    'placement': scope.get('placement'),
                    'kind': scope.get('kind', ''),
                    'selector': scope.get('selector', ''),
                    'prefix': scope.get('prefix', ''),
                    **({'given': scope['given']} if 'given' in scope else {}),
                    'instances': {str(step_id): list(labels) for step_id, labels in scope.get('instances', {}).items()},
                    'frames': {str(step_id): list(keys) for step_id, keys in scope.get('frames', {}).items()},
                    'passed': {str(step_id): dict(outputs) for step_id, outputs in scope.get('passed', {}).items()},
                }
                for key, scope in self.scopes.items()
            },
            'dispatched': dict(self.dispatched),
            'done': dict(self.done),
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
        saved_scopes = data.get('scopes', {})
        run = cls(
            graph=graph,
            given=given,
            scopes={
                key: _new_scope_state(
                    parent=saved.get('parent'),
                    placement=saved.get('placement'),
                    kind=saved.get('kind', ''),
                    selector=saved.get('selector', ''),
                    prefix=saved.get('prefix', ''),
                    given=dict(saved['given']) if 'given' in saved else None,
                )
                for key, saved in saved_scopes.items()
            },
            dispatched=dict(data.get('dispatched', {})),
            done=dict(data.get('done', {})),
        )
        for key, saved in saved_scopes.items():
            template = run._template_of(key)
            scope = run.scopes[key]
            scope['instances'] = {
                _decode_step_id(template, raw): list(labels) for raw, labels in saved.get('instances', {}).items()
            }
            scope['frames'] = {
                _decode_step_id(template, raw): list(keys) for raw, keys in saved.get('frames', {}).items()
            }
            scope['passed'] = {
                _decode_step_id(template, raw): dict(outputs) for raw, outputs in saved.get('passed', {}).items()
            }
        return run

    def _begin(self, scope_key: str, step_id: StepId, result: _Step) -> None:
        """Dispatch one ready placement of one scope."""
        scope = self.scopes[scope_key]
        task = self._template_of(scope_key).step(step_id)
        if isinstance(task, CheckpointTask):
            scope.setdefault('instances', {})[task.id] = [task.name]
            scope.setdefault('passed', {})[task.id] = {}
            result.checkpoint = True
            return
        if isinstance(task, BranchControl):
            self._begin_branch(scope_key, task)
            return
        inputs = self._bindings_for(scope_key, task)
        if isinstance(task, GraphCall):
            if task.body.helper:
                self._evaluate_helper(scope_key, task, inputs)
            else:
                self._begin_subgraph(scope_key, task, inputs)
        elif isinstance(task, LoopControl):
            self._begin_loop(scope_key, task, inputs)
        elif isinstance(task, ExprStep):
            self._evaluate_expression(scope_key, task, inputs)
        elif isinstance(task, TaskCall) and task.spec.helper:
            self._evaluate_helper(scope_key, task, inputs)
        else:
            label = self._claim(scope['prefix'] + task.name)
            scope.setdefault('instances', {}).setdefault(task.id, []).append(label)
            result.begin(label, task, inputs)
        self._invalidate()

    def _evaluate_expression(self, scope_key: str, task: ExprStep, inputs: dict[str, t.Any]) -> None:
        """Evaluate inline without dispatching a process or storing an output node."""
        result_type = task.output_type.select('result')
        assert isinstance(result_type, LeafType)
        types = result_type.types
        value = _runtime_value(types, evaluate_expression(task.expression, inputs))
        if types is not None and not isinstance(value, types):
            expected = ', '.join(kind.__name__ for kind in types)
            msg = f'expression step `{task.name}` expected {expected}, got {type(value).__name__}.'
            raise GraphRuntimeError(msg)
        scope = self.scopes[scope_key]
        scope.setdefault('instances', {})[task.id] = []
        scope.setdefault('passed', {})[task.id] = {'result': value}
        self._invalidate()

    def _evaluate_helper(self, scope_key: str, task: TaskCall | GraphCall, inputs: dict[str, t.Any]) -> None:
        """Evaluate without a child process, holding results only in parent scheduling state."""
        if isinstance(task, TaskCall):
            ports = task.spec.inputs
            given = _prepare_graph_inputs(ports, inputs, task.name)
            arguments = ports.prepare(given).runtime
            assert isinstance(arguments, Mapping)
            if error := ports.validate(arguments):
                raise GraphValidationError(error)
            process_class = t.cast(type[TaskProcess], task.spec.process_class)
            result = process_class._func(**dict(arguments))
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
            nested = GraphRun(graph=task.body, given=dict(runtime))
            if nested.step().starts:
                msg = f'helper graph `{task.name}` attempted to dispatch a child process.'
                raise GraphRuntimeError(msg)
            outputs = nested.outputs()
        if isinstance(task, TaskCall) and not task.spec.checkpoint_only:
            ports = task.output_ports()
            outputs = {name: _durable_helper_output(ports[name], value) for name, value in outputs.items()}
        if error := task.output_ports().validate(outputs):
            raise GraphValidationError(error)
        if isinstance(task, TaskCall) and not task.spec.checkpoint_only:
            for value in outputs.values():
                _store_helper_output(value)
        scope = self.scopes[scope_key]
        scope.setdefault('instances', {})[task.id] = [task.name]
        scope.setdefault('passed', {})[task.id] = outputs
        self._invalidate()

    def _begin_subgraph(
        self,
        scope_key: str,
        task: GraphCall,
        inputs: dict[str, t.Any],
    ) -> None:
        """Enter one nested graph as a child scope; its tasks dispatch like any scope."""
        scope = self.scopes[scope_key]
        raw = {key: value for key, value in inputs.items() if key in task.body.input_names}
        child_key = self._claim(f'{scope_key}/{task.name}')
        scope.setdefault('frames', {}).setdefault(task.id, []).append(child_key)
        self.scopes[child_key] = _new_scope_state(
            parent=scope_key,
            placement=task.id,
            kind='subgraph',
            selector='',
            prefix=f'{scope["prefix"]}{task.name}__',
            given=_prepare_graph_inputs(task.body.build_input_namespace(), raw, task.body.identifier),
        )
        self._invalidate()

    def _begin_branch(self, scope_key: str, task: BranchControl) -> None:
        """Enter the taken side of a branch as a child scope, testing presence without coercion."""
        taken = self._taken_branch(scope_key, task)
        inputs = self._bindings_for(scope_key, task, ports=taken.input_names)
        scope = self.scopes[scope_key]
        child_key = self._claim(f'{scope_key}/{task.name}')
        scope.setdefault('frames', {}).setdefault(task.id, []).append(child_key)
        self.scopes[child_key] = _new_scope_state(
            parent=scope_key,
            placement=task.id,
            kind='branch',
            selector='taken' if taken is task.body else 'otherwise',
            prefix=f'{scope["prefix"]}{task.name}__',
            # Each side may consume a different subset of the enclosing inputs.
            given=_prepare_graph_inputs(
                taken.build_input_namespace(),
                {key: value for key, value in inputs.items() if key in taken.input_names},
                taken.identifier,
            ),
        )
        self._invalidate()

    def _begin_loop(
        self,
        scope_key: str,
        task: LoopControl,
        inputs: dict[str, t.Any],
    ) -> None:
        """Start iterating a loop, or settle a never-entered loop with its initial state."""
        if task.condition_port not in inputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(inputs[task.condition_port]):
            self._pass_initial_state(scope_key, task, inputs)
            return
        self._begin_iteration(scope_key, task, inputs)

    def _pass_initial_state(self, scope_key: str, task: LoopControl, inputs: dict[str, t.Any]) -> None:
        """Complete a never-entered loop with its initial state, like Python would."""
        raw = {name: value for name, value in inputs.items() if name in task.body.input_names}
        filled = _prepare_graph_inputs(task.body.build_input_namespace(), raw, task.body.identifier)
        self.scopes[scope_key].setdefault('passed', {})[task.id] = {
            name: filled[name] for name in task.body.outputs if name in filled
        }
        self._invalidate()

    def _continue_loop(self, scope_key: str, task: LoopControl) -> None:
        """Dispatch the next iteration once the previous scope finished successfully."""
        children = self.scopes[scope_key].get('frames', {}).get(task.id, [])
        if not children or not self._scope_complete(children[-1]) or not self._scope_ok(children[-1]):
            return
        outputs = self._scope_outputs(children[-1])
        if task.condition_port not in outputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[task.condition_port]):
            return
        if len(children) >= task.max_iterations:
            msg = f'loop `{task.name}` exceeded {task.max_iterations} iterations; check that its condition terminates.'
            raise GraphMaxIterationsError(msg)
        # A finished scope omits absent leaves; reintroduce them as `None` so the
        # next iteration cannot read stale state from before the loop.
        carried = _regroup_carried_outputs(task.body.outputs, outputs)
        inputs = self._bindings_for(scope_key, task)
        self._begin_iteration(scope_key, task, {**inputs, **outputs, **carried})

    def _begin_iteration(
        self,
        scope_key: str,
        task: LoopControl,
        inputs: dict[str, t.Any],
    ) -> None:
        """Enter one numbered loop iteration as a child scope; its tasks dispatch like any scope."""
        scope = self.scopes[scope_key]
        children = scope.setdefault('frames', {}).setdefault(task.id, [])
        index = len(children)
        raw = {name: value for name, value in inputs.items() if name in task.body.input_names}
        child_key = f'{scope_key}/{task.name}#{index}'
        children.append(child_key)
        self.scopes[child_key] = _new_scope_state(
            parent=scope_key,
            placement=task.id,
            kind='loop',
            selector=f'iter:{index}',
            prefix=f'{scope["prefix"]}{task.name}_iteration_{index}__',
            given=_prepare_graph_inputs(task.body.build_input_namespace(), raw, task.body.identifier),
        )
        self._invalidate()

    def _bindings_for(
        self, scope_key: str, task: GraphStep, *, ports: Collection[str] | None = None
    ) -> dict[str, t.Any]:
        """Wire values into the declared task inputs."""

        # Namespace dictionaries are mutable during wiring; never mutate the saved declaration.
        def copy(value: t.Any) -> t.Any:
            return {name: copy(item) for name, item in value.items()} if isinstance(value, dict) else value

        template = self._template_of(scope_key)
        inputs = {name: copy(value) for name, value in task.inputs.items() if ports is None or name in ports}
        for edge in template.incoming(task.id, inputs=ports):
            source, target = edge.source_port, edge.target_port
            if edge.source is not Source.GRAPH_INPUT:
                default = UNSPECIFIED if isinstance(task, ExprStep) else None
                if edge.source in self.scopes[scope_key].get('passed', {}):
                    value = _at_or_default(self.scopes[scope_key]['passed'][edge.source], source, default=default)
                else:
                    value = self._placement_value(scope_key, edge.source, source, default=default)
            else:
                value = _at_or_default(self._scope_given(scope_key), source, default=UNSPECIFIED)
            if value is UNSPECIFIED or (value is None and _drops_none(task, target)):
                continue
            if isinstance(task, ExprStep) and isinstance(leaf := value_type_at(task.input_type, target), LeafType):
                # Graph inputs retain stored nodes for provenance; expressions read the declared runtime type.
                value = _runtime_value(leaf.types, value)
            _place(inputs, target, value)
        return inputs

    def _placement_value(self, scope_key: str, name: StepId, path: str, *, default: object = None) -> t.Any:
        """Return the value one placement produced at a path, or the fallback for an omitted output.

        An empty path names the whole declared outputs namespace, resolved to
        a plain mapping so region inputs receive values instead of a link
        manager. Undeclared outputs of a dynamic namespace stay behind, since
        validation checked the edge against the declared ports only. Process
        tasks declare no error output, so a mapped failure synthesizes its
        member from the child exit status. Absent success arms read as `None`,
        like the missing arm of a `Result` task.
        """
        scope = self.scopes[scope_key]
        task = self._template_of(scope_key).step(name)
        if name in scope.get('passed', {}):
            return _at_or_default(scope['passed'][name], path, default=default)
        if isinstance(task, (GraphCall, BranchControl, LoopControl)):
            return _at_or_default(self._scope_outputs(scope['frames'][name][-1]), path, default=default)
        node = load_node(self.done[scope['instances'][name][-1]])
        values = _child_outputs(task, node)
        if (
            isinstance(task, TaskCall)
            and 'error' not in values
            and self._is_mapped_failure(scope_key, name, scope['instances'][name][-1])
        ):
            values['error'] = _error_member(task, node)
        return _at_or_default(values, path, default=default)
