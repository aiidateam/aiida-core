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

from aiida.common.exceptions import GraphMaxIterationsError, GraphRuntimeError
from aiida.common.links import LinkType
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCode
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
    ExpressionTask,
    GraphIR,
    GraphTask,
    LoopControl,
    MapControl,
    OutputTree,
    ProcessTask,
    SubgraphTask,
    _input_ports_at,
    _require_version,
)
from aiida.engine.processes.graphs.shapes import LeafShape, NamespaceShape
from aiida.engine.processes.ports import PORT_NAMESPACE_SEPARATOR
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


def _missing_declared_outputs(declared: NamespaceShape, node: Node) -> list[str]:
    """Return the declared dynamic outputs a finished task did not produce.

    The process spec leaves these outputs dynamic, so the process itself never enforces them.
    """
    produced = set(node.base.links.get_outgoing(include_container_members=False).all_link_labels())
    return [name for name, _ in declared.fields if name not in produced]


def _mistyped_declared_outputs(declared: NamespaceShape, node: Node) -> list[str]:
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
        if value is None or not isinstance(shape, LeafShape) or not shape.types or isinstance(value, shape.types):
            continue
        expected: str = ', '.join(kind.__name__ for kind in shape.types)
        messages.append(f'returned `{type(value).__name__}` for port `{name}`, expected `{expected}`')
    return messages


def _returned(node: Node) -> dict[str, t.Any]:
    """Read the returned outputs of one loop iteration."""
    return {entry.link_label: entry.node for entry in node.base.links.get_outgoing(link_type=LinkType.RETURN).all()}


def _regroup_returned_outputs(body: GraphIR, returned: dict[str, t.Any]) -> dict[str, t.Any]:
    """Regroup nested loop outputs from their flat iteration link labels.

    A finished iteration stores nested outputs under separator-joined
    labels (`pair__sum`), but the next iteration wires whole namespaces.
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


def _at_or_none(container: t.Any, path: str) -> t.Any:
    """Read a value inside a namespace, or `None` where an optional source left it absent.

    Input filling, loop entry, and output validation reject a missing
    required value earlier, so a missing key marks an absent optional one.
    """
    try:
        return _at(container, path)
    except KeyError:
        return None


def _holds_member(task: BranchControl, condition: t.Any) -> bool:
    """Return whether a condition is the member a branch test names."""
    assert task.condition_member is not None
    identifier, name = task.condition_member
    expected = get_object_loader().load_object(identifier).__members__[name]
    actual = from_aiida_type(condition) if isinstance(condition, EnumData) else condition
    return actual is expected


def _error_member(task: ProcessTask | SubgraphTask, node: Node) -> t.Any:
    """Return the declared member matching a failed task or captured subgraph exit status."""
    identifiers = task.spec.error_enums if isinstance(task, ProcessTask) else task.body.error_enums
    for identifier in identifiers:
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
    task: GraphTask
    inputs: dict[str, t.Any]
    body: GraphIR | None = None
    mutability: dict[str, BindingMutability] | None = None


def _drops_none(task: GraphTask, path: str) -> bool:
    """Return whether a `None` value leaves an input unwired instead of failing validation."""
    ports = _input_ports_at(task, path)
    return bool(ports) and all(_drops_none_value(port) for port in ports)


@dataclass
class _Step:
    """The dispatches decided by one scheduling step."""

    starts: list[_Start] = field(default_factory=list)

    def begin(
        self,
        instance: str,
        task: GraphTask,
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
    return_failures: dict[str, list[str]]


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
    return_failures: dict[str, tuple[str, str]] = field(default_factory=dict)
    _ok: dict[int, bool] = field(default_factory=dict, repr=False, compare=False)

    @property
    def pending(self) -> dict[str, int]:
        """Return the dispatched instances that have not completed yet."""
        return {instance: pk for instance, pk in self.dispatched.items() if instance not in self.done}

    def _collect_instance(self, name: str) -> str:
        """Return the aggregator instance collecting one map's item outputs.

        Ordinary placements claim `name`, `name_2`, and any explicit function name, so the
        defaults `name_{index}` and `name_collect` can collide with them (e.g. a task
        function literally named `map_increment_0` or `map_increment_collect`). Suffix with
        `_map` until the label leaves every placement name free. The result depends only on
        the static `task_names`, so checkpoints rebuild the same labels."""
        taken = set(self.graph.task_names)
        candidate = f'{name}_collect'
        while candidate in taken:
            candidate = f'{candidate}_map'
        return candidate

    def _item_instance(self, name: str, index: int) -> str:
        """Return one map item instance, avoiding placement names and every map collector."""
        taken = set(self.graph.task_names)
        collects = {self._collect_instance(task.name) for task in self.graph.tasks if isinstance(task, MapControl)}
        candidate = f'{name}_{index}'
        while candidate in taken or candidate in collects:
            candidate = f'{candidate}_map'
        return candidate

    def _map_items(self, name: str) -> list[str]:
        """Return the item instances of one map, excluding its collector."""
        collect = self._collect_instance(name)
        return [instance for instance in self.instances.get(name, []) if instance != collect]

    @property
    def finished(self) -> set[str]:
        """Return the tasks whose instances all completed or passed state through."""
        done: set[str] = set()
        for name, runs in self.instances.items():
            if name in self.return_failures:
                done.add(name)
                continue
            if isinstance(self.graph.task(name), MapControl):
                # Maps finish when their collector created the result container, or as failed
                # once every item completed with at least one failure (no collector ever runs).
                # Declared-output problems fail the same way: every item finished but the
                # collector never runs, so the map is finished-failed.
                collect = self._collect_instance(name)
                items = [instance for instance in runs if instance != collect]
                if collect in self.done or (
                    items
                    and all(instance in self.done for instance in items)
                    and (
                        any(not self._is_finished_ok(self.done[instance]) for instance in items)
                        or self.missing_outputs(name)
                        or self.mistyped_outputs(name)
                    )
                ):
                    done.add(name)
            elif name in self.passed or all(instance in self.done for instance in runs):
                done.add(name)
        return done

    def _is_finished_ok(self, pk: int) -> bool:
        """Return whether a finished node succeeded, caching the answer per node."""
        if pk not in self._ok:
            self._ok[pk] = load_node(pk).is_finished_ok
        return self._ok[pk]

    @property
    def succeeded(self) -> set[str]:
        """Return the finished tasks whose outputs all finished successfully."""
        ok: set[str] = set()
        for name in self.finished:
            if name in self.return_failures:
                continue
            if name in self.passed:
                ok.add(name)
                continue
            if isinstance(self.graph.task(name), MapControl):
                collect = self._collect_instance(name)
                items = [instance for instance in self.instances[name] if instance != collect]
                if (
                    collect in self.done
                    and all(self._is_finished_ok(self.done[instance]) for instance in (*items, collect))
                    and not self.missing_outputs(name)
                    and not self.mistyped_outputs(name)
                ):
                    ok.add(name)
                continue
            if all(self._has_result(name, self.done[instance]) for instance in self.instances[name]) and not (
                self.missing_outputs(name) or self.mistyped_outputs(name)
            ):
                ok.add(name)
        return ok

    def failed_map_items(self, name: str) -> list[str]:
        """Return the item instances of a map that did not finish successfully."""
        collect = self._collect_instance(name)
        return [
            instance
            for instance in self.instances.get(name, [])
            if instance != collect and instance in self.done and not self._is_finished_ok(self.done[instance])
        ]

    def _has_result(self, name: str, pk: int) -> bool:
        """Return whether a finished task completed, counting declared failures as completed.

        Function tasks store the declared member on an `error` output. Process
        tasks cannot gain outputs, so their declaration matches the child exit
        status alone; the member is synthesized when the arm is read. A captured
        subgraph matches its declared exit codes the same way.
        """
        node = load_node(pk)
        if node.is_finished_ok:
            return True
        task = self.graph.task(name)
        if isinstance(task, ProcessTask):
            codes, enums = task.spec.exit_codes, task.spec.error_enums
        elif isinstance(task, SubgraphTask) and task.capture_error:
            codes, enums = task.body.exit_codes, task.body.error_enums
        else:
            return False
        if not codes or not node.is_failed:
            return False
        if 'error' not in node.outputs:
            return bool(enums) and node.exit_status in {code.status for code in codes.values()}
        error = node.outputs['error']
        if not isinstance(error, EnumData):
            return False
        value: ExitCode = error.get_member().value
        return value in codes.values() and value.status == node.exit_status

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
        if isinstance(task, MapControl):
            if task.spec is None or not task.spec.declared_outputs.fields:
                return []
            declared = task.spec.declared_outputs
            missing: list[str] = []
            for instance in self._map_items(name):
                if instance not in self.done:
                    continue
                for port in _missing_declared_outputs(declared, load_node(self.done[instance])):
                    if port not in missing:
                        missing.append(port)
            return missing
        if not isinstance(task, ProcessTask) or not task.spec.declared_outputs.fields:
            return []
        if self._is_mapped_failure(name):
            return []
        return _missing_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    def mistyped_outputs(self, name: str) -> list[str]:
        """Return a message per declared output the latest instance of a finished task produced with another type."""
        task = self.graph.task(name)
        if isinstance(task, MapControl):
            if task.spec is None or not task.spec.declared_outputs.fields:
                return []
            declared = task.spec.declared_outputs
            messages: list[str] = []
            for instance in self._map_items(name):
                if instance not in self.done:
                    continue
                for message in _mistyped_declared_outputs(declared, load_node(self.done[instance])):
                    if message not in messages:
                        messages.append(message)
            return messages
        if not isinstance(task, ProcessTask) or not task.spec.declared_outputs.fields:
            return []
        return _mistyped_declared_outputs(task.spec.declared_outputs, self._produced_by(name))

    @property
    def failed(self) -> list[str]:
        """Return the finished tasks with at least one unsuccessful output, in graph order."""
        finished, succeeded = self.finished, self.succeeded
        return [name for name in self.graph.task_names if name in finished and name not in succeeded]

    def step(self) -> _Step:
        """Advance scheduling: continue loops and maps, then dispatch every ready task."""
        step = _Step()
        for task in self.graph.tasks:
            if isinstance(task, LoopControl) and task.name in self.instances:
                self._continue_loop(task, step)
            if isinstance(task, MapControl) and task.name in self.instances:
                self._continue_map(task, step)
        succeeded = self.succeeded
        while ready := self._ready(succeeded | self.passed.keys()):
            for name in ready:
                self._begin(name, step)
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
        if isinstance(task, MapControl):
            return True
        if isinstance(task, ProcessTask):
            return process_output_mutability(task)
        if isinstance(task, ExpressionTask):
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
            return _at_or_none(self.given, tree.port)
        if tree.task in self.passed:
            return _at_or_none(self.passed[tree.task], tree.port)
        return self._produced_value(tree.task, tree.port)

    def to_dict(self) -> _GraphRunState:
        """Return the checkpointable scheduling progress, without the graph or inputs."""
        return {
            'version': _STATE_VERSION,
            'instances': {name: list(runs) for name, runs in self.instances.items()},
            'dispatched': dict(self.dispatched),
            'done': dict(self.done),
            'passed': {name: dict(outputs) for name, outputs in self.passed.items()},
            'return_failures': {name: list(member) for name, member in self.return_failures.items()},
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
            return_failures={name: (member[0], member[1]) for name, member in data.get('return_failures', {}).items()},
        )

    def _begin(self, name: str, step: _Step) -> None:
        """Dispatch one ready task."""
        task = self.graph.task(name)
        inputs, mutability = self._bindings_for(task)
        if isinstance(task, BranchControl):
            self._begin_branch(task, inputs, mutability, step)
        elif isinstance(task, LoopControl):
            self._begin_loop(task, inputs, mutability, step)
        elif isinstance(task, MapControl):
            self._begin_map(task, inputs, mutability, step)
        elif isinstance(task, ExpressionTask):
            self._evaluate_expression(task, inputs)
        else:
            for ports in task.input_ports():
                check_write_permissions(ports, mutability, name, values=inputs)
            self.instances[name] = [name]
            step.begin(name, task, inputs, task.body if isinstance(task, SubgraphTask) else None)

    def _evaluate_expression(self, task: ExpressionTask, inputs: dict[str, t.Any]) -> None:
        """Evaluate a pure expression inline: no dispatch, no child process, no stored node."""
        self.instances[task.name] = [task.name]
        self.passed[task.name] = {'result': evaluate_expression(task.expression, inputs)}

    def _begin_branch(
        self, task: BranchControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Dispatch the taken side of a branch, testing presence without truthiness coercion.

        An early `return Err(...)` guard carries no body: the taken guard records the
        declared failure instead of dispatching, while a passed guard completes empty
        so the placements ordered after it can run.
        """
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
        self.instances[task.name] = [task.name]
        if task.return_error is not None:
            if selected:
                self.return_failures[task.name] = task.return_error
            else:
                self.passed[task.name] = {}
            return
        taken = task.body if selected else task.otherwise
        # Each side may consume a different subset of the enclosing inputs.
        step.begin(
            task.name,
            task,
            {key: value for key, value in inputs.items() if key in taken.inputs},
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
        outputs = _returned(last)
        if task.condition_port not in outputs:
            msg = f'loop `{task.name}` is missing its condition port `{task.condition_port}`.'
            raise GraphRuntimeError(msg)
        if not _holds(outputs[task.condition_port]):
            return
        if len(runs) >= task.max_iterations:
            msg = f'loop `{task.name}` exceeded {task.max_iterations} iterations; check that its condition terminates.'
            raise GraphMaxIterationsError(msg)
        # An iteration stores only the arms it produces; rebind every other body output
        # to `None` so the next iteration cannot read stale state from before the loop,
        # and regroup nested outputs from their flat iteration labels.
        carried = _regroup_returned_outputs(task.body, outputs)
        absent = {name: None for name in task.body.outputs if name not in outputs and name not in carried}
        inputs, mutability = self._bindings_for(task)
        updated = last.base.attributes.get(GraphNode.OUTPUT_MUTABILITY_KEY, False)
        mutability.update({name: select_mutability(updated, name) for name in task.body.outputs})
        self._begin_iteration(task, {**inputs, **absent, **outputs, **carried}, mutability, step)

    def _begin_iteration(
        self, task: LoopControl, inputs: dict[str, t.Any], mutability: dict[str, BindingMutability], step: _Step
    ) -> None:
        """Dispatch one numbered loop iteration over the loop body."""
        instance = f'{task.name}_iteration_{len(self.instances[task.name])}'
        self.instances[task.name].append(instance)
        step.begin(
            instance,
            task,
            {name: value for name, value in inputs.items() if name in task.body.inputs},
            task.body,
            mutability=mutability,
        )

    def _map_collection(self, task: MapControl, inputs: dict[str, t.Any]) -> t.Any:
        """Return the owned container one map iterates, failing loudly on anything else."""
        from aiida.orm.nodes.data.container import DataDict as _DataDict
        from aiida.orm.nodes.data.container import DataList as _DataList

        collection = inputs.get('collection')
        if not isinstance(collection, (_DataList, _DataDict)):
            msg = (
                f'map `{task.name}` iterates an owned container, but received '
                f'`{type(collection).__name__}`; pass a `DataList` or `DataDict` instead.'
            )
            raise GraphRuntimeError(msg)
        actual = 'list' if isinstance(collection, _DataList) else 'dict'
        if actual != task.container:
            msg = (
                f'map `{task.name}` was lowered for `{task.container}` collections but received `{actual}`; '
                'annotate the collection as the matching container instead.'
            )
            raise GraphRuntimeError(msg)
        return collection

    def _begin_map(
        self,
        task: MapControl,
        inputs: dict[str, t.Any],
        mutability: dict[str, BindingMutability],
        step: _Step,
    ) -> None:
        """Dispatch one child per element in a single step, collecting empty maps at once."""
        from aiida.orm.nodes.data.container import DataDict as _DataDict
        from aiida.orm.nodes.data.container import DataList as _DataList

        collection = self._map_collection(task, inputs)
        if isinstance(collection, _DataList):
            elements = list(collection)
        else:
            assert isinstance(collection, _DataDict)
            elements = [collection[key] for key in collection]
        item_input = task.mapped_inputs.fields[0][0]
        element_mutability = mutability.get('collection', True)
        self.instances[task.name] = []
        for index, element in enumerate(elements):
            instance = self._item_instance(task.name, index)
            # Belt-and-braces against cross-map runtime collisions; the static derivation
            # above already avoids every placement name and collector.
            while instance in self.dispatched or instance in self.instances[task.name]:
                instance = f'{instance}_map'
            self.instances[task.name].append(instance)
            item_inputs = {item_input: element}
            item_mutability: dict[str, BindingMutability] = {item_input: element_mutability}
            if task.spec is not None:
                step.begin(
                    instance,
                    ProcessTask(name=instance, inputs={}, spec=task.spec),
                    item_inputs,
                )
            else:
                assert task.body is not None
                step.begin(
                    instance,
                    SubgraphTask(name=instance, inputs={}, body=task.body),
                    item_inputs,
                    task.body,
                    mutability=item_mutability,
                )
        if not elements:
            self._begin_collect(task, inputs, step)

    def _begin_collect(self, task: MapControl, inputs: dict[str, t.Any], step: _Step) -> None:
        """Dispatch the collector creating the result container from every item output."""
        result_port = task.mapped_result_port
        collected: dict[str, t.Any] = {}
        runs = self.instances[task.name]
        collect = self._collect_instance(task.name)
        items = [instance for instance in runs if instance != collect]
        for index, instance in enumerate(items):
            collected[f'item_{index}'] = _at(load_node(self.done[instance]).outputs, result_port)
        if task.container == 'dict':
            keys = list(self._map_collection(task, inputs))
            if len(keys) != len(items):
                msg = f'map `{task.name}` collected {len(items)} outputs for {len(keys)} keys.'
                raise GraphRuntimeError(msg)
            collected['keys'] = keys
        self.instances[task.name].append(collect)
        step.begin(collect, task, collected)

    def _continue_map(self, task: MapControl, step: _Step) -> None:
        """Dispatch the collector once every item finished successfully."""
        collect = self._collect_instance(task.name)
        if collect in self.dispatched:
            return
        runs = [instance for instance in self.instances.get(task.name, []) if instance != collect]
        if any(instance not in self.done for instance in runs):
            return
        if any(not self._is_finished_ok(self.done[instance]) for instance in runs):
            # A failed item fails the map; the collector never runs.
            return
        if self.missing_outputs(task.name) or self.mistyped_outputs(task.name):
            # Declared-output problems fail the map like an unsuccessful item.
            return
        self._begin_collect(task, self._inputs_for(task), step)

    def _inputs_for(self, task: MapControl) -> dict[str, t.Any]:
        """Return the wired inputs of one map, without their permissions."""
        inputs, _ = self._bindings_for(task)
        return inputs

    def _bindings_for(self, task: GraphTask) -> tuple[dict[str, t.Any], dict[str, BindingMutability]]:
        """Wire values and their permissions into the declared task inputs."""

        # Namespace dictionaries are mutable during wiring; never mutate the saved declaration.
        def copy(value: t.Any) -> t.Any:
            return {name: copy(item) for name, item in value.items()} if isinstance(value, dict) else value

        inputs = copy(task.inputs)
        mutability: dict[str, BindingMutability] = {}
        for name, targets in self.graph.inputs.items():
            try:
                value = _at(self.given, name)
            except KeyError:
                continue
            for target, port in targets:
                if target == task.name:
                    if value is None and _drops_none(task, port):
                        # An explicit `None` on an optional input leaves the input unwired.
                        continue
                    _place(inputs, port, value)
                    set_binding_mutability(mutability, port, select_mutability(self.mutability, name))
        for edge in self.graph.dependencies:
            if edge.target == task.name and edge.carried_between is not None:
                source, target = edge.carried_between
                if edge.source in self.passed:
                    value = _at_or_none(self.passed[edge.source], source)
                else:
                    value = self._produced_value(edge.source, source)
                if value is None and _drops_none(task, target):
                    # An absent arm on an optional input means the input is unwired.
                    continue
                _place(inputs, target, value)
                set_binding_mutability(
                    mutability, target, select_mutability(self._step_output_mutability(edge.source), source)
                )
        return inputs, mutability

    def _produced_value(self, name: str, path: str) -> t.Any:
        """Return the value one task produced at a path, or `None` for an omitted output.

        An empty path names the whole declared outputs namespace, resolved to
        a plain mapping so region inputs receive values instead of a link
        manager. Undeclared outputs of a dynamic namespace stay behind, since
        validation checked the edge against the declared ports only. Process
        tasks declare no error output, so a mapped failure synthesizes its
        member from the child exit status. Absent success arms read as `None`,
        like the missing arm of a `Result` task.
        """
        node = self._produced_by(name)
        task = self.graph.task(name)
        if isinstance(task, SubgraphTask) and task.capture_error:
            return self._produced_captured_value(task, path)
        outputs = node.outputs
        values = {key: outputs[key] for key in task.output_ports() if key in outputs}
        if (
            'error' not in values
            and self._is_mapped_failure(name)
            and (isinstance(task, ProcessTask) or (isinstance(task, SubgraphTask) and task.capture_error))
        ):
            values['error'] = _error_member(task, node)
        return _at_or_none(values, path)

    def _produced_captured_value(self, task: SubgraphTask, path: str) -> t.Any:
        """Return one captured arm of a subgraph: the child outputs as `value`, the member as `error`.

        The child stores its own output names, so the `value` arm replays them
        from the child; the `error` arm synthesizes the declared member when the
        child failed with a declared status, and stays absent otherwise.
        """
        node = self._produced_by(task.name)
        head, _, rest = path.partition('.')
        if head == 'error':
            if rest or not node.is_failed:
                return None
            assert node.pk is not None
            return _error_member(task, node) if self._has_result(task.name, node.pk) else None
        if node.is_failed:
            return None
        child_port = task.body.result_port
        child_path = f'{child_port}.{rest}' if child_port and rest else child_port or rest
        child_outputs = {key: node.outputs[key] for key in task.body.build_output_namespace() if key in node.outputs}
        return _at_or_none(child_outputs, child_path)

    def _produced_by(self, name: str) -> Node:
        """Return the node produced by the latest instance of one task."""
        return load_node(self.done[self.instances[name][-1]])
