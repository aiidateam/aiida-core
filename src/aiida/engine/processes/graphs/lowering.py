###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Build a GraphIR from restricted graph source without executing graph bodies.

Each graph handle owns its captured source definition. Graph bodies are never executed.
"""

from __future__ import annotations

import ast
import builtins
import copy
import enum
import functools
import inspect
import textwrap
import typing as t
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from itertools import count, pairwise
from types import UnionType

from aiida.common.exceptions import (
    GraphError,
    GraphLanguageError,
    GraphTypeCheckError,
    GraphValidationError,
    InvalidOperation,
)
from aiida.common.links import validate_link_label
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.calcjobs import CalcJob
from aiida.engine.processes.exit_code import ExitCodeEnum
from aiida.engine.processes.graphs.expressions import (
    INT_PROPERTIES,
    Application,
    BinaryOperation,
    BinaryOperator,
    BooleanOperation,
    BooleanOperator,
    Comparison,
    ComparisonChain,
    ComparisonOperator,
    Comprehension,
    Conditional,
    FormatValue,
    Literal,
    MemberAccess,
    MemberCall,
    MemberReceiverType,
    NotOperation,
    Reference,
    Scalar,
    UnaryOperation,
    UnaryOperator,
    ValueExpr,
    bind_member_arguments,
    check_format_type,
    check_member_argument_types,
    comprehension_result,
    infer_arithmetic_type,
    infer_comparison_type,
    infer_conditional_type,
    infer_member_result,
    infer_not_type,
    infer_unary_type,
    member_receiver_type,
)
from aiida.engine.processes.graphs.inputs import _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Dependency,
    Endpoint,
    ExprStep,
    GraphCall,
    GraphIR,
    GraphStep,
    HelperCall,
    LoopControl,
    MapCall,
    MapContainer,
    OrderDependency,
    OutputTree,
    ProcessCall,
    Source,
    StepId,
    TaskCall,
    TaskIR,
    _callee_return,
)
from aiida.engine.processes.graphs.maps import parallel_map
from aiida.engine.processes.graphs.port_declarations import (
    Forward,
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    ValueType,
    declaration_at,
    declaration_for_annotation,
    input_field,
    input_guarantees_value,
    json_default,
    namespace_declaration_for,
    required_declaration,
    stored_declaration,
    value_type_of,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.python_operations import (
    IterationItemType,
    builtin_operation,
    iteration_item_type,
    operation_spec,
    projection_operation,
)
from aiida.engine.processes.graphs.runtime_config import copy_config
from aiida.engine.processes.graphs.tasks import (
    CalcJobTaskHandle,
    FunctionTaskHandle,
    PortDeclarationMapping,
    WorkChainTaskHandle,
    _build_task,
)
from aiida.engine.processes.graphs.validate import validate_process_boundary
from aiida.engine.processes.ports import _NATIVE_TYPES, _node_type
from aiida.engine.processes.workchains.workchain import WorkChain
from aiida.orm import Data, Dict, List

__all__ = ('Forward', 'GraphHandle', 'dataflow', 'graph', 'task')

P = t.ParamSpec('P')
R = t.TypeVar('R')


# Value forms the language rejects, with the guidance each carries. The key sets
# are the unsupported list; anything missing here reports the generic fallback.
# Boolean `and`/`or`, `not`, ternaries, and chained comparisons lower through the
# shared lazy binder below, so they are absent from this table.
_VALUE_REJECTIONS: dict[tuple[type[ast.expr], ...], str] = {
    (ast.NamedExpr,): 'bindings must stay visible as wires; give it a name on its own line before the if instead',
    (ast.Starred,): (
        'each input wires by name, so spreading a sequence hides which is which; '
        + 'cannot unpack here; list each input by name instead'
    ),
    (ast.SetComp, ast.GeneratorExp): (
        'scatter over runtime data has no fixed list of call sites; write out one call per value instead'
    ),
    (ast.Lambda,): 'anonymous functions carry no importable declaration; write a task instead',
    (ast.Call,): 'nested calls hide a call site; put the inner call on its own line first',
    (ast.Tuple, ast.Set): 'collections enter as declared inputs; provide collections as graph inputs instead',
    (ast.Await, ast.Yield, ast.YieldFrom): (
        'tasks run to completion on workers; tasks cannot wait or pause; write plain steps instead'
    ),
}


class GraphHandle(t.Generic[P, R]):
    """A launchable graph backed by a source declaration or a stored definition."""

    def __init__(self, function: Callable[P, R] | GraphIR, *, defaults: Mapping[str, t.Any] | None = None) -> None:
        self._source = function
        self._defaults = copy_config(defaults) if defaults is not None else {}
        self._template: GraphIR | None = None
        if isinstance(function, GraphIR):
            validate_process_boundary(function)
            self._identifier = function.identifier or '<stored graph>'
            self._template = function
        else:
            self._identifier = _function_identifier(function)
            # Copy name and docstring, not the function state: the handle owns its identifier.
            functools.update_wrapper(self, function, updated=())

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        msg = f'`{self.identifier}` declares a graph; launch it with `run` or `submit`.'
        raise GraphError(msg)

    @property
    def identifier(self) -> str:
        """Return the fully qualified name of the graph declaration."""
        return self._identifier

    @property
    def function(self) -> Callable[..., t.Any]:
        """Return the declared function for the lowering pipeline.

        :raises InvalidOperation: if the handle was restored without a source declaration.
        """
        if isinstance(self._source, GraphIR):
            msg = 'a restart handle has no source declaration; use it to launch the stored graph.'
            raise InvalidOperation(msg)
        return self._source

    def build(self) -> GraphIR:
        """Return the stored template or lower the source declaration once and cache it."""
        if self._template is None:
            template: GraphIR = _lower_graph(self.function, identifier=self.identifier, stack=(), lowered_graphs={})
            validate_process_boundary(template)
            self._template = template
        return self._template

    @property
    def process_class(self) -> type[GraphProcess]:
        """Return the process class executing lowered graphs."""
        return GraphProcess

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Validate graph arguments and prepare the declaration and provenance inputs.

        Bind source-backed graphs by their function signature and stored graphs by their input ports.
        Execution inputs ride under `runtime_config`; standard `metadata` passes through.
        """
        inputs = {**copy_config(self._defaults), **inputs}
        runtime_config = inputs.pop('runtime_config', {})
        if not isinstance(runtime_config, Mapping):
            msg = '`runtime_config` must be a mapping keyed by placement path.'
            raise GraphValidationError(msg)
        metadata = inputs.pop('metadata', None)
        if isinstance(metadata, Mapping) and any(
            key != 'options' and isinstance(value, Mapping) and 'options' in value for key, value in metadata.items()
        ):
            msg = (
                'per-placement execution inputs ride under `runtime_config`, keyed by placement name; '
                'standard keys (label, `store_provenance`, ...) go directly under `metadata`'
            )
            raise GraphValidationError(msg)
        if not isinstance(self._source, GraphIR):
            # Positional-only parameters accept keywords at launch. Keep keyword-only parameters in place
            # so a required keyword-only parameter can still follow a positional parameter with a default.
            parameters = [
                parameter.replace(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD)
                if parameter.kind is inspect.Parameter.POSITIONAL_ONLY
                else parameter
                for parameter in inspect.signature(self._source).parameters.values()
            ]
            inputs = dict(inspect.Signature(parameters).bind_partial(**inputs).arguments)
        launch_inputs = GraphProcess._launch_inputs(self.build(), inputs, runtime_config=runtime_config)
        if metadata is not None:
            launch_inputs['metadata'] = metadata
        return launch_inputs


@dataclass(frozen=True)
class _SourceDefinition:
    """The source, annotations, and diagnostic context for one lowering pass."""

    key: str
    function: Callable[..., t.Any]
    source: str
    filename: str
    first_line: int
    hints: Mapping[str, t.Any]

    @classmethod
    def capture(cls, function: Callable[..., t.Any], *, identifier: str) -> _SourceDefinition:
        """Read a graph declaration without executing its body."""
        try:
            lines, first_line = inspect.getsourcelines(function)
        except OSError as exception:
            msg = f'Cannot read the source of {identifier}: definitions need retrievable source.'
            raise GraphLanguageError(msg) from exception
        try:
            hints = t.get_type_hints(function, include_extras=True)
        except (NameError, AttributeError, SyntaxError, TypeError) as exception:
            msg = f'Cannot resolve type hints for {identifier}: {exception}'
            raise GraphLanguageError(msg) from exception
        return cls(
            key=identifier,
            function=function,
            source=textwrap.dedent(''.join(lines)),
            filename=inspect.getsourcefile(function) or '<unknown>',
            first_line=first_line,
            hints=hints,
        )


@dataclass(frozen=True)
class _Reference:
    """A reference to a graph input or an output of a producing step."""

    step: StepId | None  # None denotes a graph input.
    port: str
    contract: PortDeclaration | LeafType
    # A root input has two views: its stored contract feeds aliases and process
    # outputs, and expressions read its native type. A branch arm or loop body
    # carries both, so a captured input keeps its native type for expressions.
    expression_type: ValueType | None = None

    @property
    def value_type(self) -> ValueType:
        """Return the native expression-read type, or project the stored contract."""
        if self.expression_type is not None:
            return self.expression_type
        return self.contract if isinstance(self.contract, LeafType) else value_type_of(self.contract)

    @property
    def boundary_declaration(self) -> PortDeclaration:
        """Declare the reference as an input of a dispatched child region."""
        return required_declaration(self.contract) if isinstance(self.contract, LeafType) else self.contract


@dataclass(frozen=True, eq=False)
class _ScopedReference:
    """A wire whose step and port are relative to its defining scope."""

    scope: object
    reference: _Reference


_Value: t.TypeAlias = _Reference | Literal
_CallInput: t.TypeAlias = _Value | dict[str, object] | None
_FixedInput: t.TypeAlias = _ScopedReference | Literal | dict[str, object] | None


@dataclass(frozen=True)
class _CallTarget:
    """A lowered callee and its options, before it is wired into the graph."""

    name: str
    callee: TaskIR | GraphIR
    alias: tuple[str, ast.Call] | None = None
    catch: bool = False
    helper: bool = False
    fixed_inputs: tuple[tuple[str, _FixedInput], ...] = ()


_CapturedValue: t.TypeAlias = 'Scalar | dict[str, _CapturedValue]'
_ReferenceTree: t.TypeAlias = '_Reference | dict[str, _ReferenceTree]'


_ResolveOperand: t.TypeAlias = Callable[['_Operand'], ValueExpr]


@dataclass
class _Operand:
    """Build an inline operand unless a dispatch boundary gives it its own step."""

    source: Literal | Reference | Callable[[_ResolveOperand], ValueExpr]
    value_type: ValueType
    result: _Reference | None = field(default=None, init=False)


@dataclass
class _EvaluationOrder:
    """Track eager expression completion within one source statement."""

    previous: StepId | None = None

    def before(self, target: StepId, *, dependencies: list[Dependency | OrderDependency]) -> None:
        """Require the previous expression to succeed unless a value wire already does so."""
        if self.previous is not None and not any(
            edge.source == self.previous and edge.target == target for edge in dependencies
        ):
            dependencies.append(OrderDependency(source=self.previous, target=target))


@dataclass
class _ExpressionInputs:
    """Compose an evaluator tree, materializing earlier subtrees only at dispatch boundaries."""

    identity: tuple[StepId, str] | None = None
    names: dict[tuple[StepId | None, str], str] = field(default_factory=dict)
    captures: dict[str, _Reference] = field(default_factory=dict)
    pending: list[list[_Operand]] = field(default_factory=lambda: [[]])

    def reserve(self, state: _LoweringState) -> tuple[StepId, str]:
        """Reserve the evaluator's identity before lowering its operands."""
        if self.identity is None:
            self.identity = state.allocate_expression()
        return self.identity

    def read(self, state: _LoweringState, value: Literal | _Reference | _Operand) -> _Operand:
        """Read an evaluator value, adding a dependency if it comes from outside the step."""
        if isinstance(value, _Operand):
            return value
        if isinstance(value, Literal):
            return _Operand(value, LeafType(types=(type(value.value),)))
        if not isinstance(value.contract, LeafType) and not input_guarantees_value(value.contract):
            msg = 'an expression operand may be absent; use a value guaranteed to be present.'
            raise GraphTypeCheckError(msg)
        key = (value.step, value.port)
        if key not in self.names:
            self.reserve(state)
            name = f'operand_{len(self.captures)}'
            self.names[key] = name
            self.captures[name] = value
        return _Operand(Reference(path=self.names[key]), value.value_type)

    def before_dispatch(self, state: _LoweringState) -> None:
        """Evaluate the completed eager operands before a later process call can launch."""
        for frame in self.pending:
            for operand in frame:
                operand.result = self.emit(state, operand, identity=state.allocate_expression())
            frame.clear()

    def emit(self, state: _LoweringState, operand: _Operand, *, identity: tuple[StepId, str]) -> _Reference:
        """Build one evaluator step, capturing only the references it actually reads."""
        step_id, label = identity
        used: set[str] = set()

        def resolve(value: _Operand) -> ValueExpr:
            if value.result is not None:
                value = self.read(state, value.result)
            source = value.source
            if callable(source):
                return source(resolve)
            if isinstance(source, Reference):
                used.add(source.path)
            return source

        evaluation = resolve(operand)
        fields = []
        for name, value in self.captures.items():
            if name in used:
                fields.append((name, value.value_type))
                _wire(state, step_id, name, value, {})
        assert state.order is not None
        state.order.before(step_id, dependencies=state.dependencies)
        step = ExprStep(id=step_id, name=label, expression=evaluation, input_type=NamespaceType(fields=tuple(fields)))
        state.steps.append(step)
        state.order.previous = step_id
        result_type = step.output_type.select('result')
        assert isinstance(result_type, LeafType)
        return _Reference(step_id, port='result', contract=result_type)


@dataclass
class _LoweringState:
    """The steps, dependencies, and references collected while lowering one graph body."""

    definition: _SourceDefinition
    stack: tuple[Callable[..., t.Any], ...]
    lowered_graphs: dict[Callable[..., t.Any], GraphIR]
    steps: list[GraphStep] = field(default_factory=list)
    dependencies: list[Dependency | OrderDependency] = field(default_factory=list)
    input_declarations: dict[str, PortDeclaration] = field(default_factory=dict)
    captures: dict[str, _Reference] = field(default_factory=dict)
    _names: dict[str, _Reference] = field(default_factory=dict)
    _callers: dict[str, _CallTarget] = field(default_factory=dict)
    source_names: frozenset[str] = frozenset()
    _scope: object = field(default_factory=object)
    _captured_wires: dict[tuple[object, StepId | None, str], _Reference] = field(default_factory=dict)
    _capture_ids: Iterator[int] = field(default_factory=lambda: count(1))
    _step_ids: Iterator[int] = field(default_factory=count)
    _expression_labels: Iterator[int] = field(default_factory=lambda: count(1))
    _branch_labels: Iterator[int] = field(default_factory=lambda: count(1))
    used_call_labels: set[str] = field(default_factory=set)
    call_label_counts: dict[str, int] = field(default_factory=dict)
    dataflow_ends: dict[int, int] = field(default_factory=dict)
    dataflow_block: ast.With | None = None
    order: _EvaluationOrder | None = None
    locals: Mapping[str, _Operand] = field(default_factory=dict)
    deferred: ast.expr | None = None
    enclosing: _LoweringState | None = None
    # Names an earlier branch assigns in only some arms, each with the arm that leaves it unassigned.
    unassigned: dict[str, str] = field(default_factory=dict)

    def child(self) -> _LoweringState:
        """Start a nested region in the same compilation.

        The region inherits the enclosing `dataflow()` block: `dataflow()` is lexical within one
        graph body, and the same `GraphProcess` schedules its regions.
        """
        return _LoweringState(
            self.definition,
            stack=self.stack,
            lowered_graphs=self.lowered_graphs,
            enclosing=self,
            dataflow_block=self.dataflow_block,
        )

    def allocate_step(self) -> StepId:
        """Return the next ID for this graph body, including across copied lowering contexts."""
        return StepId(next(self._step_ids))

    def allocate_expression(self) -> tuple[StepId, str]:
        """Allocate an ID and a descriptive label that is not used for call links."""
        index = next(self._expression_labels)
        return self.allocate_step(), 'expression' if index == 1 else f'expression_{index}'

    def allocate_branch_name(self) -> str:
        """Return the next branch name of this body, numbered independently of other call sites."""
        return f'branch_{next(self._branch_labels)}'

    def bind(self, name: str, reference: _Reference) -> None:
        """Assign a name in the current scope without changing any enclosing scope."""
        self._names[name] = reference
        if name in self.unassigned:
            del self.unassigned[name]

    def has_name(self, name: str) -> bool:
        """Check visibility without capturing the value."""
        return name in self._names or (self.enclosing is not None and self.enclosing.has_name(name))

    def binds(self, name: str) -> bool:
        """Check whether this scope itself assigns the name, ignoring enclosing scopes."""
        return name in self._names

    def find_unassigned(self, name: str) -> str | None:
        """Return the arm that leaves a name unassigned after an earlier branch, if one does."""
        if name in self.unassigned:
            return self.unassigned[name]
        if self.enclosing is not None:
            return self.enclosing.find_unassigned(name)
        return None

    def bind_caller(self, name: str, target: _CallTarget) -> None:
        """Bind a configured caller without adding a step or a wire."""
        self._callers[name] = target

    def find_caller(self, name: str) -> _CallTarget | None:
        """Look up a configured caller without capturing a region input."""
        if name in self._callers:
            return self._callers[name]
        if self.enclosing is not None:
            return self.enclosing.find_caller(name)
        return None

    def scoped_reference(self, reference: _Reference) -> _ScopedReference:
        """Identify a wire independently of the source name that resolved to it."""
        return _ScopedReference(self._scope, reference)

    def import_wire(self, wire: _ScopedReference, *, name: str | None = None) -> _Reference:
        """Route a resolved wire through each intervening region."""
        if wire.scope is self._scope:
            return wire.reference
        key = (wire.scope, wire.reference.step, wire.reference.port)
        if key in self._captured_wires:
            return self._captured_wires[key]
        assert self.enclosing is not None, 'wire must originate in an enclosing scope'
        source = self.enclosing.import_wire(wire, name=name)
        port = self._allocate_capture_name() if name is None else name
        reference = self.capture(port, source)
        self._captured_wires[key] = reference
        return reference

    def _allocate_capture_name(self) -> str:
        """Reserve a port shared by neither source names nor sibling region captures."""
        root = self
        while root.enclosing is not None:
            root = root.enclosing
        name = f'capture_{next(root._capture_ids)}'
        while name in root.source_names:
            name = f'capture_{next(root._capture_ids)}'
        return name

    def resolve(self, name: str) -> _Reference:
        """Find the nearest binding, then route its wire into this graph body."""
        if name in self._names or self.enclosing is None:
            return self._names[name]
        owner = self.enclosing
        while name not in owner._names and owner.enclosing is not None:
            owner = owner.enclosing
        return self.import_wire(owner.scoped_reference(owner._names[name]), name=name)

    def capture(self, name: str, source: _Reference) -> _Reference:
        """Route an enclosing wire through a region input port."""
        declaration = source.boundary_declaration
        self.captures[name] = source
        self.input_declarations[name] = declaration
        return _Reference(None, port=name, contract=declaration, expression_type=source.value_type)

    @property
    def key(self) -> str:
        """Return the fully qualified name of the lowered graph."""
        return self.definition.key


class _Arm(t.NamedTuple):
    """One lowered branch arm, the names it assigns, and how to report a name it leaves unassigned."""

    state: _LoweringState
    assigned: frozenset[str]
    gap: str

    def gap_for(self, name: str) -> str:
        """Describe where the arm leaves a name unassigned, down to a nested branch that does."""
        return self.state.unassigned.get(name, self.gap)


# `type[CalcJob]`/`type[WorkChain]` intentionally precede `Callable`: classes are
# callable, so the general overload would swallow them (binding `R` to the instance).
# Overload resolution tries these first, which both checkers honor at call sites;
# the `overload-overlap` ignores below record that this overlap is deliberate.
@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[CalcJob],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> CalcJobTaskHandle: ...


@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[WorkChain],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> WorkChainTaskHandle: ...


@t.overload
def task(function: Callable[P, R], *, helper: bool = False) -> FunctionTaskHandle[P, R]: ...


@t.overload
def task(
    function: None = None,
    *,
    helper: bool = False,
) -> Callable[
    [Callable[P, R] | type[CalcJob] | type[WorkChain]],
    FunctionTaskHandle[P, R] | CalcJobTaskHandle | WorkChainTaskHandle,
]: ...


def task(
    function: Callable[..., t.Any] | type[CalcJob] | type[WorkChain] | None = None,
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
    helper: bool = False,
) -> t.Any:
    """Register an importable task with static ports and fixed graph inputs.

    Accepts a task function, a `CalcJob` subclass, or a `WorkChain` subclass.
    Task inputs can come from graph inputs or earlier task outputs.
    Execution inputs for `CalcJob` and `WorkChain` tasks may also come from `runtime_config` at launch.

    :param function: the function, `CalcJob` subclass, or `WorkChain` subclass to decorate.
    :param inputs: names and node types inside dynamic input namespaces of a process class,
        e.g. ``{'nodes': {'text': SinglefileData}}``.
    :param outputs: names and node types of the dynamic outputs of a process class.
    :param errors: an `ExitCodeEnum` subclass, or a union of them, mapping the exit
        statuses a `CalcJob` or `WorkChain` task may finish with onto declared failures.
    :param helper: mark a task function as a helper. A graph calls a helper as a plain Python
        function within its own step, without a process, a node, or a checkpoint, and holds its
        plain result in the run state. A helper must be pure and deterministic, because a graph
        that resumes from an earlier checkpoint calls it again.
    :return: a callable, launchable task handle.
    :raises GraphValidationError: if `helper` is not a boolean.
    :raises GraphTypeCheckError: if `helper` is set for a process class, or for a function that returns
        no single plain value.
    """
    if not isinstance(t.cast(object, helper), bool):
        msg = f'`helper` must be a boolean, not {helper!r}.'
        raise GraphValidationError(msg)

    def decorate(target: Callable[..., t.Any] | type[CalcJob] | type[WorkChain]) -> t.Any:
        """Validate the importable task reference and construct its process wrapper."""
        if not inspect.isclass(target):
            _function_identifier(target)
        elif helper:
            msg = (
                f'`helper=True` applies to task functions; `{target.__name__}` is a process class, '
                'which always runs as a process; drop `helper=True`.'
            )
            raise GraphTypeCheckError(msg)
        return _build_task(target, inputs=inputs, outputs=outputs, errors=errors, helper=helper)

    if function is not None:
        return decorate(function)

    return decorate


@t.overload
def graph(function: Callable[P, R]) -> GraphHandle[P, R]: ...


@t.overload
def graph(function: None = None) -> Callable[[Callable[P, R]], GraphHandle[P, R]]: ...
def graph(function: Callable[..., t.Any] | None = None, *, helper: bool = False) -> t.Any:
    """Save a graph's source without executing its body.

    The body is never executed: its source is captured at decoration time and lowered to a declaration by
    the engine when the graph runs.

    Example usage:

    >>> from aiida.engine import graph, task
    >>>
    >>> @task
    ... def add(x: int, y: int) -> int:
    ...     return x + y
    >>> @graph
    ... def add_twice(x: int, y: int) -> int:
    ...     first = add(x=x, y=y)
    ...     return add(x=first, y=y)

    A graph is launched like any other process, by passing it to ``run`` or ``submit``.

    :param function: The function to decorate.
    :return: A handle that can build, run, or submit the graph.
    """
    if helper:
        msg: str = (
            'graphs always run as processes; use `@task(helper=True)` on a task function '
            'for a plain helper computation, or drop `helper=True` from `@graph`.'
        )
        raise GraphTypeCheckError(msg)

    def decorate(target: Callable[..., t.Any]) -> GraphHandle[t.Any, t.Any]:
        """Wrap the graph function without executing its body."""
        return GraphHandle(target)

    if function is not None:
        return decorate(function)

    return decorate


def _function_identifier(function: Callable[..., t.Any]) -> str:
    """Return the function identifier; unimportable modules persist through pickled executors."""
    if not inspect.isfunction(function):
        raise GraphLanguageError('Registered declarations must be Python functions, not process classes or builders')
    if function.__qualname__ != function.__name__:
        raise GraphLanguageError('Registered functions must be defined at module scope, not nested in other code')
    try:
        validate_link_label(function.__name__)
    except ValueError as exception:
        msg = (
            f'declaration name `{function.__name__}` is invalid as a link label ({exception}); '
            + 'use alphanumerics and underscores without leading or trailing underscores instead'
        )
        raise GraphLanguageError(msg) from exception
    return f'{function.__module__}:{function.__name__}'


def _reject(state: _LoweringState, node: ast.AST, reason: str) -> t.NoReturn:
    """Point at the offending node in the original file, not just the extracted function."""
    source = state.definition.source.splitlines()
    location = state.definition
    line: int | None = getattr(node, 'lineno', None)
    column: int | None = getattr(node, 'col_offset', None)
    if line is None or column is None or line > len(source):
        msg = f'{location.filename}: {state.key}: {reason}: {ast.unparse(node)}'
        raise GraphLanguageError(msg)

    text = source[line - 1]
    # AST columns are UTF-8 byte offsets; a displayed caret needs a character offset.
    before = text.encode('utf-8')[:column].decode('utf-8', errors='ignore')
    position = len(before)
    msg = (
        f'{location.filename}:{location.first_line + line - 1}:{position + 1}: '
        f'{state.key}: {reason}\n    {text}\n    {" " * position}^'
    )
    raise GraphLanguageError(msg)


def _parse_function(definition: _SourceDefinition) -> ast.FunctionDef:
    """Parse one registered definition to its function node."""
    module = ast.parse(definition.source)
    if len(module.body) != 1 or not isinstance(module.body[0], ast.FunctionDef):
        msg = f'{definition.key}: expected one function definition'
        raise GraphLanguageError(msg)
    return module.body[0]


def _check_signature(state: _LoweringState, function: ast.FunctionDef) -> None:
    """Reject parameter kinds the graph compiler cannot represent."""
    if function.args.vararg or function.args.kwarg:
        msg = (
            'every input needs its own declared port, so a varying number of inputs cannot wire; '
            + '`*args` and `**kwargs` are not supported; list each input separately instead'
        )
        _reject(state, node=function, reason=msg)


def _check_assignments(state: _LoweringState, function: ast.FunctionDef) -> None:
    """Reject assignments that bind one value to several names, at any nesting depth."""
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and len(node.targets) > 1:
            first, second = (ast.unparse(target) for target in node.targets[:2])
            msg = (
                'chained assignment binds one value to several names; '
                + f'assign one name per statement and write `{second} = {first}` on its own line instead'
            )
            _reject(state, node=node, reason=msg)


def _parameter_defaults(state: _LoweringState, function: ast.FunctionDef) -> dict[str, t.Any]:
    """Read literal parameter defaults; only finite JSON values travel, as with model defaults."""
    positional = [*function.args.posonlyargs, *function.args.args]
    parameters = [*positional, *function.args.kwonlyargs]
    leading = len(positional) - len(function.args.defaults)
    raw: list[ast.expr | None] = [None] * leading
    raw.extend(function.args.defaults)
    raw.extend(function.args.kw_defaults)
    defaults: dict[str, t.Any] = {}
    for parameter, default in zip(parameters, raw):
        if default is None:
            continue
        try:
            value: t.Any = ast.literal_eval(default)
        except (ValueError, TypeError, SyntaxError):
            msg = (
                'defaults are saved with the graph, so they must be plain values; '
                + f'parameter default for `{parameter.arg}` must be a literal; use a task or an input instead'
            )
            _reject(state, node=default, reason=msg)
        try:
            json_default(value)
        except GraphTypeCheckError:
            msg = (
                'defaults are saved with the graph, which only holds finite JSON values; '
                + f'parameter default for `{parameter.arg}` must be a finite JSON value; '
                + 'pick a finite default, or use a task or an input instead'
            )
            _reject(
                state,
                node=default,
                reason=msg,
            )
        defaults[parameter.arg] = value
    return defaults


def _declare_graph_inputs(state: _LoweringState, function: ast.FunctionDef) -> PortNamespaceDeclaration:
    """Route every graph parameter to its input declaration."""
    parameters = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    defaults = _parameter_defaults(state, function=function)
    boundary = namespace_declaration_for(
        state.definition.hints, tuple(arg.arg for arg in parameters), defaults=defaults
    )
    for arg in parameters:
        declaration = boundary.select(arg.arg)
        state.input_declarations[arg.arg] = declaration
        state.bind(
            arg.arg,
            _Reference(
                None, port=arg.arg, contract=stored_declaration(declaration), expression_type=value_type_of(declaration)
            ),
        )
    return boundary


def dataflow() -> AbstractContextManager[None]:
    """Declare call sites that may run concurrently inside a graph body.

    Value dependencies and expression evaluation order still apply. Call sites
    before and after the block wait for the entire adjacent stage.

    The block is lexical within one graph body: branch arms and loop bodies
    inside it, at any nesting depth, belong to the block. Loop iterations stay
    sequential through their carried state. The body of a called `@graph`
    declares its own `dataflow()` blocks. Lowering rejects a block opened
    inside another block of the same graph body.

    :raises GraphLanguageError: if called outside a compiled graph body.
    """
    msg = '`dataflow` is a graph declaration; use `with dataflow():` inside a `@graph` body.'
    raise GraphLanguageError(msg)


def _check_dataflow_block(state: _LoweringState, statement: ast.With) -> None:
    """Reject a `with` statement that is not a `dataflow()` block the graph body can open here."""
    item = statement.items[0]
    call = item.context_expr
    target = None
    if isinstance(call, ast.Call):
        if isinstance(call.func, ast.Name) and not state.has_name(call.func.id):
            target = state.definition.function.__globals__.get(call.func.id)
        elif isinstance(call.func, ast.Attribute) and (dotted := _split_dotted(call.func)) is not None:
            base, parts = dotted
            target = _resolve_dotted(state, call.func, base=base, parts=parts, label='.'.join([base, *parts]))
    if (
        len(statement.items) != 1
        or item.optional_vars is not None
        or not isinstance(call, ast.Call)
        or call.args
        or call.keywords
        or target is not dataflow
    ):
        msg = 'only `with dataflow():` is supported here; for other context managers, move it into a task'
        _reject(state, node=statement, reason=msg)
    if any(isinstance(node, ast.Return) for node in ast.walk(statement)):
        _reject(state, node=statement, reason='a `dataflow` block cannot return; move the return outside it')
    if state.dataflow_block is not None:
        line = state.definition.first_line + state.dataflow_block.lineno - 1
        msg = (
            f'already inside `dataflow()` (opened at line {line}); a nested block has no effect, '
            + 'because the enclosing block covers its call sites; remove the inner `with dataflow():`'
        )
        _reject(state, node=statement, reason=msg)


def _scoped_statements(state: _LoweringState, statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Flatten declaration blocks while recording their call-site spans."""
    for statement in statements:
        if not isinstance(statement, ast.With):
            yield statement
            continue
        _check_dataflow_block(state, statement=statement)
        start = len(state.steps)
        state.dataflow_block = statement
        try:
            yield from _scoped_statements(state, statement.body)
        finally:
            state.dataflow_block = None
        if len(state.steps) > start:
            state.dataflow_ends[start] = len(state.steps)


def _ordered_dependencies(state: _LoweringState) -> tuple[Dependency | OrderDependency, ...]:
    """Order adjacent stages, retaining only existing dependencies inside dataflow blocks."""
    if state.dataflow_block is not None:
        # A region nested in a `dataflow()` block forms one stage, like the block itself.
        return tuple(state.dependencies)
    stages: list[list[StepId]] = []
    start = 0
    while start < len(state.steps):
        end = state.dataflow_ends.get(start, start + 1)
        stages.append([step.id for step in state.steps[start:end]])
        start = end
    connected = {(edge.source, edge.target) for edge in state.dependencies}
    return (
        *state.dependencies,
        *(
            OrderDependency(source=source, target=target)
            for prior, following in pairwise(stages)
            for source in prior
            for target in following
            if (source, target) not in connected
        ),
    )


def _lower_function(state: _LoweringState) -> GraphIR:
    """Lower one registered graph definition to a static template."""
    function = _parse_function(state.definition)
    state.source_names = frozenset(
        node.id if isinstance(node, ast.Name) else node.arg
        for node in ast.walk(function)
        if isinstance(node, (ast.Name, ast.arg))
    )
    _check_signature(state, function=function)
    _check_assignments(state, function=function)
    boundary = _declare_graph_inputs(state, function=function)
    statements = function.body
    if statements and isinstance(statements[0], ast.Expr) and isinstance(statements[0].value, ast.Constant):
        if isinstance(statements[0].value.value, str):
            statements = statements[1:]
    if not statements or not isinstance(statements[-1], ast.Return):
        msg = (
            f'{state.key}: the final return declares the graph outputs, so without it the graph promises nothing; '
            + 'end the graph with a return declaring its outputs'
        )
        raise GraphLanguageError(msg)
    for statement in _scoped_statements(state, statements[:-1]):
        if isinstance(statement, ast.If):
            _lower_branch(state, statement=statement)
        elif isinstance(statement, ast.While):
            _lower_loop(state, statement=statement)
        elif isinstance(statement, (ast.For, ast.AsyncFor)):
            msg = (
                'the list of steps is fixed before anything runs, '
                + 'while a collection holds its length only when it runs; '
                + 'for loops are not supported; write out one call per value, or use a while loop'
            )
            _reject(state, node=statement, reason=msg)
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            msg = (
                'the body declares a template and never executes, so imports there would do nothing; '
                + 'imports are not supported in graph bodies; import inside task bodies instead'
            )
            _reject(state, node=statement, reason=msg)
        elif isinstance(statement, ast.ClassDef):
            msg = (
                'body-local classes have no importable source for the daemon to re-import; '
                + 'define process classes at module scope and reference them with `@task` instead'
            )
            _reject(state, node=statement, reason=msg)
        elif isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Tuple):
            _lower_unpack(state, statement=statement)
        else:
            _lower_assignment(state, statement=statement)
    result: ast.expr | None = statements[-1].value
    if result is None:
        msg = (
            'graphs only pass along existing nodes, so a bare return with no value names nothing; '
            + 'return must use task outputs, graph inputs, or mappings of them'
        )
        _reject(state, node=statements[-1], reason=msg)
    outputs, output_typehints = _lower_outputs(state, result=result)
    return GraphIR(
        steps=tuple(state.steps),
        dependencies=_ordered_dependencies(state),
        outputs=outputs,
        identifier=state.key,
        output_typehints=output_typehints,
        input_declaration=boundary,
    )


def _lower_outputs(
    state: _LoweringState, result: ast.expr
) -> tuple[dict[str, OutputTree], dict[str, tuple[type, ...]]]:
    """Lower the return statement to named endpoints and their type hints."""
    hints = state.definition.hints
    references = _lower_return(state, expression=result)
    returned = declaration_for_annotation(hints.get('return'), include_defaults=False)
    outputs: dict[str, OutputTree] = {name: _endpoint_tree(reference) for name, reference in references.items()}
    if len(outputs) == 1 and not isinstance(result, ast.Dict):
        outputs = {'result': next(iter(outputs.values()))}
    typehints: dict[str, tuple[type, ...]] = (
        {next(iter(outputs)): returned.types}
        if len(outputs) == 1
        and isinstance(returned, LeafPortDeclaration)
        and returned.types
        and not isinstance(result, ast.Dict)
        and isinstance(next(iter(outputs.values())), Endpoint)
        else {}
    )
    return outputs, typehints


def _endpoint_tree(reference: _ReferenceTree) -> OutputTree:
    """Expand a leaf or namespace reference to endpoints regrouping existing nodes.

    Namespaces regroup their existing leaves instead of creating data; every leaf
    keeps its stored node, so workflows return but never create data.
    """
    if isinstance(reference, dict):
        return {name: _endpoint_tree(item) for name, item in reference.items()}
    if isinstance(reference.contract, PortNamespaceDeclaration):
        return {name: _endpoint_tree(field) for name, field in _fields(reference).items()}
    return Endpoint(step=reference.step, port=reference.port)


def _fields(reference: _Reference) -> dict[str, _Reference]:
    """Return one reference per field of a namespace reference."""
    assert isinstance(reference.contract, PortNamespaceDeclaration)
    prefix = f'{reference.port}.' if reference.port else ''
    return {
        name: _Reference(reference.step, port=f'{prefix}{name}', contract=declaration)
        for name, declaration in reference.contract.fields
    }


def _lower_return(state: _LoweringState, expression: ast.expr) -> dict[str, _ReferenceTree]:
    """Return a leaf reference, a namespace reference, or a nested mapping of those."""
    if isinstance(expression, ast.Dict):
        lowered = _lower_return_value(replace(state, order=_EvaluationOrder()), expression)
        assert isinstance(lowered, dict)
        return lowered
    reference = _lower_value(state, expression, allow_call=True)
    if not isinstance(reference, _Reference) or (
        not reference.port and not isinstance(reference.contract, PortNamespaceDeclaration)
    ):
        msg = 'graphs return existing nodes rather than creating data; ' + 'return a task output or graph input instead'
        _reject(state, node=expression, reason=msg)
    assert isinstance(reference, _Reference)
    if isinstance(reference.contract, PortNamespaceDeclaration):
        return {'result': reference}
    port = reference.port.split('.')[-1]
    return {port: reference}


def _lower_return_value(state: _LoweringState, expression: ast.expr) -> _ReferenceTree:
    """Lower one output mapping value to a leaf, a namespace, or a nested mapping."""
    if isinstance(expression, ast.Dict):
        nested: dict[str, _ReferenceTree] = {}
        for key, value in zip(expression.keys, expression.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or not key.value.isidentifier():
                msg = (
                    'output names become port names when the graph is stored, so they must be written out; '
                    + 'output names must be quoted names; write them out instead'
                )
                _reject(state, node=expression, reason=msg)
            if key.value in nested:
                msg = 'each output name points at one stored value; ' + 'duplicate graph output; name each output once'
                _reject(state, node=expression, reason=msg)
            nested[key.value] = _lower_return_value(state, value)
        return nested
    reference = _lower_value(state, expression, allow_call=True)
    if not isinstance(reference, _Reference):
        msg = 'graphs return existing nodes rather than creating data; ' + 'return a task output or graph input instead'
        _reject(state, node=expression, reason=msg)
    assert isinstance(reference, _Reference)
    return reference


def _lower_assignment(state: _LoweringState, statement: ast.stmt, *, rebind: bool = False) -> str:
    """Lower the assigned value and make it available under the target name."""
    if isinstance(statement, ast.AnnAssign):
        msg = 'drop the annotation; types come from the task or input instead'
        _reject(state, node=statement, reason=msg)
    if not isinstance(statement, ast.Assign):
        msg = (
            'the body declares a template and never executes, so only calls, branches, and loops belong here; '
            + 'this statement is not supported here; move it into a task instead'
        )
        _reject(state, node=statement, reason=msg)
    [target] = statement.targets
    if not isinstance(target, ast.Name):
        msg = 'assignment targets cannot nest; ' + 'assign to a plain name instead, one per line'
        _reject(state, node=statement, reason=msg)
    name = target.id
    if state.find_caller(name) is not None:
        _reject(state, node=statement, reason=f'configured caller {name!r} cannot be reassigned')
    if not rebind and state.has_name(name):
        if name in state.input_declarations:
            msg = (
                'graph inputs are recorded once at launch and cannot be reassigned; '
                + 'bind the result to a new name instead'
            )
            _reject(state, node=statement, reason=msg)
        msg = (
            'a name cannot be reassigned at the graph level; ' + 'assign each result a new name instead of reusing one'
        )
        _reject(state, node=statement, reason=msg)
    value = statement.value
    if isinstance(value, ast.Call) and _is_configured_call(state, value):
        if state.enclosing is not None:
            _reject(state, node=statement, reason='bind a configured caller to one name at the graph body level')
        caller = _bind_callable(replace(state, order=_EvaluationOrder()), value)
        state.bind_caller(name, caller)
        return name
    reference = _lower_value(state, value, allow_call=isinstance(value, ast.Call), place_literal=True)
    assert isinstance(reference, _Reference)
    state.bind(name, reference)
    return name


def _lower_unpack(state: _LoweringState, statement: ast.Assign, *, rebind: bool = False) -> None:
    """Bind each tuple element to one output of a multi-output call."""
    target: ast.expr = statement.targets[0]
    assert isinstance(target, ast.Tuple)
    names: list[str] = [elt.id for elt in target.elts if isinstance(elt, ast.Name)]
    if (
        not names
        or len(names) != len(target.elts)
        or any(state.find_caller(name) is not None for name in names)
        or (not rebind and any(state.has_name(name) for name in names))
    ):
        msg = (
            'unpacking maps positions to declared output ports, so every element needs a fresh name; '
            + 'give each unpacked output a new name instead'
        )
        _reject(state, node=statement, reason=msg)
    if not isinstance(statement.value, ast.Call):
        msg = (
            'only calls are recorded as work; plain values would run without leaving a trace; '
            + 'each line must call a task or graph instead'
        )
        _reject(state, node=statement.value, reason=msg)
    ref = _lower_value(state, statement.value, allow_call=True)
    assert isinstance(ref, _Reference)
    if not isinstance(ref.contract, PortNamespaceDeclaration):
        if len(names) == 1:
            state.bind(names[0], ref)
            return
        msg = (
            'a single stored value has no fields to select; '
            + 'this task has one output; assign it to one name instead'
        )
        _reject(state, node=statement.value, reason=msg)
    fields: tuple[tuple[str, PortDeclaration], ...] = ref.contract.fields
    if len(names) != len(fields):
        msg = 'leaving ports unwired would drop declared outputs; ' + f'name all {len(fields)} outputs, one name each'
        _reject(state, node=statement, reason=msg)
    for name, (field_name, field_declaration) in zip(names, fields):
        # `_` discards its arm: it never becomes a wire, so regions never route it.
        if name != '_':
            port = f'{ref.port}.{field_name}' if ref.port else field_name
            state.bind(name, _Reference(ref.step, port=port, contract=field_declaration))


def _lower_region_statements(state: _LoweringState, statements: list[ast.stmt]) -> None:
    """Lower the statements of a branch arm or a loop body, which may rebind enclosing names."""
    for node in _scoped_statements(state, statements):
        if isinstance(node, ast.If):
            _lower_branch(state, statement=node)
        elif isinstance(node, ast.While):
            _lower_loop(state, statement=node)
        elif not isinstance(node, ast.Assign):
            msg = (
                'branch arms and loop bodies only record task calls, branches, and loops; '
                + 'move anything else into a task instead'
            )
            _reject(state, node=node, reason=msg)
        elif isinstance(node.targets[0], ast.Tuple):
            _lower_unpack(state, node, rebind=True)
        else:
            _lower_assignment(state, node, rebind=True)


def _lower_arm(state: _LoweringState, statements: list[ast.stmt], *, gap: str) -> _Arm:
    """Lower one branch arm to its own scope, recording the source names it assigns."""
    child = state.child()
    _lower_region_statements(child, statements)
    return _Arm(child, _arm_assigned(child, statements), gap)


def _arm_assigned(child: _LoweringState, statements: list[ast.stmt]) -> frozenset[str]:
    """Return the source names an arm binds on every path through it.

    Names lowering generates, such as a bound call condition, never leave the arm.
    """
    targets = {
        node.id
        for statement in statements
        for node in ast.walk(statement)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    return frozenset(name for name in targets if child.binds(name))


def _is_elif(statement: ast.If) -> bool:
    """Tell an `elif` from an `if` nested in an `else` arm: only an `elif` shares the column of its `if`."""
    return (
        len(statement.orelse) == 1
        and isinstance(statement.orelse[0], ast.If)
        and statement.orelse[0].col_offset == statement.col_offset
    )


def _lower_arms(state: _LoweringState, statement: ast.If, *, keyword: t.Literal['if', 'elif']) -> tuple[_Arm, _Arm]:
    """Lower both arms of a branch; an `elif` chain lowers as a branch nested in the `else` arm."""
    line = state.definition.first_line + statement.lineno - 1
    first = _lower_arm(state, statement.body, gap=f'the `{keyword}` arm at line {line} does not assign it')
    if not statement.orelse:
        return first, _Arm(state.child(), frozenset(), f'the `{keyword}` at line {line} has no `else` arm to assign it')
    if not _is_elif(statement):
        gap = f'the `else` arm of the `{keyword}` at line {line} does not assign it'
        return first, _lower_arm(state, statement.orelse, gap=gap)
    chained = statement.orelse[0]
    assert isinstance(chained, ast.If)
    child = state.child()
    _lower_branch(child, statement=chained, keyword='elif')
    assigned = _arm_assigned(child, statement.orelse)
    gap = f'the `elif` arm at line {state.definition.first_line + chained.lineno - 1} does not assign it'
    return first, _Arm(child, assigned, gap)


def _branch_outputs(state: _LoweringState, arms: tuple[_Arm, _Arm]) -> list[str]:
    """Return the names leaving the branch, recording each name some arm leaves unassigned.

    A name leaves the branch if every arm assigns it, or if a prior binding holds it for the
    arms that do not. Any other assigned name stays local to its arm.
    """
    outputs: list[str] = []
    for name in sorted(arms[0].assigned | arms[1].assigned):
        missing = [arm for arm in arms if name not in arm.assigned]
        if missing and not state.has_name(name):
            state.unassigned[name] = missing[0].gap_for(name)
        else:
            outputs.append(name)
    return outputs


def _lower_branch(state: _LoweringState, statement: ast.If, *, keyword: t.Literal['if', 'elif'] = 'if') -> None:
    """Lower an if statement to a branch step and bind the names that leave it."""
    test: ast.expr = statement.test
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
    condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
    condition_member: tuple[str, str] | None = None
    if (none_test := _match_none_test(test)) is not None:
        test, condition_test = none_test
    elif (matched := _match_member_test(state, test)) is not None:
        test, operation, condition_member = matched
        condition_test = 'is_member' if operation is ComparisonOperator.IS else 'is_not_member'
    arms = _lower_arms(state, statement, keyword=keyword)
    names = _branch_outputs(state, arms)
    # An arm that does not assign an output forwards the binding it captures from before the branch.
    exposed = [{name: arm.state.resolve(name) for name in names} for arm in arms]
    _check_arms_agree(state, exposed=exposed)
    body, otherwise = (_lower_region_body(arm.state, outputs) for arm, outputs in zip(arms, exposed))
    step_id = state.allocate_step()
    label = _claim_call_label(state, state.allocate_branch_name())
    condition = _lower_value(state, test)
    _wire_captures(state, step_id=step_id, children=tuple(arm.state for arm in arms))
    branch = BranchControl(
        id=step_id,
        name=label,
        predicate=Endpoint(step=condition.step, port=condition.port)
        if isinstance(condition, _Reference)
        else condition,
        body=body,
        otherwise=otherwise,
        condition_test=condition_test,
        condition_member=condition_member,
    )
    state.steps.append(branch)
    for name in names:
        state.bind(name, _Reference(step_id, port=name, contract=branch.output_declaration.select(name)))


def _identity_compare(node: ast.AST) -> tuple[ast.expr, ast.expr, bool] | None:
    """Split a single `is` or `is not` comparison into its sides and whether it is `is`."""
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.Is, ast.IsNot))
        and len(node.comparators) == 1
    ):
        return node.left, node.comparators[0], isinstance(node.ops[0], ast.Is)
    return None


def _attribute_path(node: ast.expr) -> tuple[ast.expr, list[str]]:
    """Return the base of an attribute chain and its attribute names, base first."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return node, parts[::-1]


def _match_none_test(test: ast.expr) -> tuple[ast.expr, t.Literal['is_none', 'is_not_none']] | None:
    """Split a `None` identity test into the tested expression and test kind, or return `None`."""
    compared = _identity_compare(test)
    if compared is None:
        return None
    wire, other, is_test = compared
    if not (isinstance(other, ast.Constant) and other.value is None):
        return None
    kind: t.Literal['is_none', 'is_not_none'] = 'is_none' if is_test else 'is_not_none'
    return wire, kind


def _match_member_test(
    state: _LoweringState, test: ast.expr
) -> tuple[ast.expr, t.Literal[ComparisonOperator.IS, ComparisonOperator.IS_NOT], tuple[str, str]] | None:
    """Recognize an enum identity test, or reject an unknown member.

    The first side resolving to an enum member identifies the test; the other side
    is checked when lowered. A comparison against an unknown name reports the
    missing member instead of a generic rejection.
    """
    compared = _identity_compare(test)
    if compared is None:
        return None
    left, right, is_test = compared
    for wire, other in ((left, right), (right, left)):
        member = _resolve_enum_member(state, other)
        if member is not None and not isinstance(wire, ast.Constant):
            return wire, ComparisonOperator.IS if is_test else ComparisonOperator.IS_NOT, member
    _reject_unknown_member(state, left, right)
    return None


def _reject_unknown_member(state: _LoweringState, left: ast.expr, right: ast.expr) -> None:
    """Reject a comparison of a bound name against an unknown enum member."""
    for value, other in ((left, right), (right, left)):
        reason = _unknown_member(state, other) if _compares_wire_to_name(state, value, other) else None
        if reason is not None:
            msg = (
                'conditions test declared error members, so the compared name must be one; '
                + f'{ast.unparse(other)!r} {reason}; check the spelling instead'
            )
            _reject(state, node=other, reason=msg)


def _compares_wire_to_name(state: _LoweringState, value: ast.expr, other: ast.expr) -> bool:
    """Return whether one side is a bound name and the other a plain or dotted name."""
    return isinstance(value, ast.Name) and state.has_name(value.id) and isinstance(other, (ast.Name, ast.Attribute))


def _unknown_member(state: _LoweringState, node: ast.expr) -> str | None:
    """Return why a compared name is no enum member, or `None` when it may be one."""
    if not _known_name(state, node):
        return 'is not a known enum member'
    if isinstance(node, ast.Attribute) and _resolve_enum_member(state, node) is None and _enum_base(state, node):
        return 'is not a member of its enum'
    return None


def _enum_base(state: _LoweringState, node: ast.Attribute) -> type | None:
    """Return the enum class a dotted member reference starts from, or `None`."""
    base, _ = _attribute_path(node)
    if not isinstance(base, ast.Name) or state.has_name(base.id) or state.find_caller(base.id) is not None:
        return None
    resolved = state.definition.function.__globals__.get(base.id)
    return resolved if isinstance(resolved, type) and issubclass(resolved, enum.Enum) else None


def _known_name(state: _LoweringState, node: ast.expr) -> bool:
    """Return whether a name or dotted path starts from a known binding or global."""
    base, _ = _attribute_path(node)
    if not isinstance(base, ast.Name):
        return True
    return (
        state.has_name(base.id)
        or state.find_caller(base.id) is not None
        or base.id in state.definition.function.__globals__
    )


def _resolve_enum_member(state: _LoweringState, node: ast.expr) -> tuple[str, str] | None:
    """Return the enum identifier and member name behind a reference, or `None`."""
    base, parts = _attribute_path(node)
    # A local binding shadows globals, as with dotted calls.
    if (
        not isinstance(base, ast.Name)
        or state.has_name(base.id)
        or base.id in state.locals
        or state.find_caller(base.id) is not None
    ):
        return None
    try:
        resolved: t.Any = state.definition.function.__globals__[base.id]
        for part in parts:
            resolved = getattr(resolved, part)
    except (KeyError, AttributeError):
        return None
    if isinstance(resolved, enum.Enum):
        return get_object_loader().identify_object(type(resolved)), resolved.name
    return None


def _check_arms_agree(state: _LoweringState, exposed: list[dict[str, _Reference]]) -> None:
    """Check that the arms bind the same kind of value under each name that leaves the branch."""
    first, second = exposed
    for name, reference in first.items():
        if isinstance(reference.contract, PortNamespaceDeclaration) != isinstance(
            second[name].contract, PortNamespaceDeclaration
        ):
            msg = (
                f'{state.key}: both branches must return the same outputs; '
                + f'`{name}` cannot mix a namespace with a scalar.'
            )
            raise GraphTypeCheckError(msg)


def _body_state_names(body: list[ast.stmt]) -> set[str]:
    """Return the state names a loop body assigns, at any nesting depth."""
    assigned: set[str] = set()
    for node in body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            assigned.add(node.targets[0].id)
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Tuple):
            # A `_` element discards its arm, so it never carries across iterations.
            assigned.update(elt.id for elt in node.targets[0].elts if isinstance(elt, ast.Name) and elt.id != '_')
        elif isinstance(node, ast.If):
            assigned.update(_body_state_names([*node.body, *node.orelse]))
        elif isinstance(node, (ast.While, ast.With)):
            assigned.update(_body_state_names(node.body))
    return assigned


def _lower_loop(state: _LoweringState, statement: ast.While) -> None:
    """Lower a while statement to a resumable loop control step."""
    body: list[ast.stmt] = list(statement.body)
    test: ast.expr = statement.test
    initial_predicate: StepId | None = None
    explicit_alias = False
    if isinstance(test, ast.Call):
        explicit_alias = _has_explicit_call_alias(state, test.func)
        test = _bind_call_condition(state, test=test)
        initial_predicate = state.resolve(test.id).step
        update = ast.Assign(targets=[ast.Name(id=test.id, ctx=ast.Store())], value=copy.deepcopy(statement.test))
        ast.copy_location(update, statement.test)
        ast.copy_location(update.targets[0], statement.test)
        body.append(update)
    if statement.orelse or not isinstance(test, ast.Name) or not state.has_name(test.id):
        msg = (
            'the loop runs again from one stored true/false value each pass and has no other exit; '
            + 'while loops need a named check and no else'
        )
        _reject(state, node=statement, reason=msg)
    condition = test.id
    assigned = _body_state_names(body)
    header: dict[str, _Reference] = {}
    initial = []
    for name in sorted(assigned):
        if not state.has_name(name):
            msg = (
                'loop state comes from enclosing names, so unknown names have nothing to start from; '
                + f'set {name!r} before the loop instead'
            )
            _reject(state, node=statement, reason=msg)
        source = state.resolve(name)
        declaration = source.boundary_declaration
        header[name] = source
        initial.append((name, declaration))
    if condition not in assigned:
        msg = 'without an update the loop never ends; ' + 'update the check inside the loop body instead'
        _reject(state, node=statement, reason=msg)
    # Validate feedback against the same contract used to lower the body.
    child = _lower_loop_body(state, body, header=header)
    body_spec = _lower_region_body(child, outputs={name: child.resolve(name) for name in header})
    step_id = state.allocate_step()
    label = _claim_call_label(state, f'loop_{len(state.steps) + 1}')
    if initial_predicate is not None and not explicit_alias:
        for index, step in enumerate(state.steps):
            if step.id == initial_predicate and isinstance(step, ProcessCall):
                initial_label = _claim_call_label(state, f'{label}_initial__{step.name}')
                state.steps[index] = replace(step, name=initial_label)
                break
    _wire_captures(state, step_id=step_id, children=(child,))
    loop = LoopControl(
        id=step_id,
        name=label,
        body=body_spec,
        condition_port=condition,
        initial_state=PortNamespaceDeclaration(fields=tuple(initial)),
    )
    state.steps.append(loop)
    for name, declaration in loop.output_declaration.fields:
        state.bind(name, _Reference(step_id, port=name, contract=declaration))


def _lower_loop_body(
    state: _LoweringState, body: list[ast.stmt], *, header: Mapping[str, _Reference]
) -> _LoweringState:
    """Lower the loop body against the contracts of its initial bindings."""
    child = state.child()
    for name, source in header.items():
        # Feedback replaces this input each iteration; imports of the initial wire must use a separate port.
        child.bind(name, child.capture(name, source))
    _lower_region_statements(child, body)
    return child


def _wire_captures(state: _LoweringState, *, step_id: StepId, children: tuple[_LoweringState, ...]) -> None:
    """Connect each region input port to the wire recorded when it was captured."""
    captures: dict[str, _Reference] = {}
    for child in children:
        for name, value in child.captures.items():
            previous = captures.setdefault(name, value)
            assert previous == value, 'shared region ports must capture the same wire'
    for name, value in captures.items():
        _wire(state, step_id, name, value, {})


def _has_explicit_call_alias(state: _LoweringState, target: ast.expr) -> bool:
    """Whether the predicate caller declares its own call-link name."""
    if isinstance(target, ast.Name):
        caller = state.find_caller(target.id)
        return caller is not None and caller.alias is not None
    if isinstance(target, ast.Call):
        receiver = _call_options_receiver(state, target.func)
        if receiver is not None:
            if target.args or any(keyword.arg == 'alias' for keyword in target.keywords):
                return True
            return _has_explicit_call_alias(state, receiver)
        if _is_partial_call(state, target) and target.args:
            return _has_explicit_call_alias(state, target.args[0])
    return False


def _bind_call_condition(state: _LoweringState, test: ast.Call) -> ast.Name:
    """Lower a call condition to a fresh binding."""
    name = 'condition'
    count = 2
    while state.has_name(name) or state.find_caller(name) is not None:
        name = f'condition_{count}'
        count += 1
    bound = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=test)
    ast.copy_location(bound, test)
    ast.copy_location(bound.targets[0], test)
    _lower_assignment(state, statement=bound)
    return ast.Name(id=name, ctx=ast.Load())


def _lower_region_body(state: _LoweringState, outputs: dict[str, _Reference]) -> GraphIR:
    """Build the nested graph template from the collected region state."""
    endpoints: dict[str, OutputTree] = {name: _endpoint_tree(value) for name, value in outputs.items()}
    return GraphIR(
        steps=tuple(state.steps),
        dependencies=_ordered_dependencies(state),
        outputs=endpoints,
        input_declaration=PortNamespaceDeclaration(fields=tuple(state.input_declarations.items())),
    )


def _split_dotted(expression: ast.expr) -> tuple[str, list[str]] | None:
    """Split a plain or dotted name into its base and attributes in lookup order."""
    node: ast.expr = expression
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.reverse()
    return node.id, parts


def _unshadowed_module_path(state: _LoweringState, expression: ast.expr) -> object:
    """Return the global a name or module attribute path resolves to, or `None` when shadowed or not a path.

    Attributes resolve only on modules, so an attribute of any other object returns `None`.
    """
    dotted: tuple[str, list[str]] | None = _split_dotted(expression)
    if dotted is None:
        return None
    base, parts = dotted
    if state.has_name(base) or base in state.locals or state.find_caller(base) is not None:
        return None
    target: object = state.definition.function.__globals__.get(base)
    for part in parts:
        if not inspect.ismodule(target):
            return None
        target = getattr(target, part, None)
    return target


def _call_options_receiver(state: _LoweringState, expression: ast.expr) -> ast.expr | None:
    """Recognize modifier syntax without intercepting a module's declaration."""
    if not isinstance(expression, ast.Attribute) or expression.attr != 'bind':
        return None
    if inspect.ismodule(_unshadowed_module_path(state, expression.value)):
        return None
    return expression.value


def _is_partial_call(state: _LoweringState, expression: ast.Call) -> bool:
    """Recognize bare `partial` syntax unless a different binding shadows it."""
    target = expression.func
    return (
        isinstance(target, ast.Name)
        and target.id == 'partial'
        and not state.has_name(target.id)
        and target.id not in state.locals
        and state.find_caller(target.id) is None
        and state.definition.function.__globals__.get(target.id, functools.partial) is functools.partial
    )


def _is_configured_call(state: _LoweringState, expression: ast.Call) -> bool:
    """Distinguish a caller configuration from a process invocation."""
    return _is_partial_call(state, expression) or _call_options_receiver(state, expression.func) is not None


def _bind_callable(state: _LoweringState, expression: ast.expr) -> _CallTarget:
    """Resolve the callee to IR before processing its call-site modifiers."""
    if isinstance(expression, ast.Call):
        if _is_partial_call(state, expression):
            return _bind_call_site_partial(state, expression)
        if (receiver := _call_options_receiver(state, expression.func)) is not None:
            if isinstance(receiver, ast.Call) and not _is_configured_call(state, receiver):
                _reject(state, node=receiver, reason='apply `bind()` before invoking the target')
            return _bind_call_site_options(state, _bind_callable(state, receiver), expression)

    namespace = state.definition.function.__globals__
    if isinstance(expression, ast.Name):
        base = expression.id
        parts: list[str] = []
    elif isinstance(expression, ast.Attribute) and (dotted := _split_dotted(expression)) is not None:
        base, parts = dotted
    else:
        msg = (
            'calls resolve by module-level name to importable declarations; '
            + 'call tasks and graphs by their plain names instead'
        )
        _reject(state, node=expression, reason=msg)
    if state.has_name(base) or base in state.locals:
        msg = (
            'a name cannot be both a wire and a declaration; '
            + f'{base!r} is also used as a result name; rename one of them instead'
        )
        _reject(state, node=expression, reason=msg)
    if (caller := state.find_caller(base)) is not None:
        if parts:
            _reject(state, node=expression, reason='invoke a configured caller or apply `bind()` or `partial()` to it')
        return caller
    label = '.'.join([base, *parts])
    handle = _resolve_dotted(state, expression, base=base, parts=parts, label=label) if parts else namespace.get(base)
    name = parts[-1] if parts else base
    if isinstance(handle, GraphHandle):
        callee = _lower_graph(
            handle.function, identifier=handle.identifier, stack=state.stack, lowered_graphs=state.lowered_graphs
        )
        return _CallTarget(name=name, callee=callee)
    if isinstance(handle, FunctionTaskHandle):
        return _CallTarget(name=name, callee=handle._task_spec, helper=handle.helper)
    if isinstance(handle, (CalcJobTaskHandle, WorkChainTaskHandle)):
        return _CallTarget(name=name, callee=handle._task_spec)
    if handle is None and label in vars(builtins):
        msg = (
            'built-ins run as plain Python with no record kept; '
            + f'built-in {label!r} cannot run here; wrap it in a task instead'
        )
        _reject(state, node=expression, reason=msg)
    if handle is None and label not in namespace:
        msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
        _reject(state, node=expression, reason=msg)
    msg = (
        'only registered declarations carry input and output contracts; '
        + f'unregistered call {label!r}; add `@task` or `@graph` above it instead'
    )
    _reject(state, node=expression, reason=msg)


def _resolve_dotted(state: _LoweringState, expression: ast.expr, *, base: str, parts: list[str], label: str) -> object:
    """Resolve a dotted declaration starting from a module in the global scope."""
    target = state.definition.function.__globals__.get(base)
    if target is None:
        msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
        _reject(state, node=expression, reason=msg)
    for index, attr in enumerate(parts):
        if (
            attr == 'bind'
            and index == len(parts) - 1
            and isinstance(target, (GraphHandle, FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle))
        ):
            _reject(state, node=expression, reason='invoke the configured caller or assign it to a name')
        if index == 0 and not inspect.ismodule(target):
            msg = (
                'calls resolve through modules to registered declarations; '
                + f'{base!r} is not a module; import the module instead'
            )
            _reject(state, node=expression, reason=msg)
        target = getattr(target, attr, None)
        if target is None:
            msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
            _reject(state, node=expression, reason=msg)
    return target


def _bind_call_site_options(state: _LoweringState, receiver: _CallTarget, source: ast.Call) -> _CallTarget:
    """Record literal options without claiming a call label."""
    order = ('alias', 'catch')
    if len(source.args) > len(order):
        _reject(state, node=source, reason='`bind()` accepts at most two positional arguments: alias, catch')
    for argument in source.args:
        if isinstance(argument, ast.Starred):
            _reject(state, node=argument, reason='`bind()` does not support positional unpacking')
    options: dict[str, ast.expr] = dict(zip(order, source.args))
    for keyword in source.keywords:
        option = keyword.arg
        if option not in order:
            _reject(state, node=keyword, reason='`bind()` accepts only explicit `alias` and `catch` keywords')
        if option in options:
            _reject(state, node=keyword, reason=f'duplicate `bind()` option {option!r}')
        options[option] = keyword.value
    for option, argument in options.items():
        if option == 'alias':
            if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
                _reject(state, node=argument, reason='`alias` requires a literal string name')
            name = argument.value
            try:
                validate_link_label(name)
            except ValueError as exception:
                _reject(state, node=argument, reason=f'invalid call-site name {name!r}: {exception}')
            receiver = replace(receiver, alias=(name, source))
        else:
            if not isinstance(argument, ast.Constant) or not isinstance(argument.value, bool):
                _reject(state, node=argument, reason='`catch` requires a literal boolean')
            receiver = replace(receiver, catch=argument.value)
    return receiver


def _bind_call_site_partial(state: _LoweringState, source: ast.Call) -> _CallTarget:
    """Lower fixed inputs in the current scope without invoking the configured caller."""
    if len(source.args) != 1 or isinstance(source.args[0], ast.Starred):
        _reject(state, node=source, reason='`partial()` requires one positional target and fixed inputs by keyword')
    if not source.keywords or any(keyword.arg is None for keyword in source.keywords):
        _reject(state, node=source, reason='`partial()` requires at least one explicit keyword input')
    target = source.args[0]
    if isinstance(target, ast.Call) and not _is_configured_call(state, target):
        _reject(state, node=target, reason='apply `partial()` before invoking the target')
    receiver = _bind_callable(state, target)
    inputs = receiver.callee.input_declaration
    name = receiver.alias[0] if receiver.alias is not None else receiver.name
    values = dict(_call_inputs(state, name=name, inputs=inputs, keywords=source.keywords))
    values = {path: value for path, value in values.items() if value is not None}
    if not values:
        _reject(state, node=source, reason='`partial()` requires at least one fixed input')
    fixed = dict(receiver.fixed_inputs)
    _check_fixed_inputs(state, source, inputs=inputs, fixed=fixed, values=values)
    for path, value in values.items():
        fixed[path] = state.scoped_reference(value) if isinstance(value, _Reference) else value
    return replace(receiver, fixed_inputs=tuple(fixed.items()))


def _check_fixed_inputs(
    state: _LoweringState,
    source: ast.Call,
    *,
    inputs: PortNamespaceDeclaration,
    fixed: Mapping[str, _FixedInput],
    values: Mapping[str, _CallInput],
) -> None:
    """Reject overlapping values, allowing disjoint leaves of a spelled-out namespace."""
    for path, value in values.items():
        for bound, previous in fixed.items():
            if not (path == bound or path.startswith(f'{bound}.') or bound.startswith(f'{path}.')):
                continue
            namespace = isinstance(value, dict) and isinstance(declaration_at(inputs, path), PortNamespaceDeclaration)
            bound_namespace = isinstance(previous, dict) and isinstance(
                declaration_at(inputs, bound), PortNamespaceDeclaration
            )
            if path == bound:
                if namespace and bound_namespace:
                    continue
            elif (path.startswith(f'{bound}.') and bound_namespace) or (bound.startswith(f'{path}.') and namespace):
                continue
            _reject(state, node=source, reason=f'input {path!r} is already fixed by `partial()`')


def _claim_call_label(state: _LoweringState, name: str, *, alias_source: ast.Call | None = None) -> str:
    """Reserve an unused provenance call-link label, independently of step identity."""
    if alias_source is not None:
        if name in state.used_call_labels:
            _reject(state, node=alias_source, reason=f'call-site name {name!r} is already in use')
        state.used_call_labels.add(name)
        return name
    index = state.call_label_counts.get(name, 0) + 1
    label = name if index == 1 else f'{name}_{index}'
    while label in state.used_call_labels:
        index += 1
        label = f'{name}_{index}'
    state.call_label_counts[name] = index
    state.used_call_labels.add(label)
    return label


def _wired_type(argument: _CallInput) -> type | None:
    """Find the stored type of an argument, if it is unambiguous."""
    if argument is None or isinstance(argument, dict):
        return None
    value_type = argument.value_type if isinstance(argument, _Reference) else LeafType(types=(type(argument.value),))
    if not isinstance(value_type, LeafType) or not value_type.types:
        return None
    mapped = [_node_type(kind) for kind in value_type.types]
    mapped = [kind for kind in mapped if kind is not None and kind is not type(None)]
    return mapped[0] if len(mapped) == 1 else None


def _unconvertible_node_types(value_type: ValueType, *, top: bool = True) -> tuple[type[Data], ...]:
    """Return the node types of a value that stay nodes after `from_aiida_type` converts its top-level node."""
    if isinstance(value_type, NamespaceType):
        found = [kind for _, field in value_type.fields for kind in _unconvertible_node_types(field, top=False)]
    else:
        found = [
            kind
            for kind in value_type.types or ()
            if issubclass(kind, Data) and not (top and issubclass(kind, tuple(_NATIVE_TYPES)))
        ]
        if value_type.element is not None:
            found.extend(_unconvertible_node_types(value_type.element, top=False))
    return tuple(dict.fromkeys(found))


def _check_helper_generic_inputs(spec: TaskIR, arguments: Mapping[str, _CallInput]) -> None:
    """Reject a node bound to a generic helper parameter when the node has no plain Python value.

    A helper call converts every node bound to a `TypeVar` parameter to its plain Python value, so the
    `TypeVar` resolves to a plain type and the helper result stays a plain value.
    """
    for names in spec.typevar_inputs.values():
        for name in names:
            argument = arguments.get(name)
            if not isinstance(argument, _Reference):
                continue
            if stored := _unconvertible_node_types(argument.value_type):
                kinds = ', '.join(f'`{kind.__name__}`' for kind in stored)
                msg = (
                    f'helper `{spec.identifier}` takes {kinds} for the generic parameter `{name}`, but a generic '
                    f'helper parameter receives a plain Python value and {kinds} has no plain counterpart; '
                    f'annotate `{name}` with {kinds}, or drop `helper=True` to run `{spec.identifier}` as a task.'
                )
                raise GraphTypeCheckError(msg)


def _solved_spec(spec: TaskIR, arguments: Mapping[str, _CallInput]) -> TaskIR:
    """Solve a generic result from the types of the supplied arguments."""
    output_var = spec.typevar_output
    result_port = spec.result_port
    if output_var is None or not result_port:
        return spec
    kinds: list[type] = []
    tainted = False
    for name in spec.typevar_inputs.get(output_var, []):
        if name not in arguments:
            continue
        kind = _wired_type(arguments[name])
        if kind is None:
            tainted = True
        else:
            kinds.append(kind)
    if tainted or not kinds or any(kind != kinds[0] for kind in kinds):
        return spec
    merged = dict(spec.declared_outputs.fields)
    merged[result_port] = LeafPortDeclaration(types=(kinds[0],))
    narrowed = PortNamespaceDeclaration(fields=tuple(merged.items()))
    return replace(spec, declared_outputs=narrowed)


def _lower_process_call(state: _LoweringState, source: ast.Call) -> _Reference:
    """Add a process step after lowering the expressions that supply its inputs."""
    if state.deferred is not None:
        msg = (
            'deferred operands and branches run only when selected, so a call inside one would '
            + 'speculatively dispatch a child process; bind the call on its own line first '
            + 'and use its result here instead'
        )
        _reject(state, node=state.deferred, reason=msg)
    if _is_parallel_map(state, source.func):
        return _lower_parallel_map(state, source)
    caller = _bind_callable(state, source.func)
    target = caller.callee
    if caller.catch and (not isinstance(target, TaskIR) or not target.exit_codes):
        _reject(state, node=source, reason='`catch=True` requires a task with declared failures')
    name, alias_source = caller.alias if caller.alias is not None else (caller.name, None)
    inputs = target.input_declaration
    fixed = dict(caller.fixed_inputs)
    keywords = _bind_positional(state, expression=source, name=name, inputs=inputs, fixed=fixed)
    step_id = state.allocate_step()
    label = _claim_call_label(state, name, alias_source=alias_source)
    supplied = dict(_call_inputs(state, name=name, inputs=inputs, keywords=keywords))
    _check_fixed_inputs(state, source, inputs=inputs, fixed=fixed, values=supplied)
    values = {
        path: state.import_wire(value) if isinstance(value, _ScopedReference) else value
        for path, value in fixed.items()
    }
    values.update(supplied)
    given: dict[str, _CapturedValue] = {}
    for path, argument in values.items():
        if isinstance(argument, dict):
            _place(given, path, copy.deepcopy(argument))
        elif argument is not None:
            _wire(state, step_id, path, argument, given)
    assert state.order is not None
    state.order.before(step_id, dependencies=state.dependencies)
    runtime_paths = target.runtime_input_paths() if isinstance(target, TaskIR) else frozenset()
    if missing := _missing_required_inputs(inputs, values, runtime_paths=runtime_paths):
        msg = (
            'required inputs must be wired before the graph is stored; '
            + f'task {name!r} is missing required inputs: {missing}; pass them as call arguments'
        )
        _reject(state, node=source, reason=msg)
    if caller.helper:
        assert isinstance(target, TaskIR)
        _check_helper_generic_inputs(target, values)
        helper = HelperCall(id=step_id, name=label, inputs=given, spec=_solved_spec(target, values))
        state.steps.append(helper)
        result_type = helper.output_type.select('result')
        assert isinstance(result_type, LeafType)
        return _Reference(step_id, port='result', contract=result_type)
    if isinstance(target, TaskIR):
        call = TaskCall(
            id=step_id,
            name=label,
            inputs=given,
            spec=_solved_spec(target, values),
            catch=caller.catch,
            parallel=state.dataflow_block is not None,
        )
        state.steps.append(call)
        return _Reference(step_id, port=call.result_port, contract=call.result_declaration)
    state.steps.append(GraphCall(id=step_id, name=label, inputs=given, body=target))
    return _Reference(step_id, port=target.result_port, contract=target.result_declaration)


def _is_parallel_map(state: _LoweringState, expression: ast.expr) -> bool:
    """Return whether an unshadowed call target resolves to the `parallel_map` authoring operation."""
    return _unshadowed_module_path(state, expression) is parallel_map


def _lower_parallel_map(state: _LoweringState, source: ast.Call) -> _Reference:
    """Add a map step applying one unary task or graph to every member of a collection."""
    func, values = _bind_parallel_map_arguments(state, source)
    caller = _bind_parallel_map_callable(state, func)
    if (reason := MapCall.callee_shape_error(caller.callee, f'`{caller.name}`')) is not None:
        _reject(state, node=func, reason=reason)
    step_id = state.allocate_step()
    label = _claim_call_label(state, f'map_{caller.name}')
    collection = _lower_value(state, values)
    container, kind = _check_parallel_map_collection(state, node=values, value=collection)
    native_result = False
    if kind in (list, dict, List, Dict):
        # A native collection exposes a native result only for a native return; an ORM-valued
        # return keeps the owned result, and a mixed or undeclared return cannot be inferred.
        return_kind, _ = _callee_return(caller.callee)
        if return_kind == 'mixed':
            msg = (
                f'maps over a native collection expose one result kind, so `{caller.name}` cannot return '
                + 'a mix of native values and ORM nodes; declare one return kind or map over an owned container instead'
            )
            _reject(state, node=func, reason=msg)
        if return_kind == 'unresolved':
            msg = (
                f'maps over a native collection infer the result from the declared return of `{caller.name}`, '
                + 'which is not declared as a native or ORM type; '
                + 'annotate its return or map over an owned container instead'
            )
            _reject(state, node=func, reason=msg)
        native_result = return_kind == 'native'
    elif issubclass(kind, container.result_type):
        _check_owned_member_return(state, node=func, caller=caller)
    _wire(state, step_id, 'collection', collection, {})
    assert state.order is not None
    state.order.before(step_id, dependencies=state.dependencies)
    step = MapCall(
        id=step_id,
        name=label,
        callee=caller.callee,
        container=container,
        native_result=native_result,
        parallel=state.dataflow_block is not None,
    )
    state.steps.append(step)
    return _Reference(step_id, port='result', contract=step.output_declaration.select('result'))


def _bind_parallel_map_arguments(state: _LoweringState, source: ast.Call) -> tuple[ast.expr, ast.expr]:
    """Bind `parallel_map(func, values)` arguments positionally or by keyword, like a Python call."""
    parameters = ('func', 'values')
    if len(source.args) > len(parameters) or any(isinstance(argument, ast.Starred) for argument in source.args):
        msg = 'maps apply one callable to one collection; call `parallel_map(func, values)` instead'
        _reject(state, node=source, reason=msg)
    bound: dict[str, ast.expr] = dict(zip(parameters, source.args))
    for keyword in source.keywords:
        if keyword.arg is None:
            msg = 'inputs wire by name, so spreading hides which is which; pass `func` and `values` explicitly instead'
            _reject(state, node=keyword, reason=msg)
        if keyword.arg not in parameters:
            msg = f'`parallel_map` takes `func` and `values`, not `{keyword.arg}`; call `parallel_map(func, values)`'
            _reject(state, node=keyword, reason=msg)
        if keyword.arg in bound:
            msg = f'`{keyword.arg}` is given twice, positionally and by keyword; pass it once instead'
            _reject(state, node=keyword, reason=msg)
        bound[keyword.arg] = keyword.value
    if missing := [name for name in parameters if name not in bound]:
        names = ', '.join(f'`{name}`' for name in missing)
        msg = f'maps apply one callable to one collection, and {names} is missing; call `parallel_map(func, values)`'
        _reject(state, node=source, reason=msg)
    return bound['func'], bound['values']


def _bind_parallel_map_callable(state: _LoweringState, expression: ast.expr) -> _CallTarget:
    """Resolve the mapped declaration with the rules of a direct call, rejecting call-site options."""
    if not isinstance(expression, (ast.Name, ast.Attribute)):
        msg = 'maps apply a registered declaration per element; pass a `@task` or `@graph` by name instead.'
        _reject(state, node=expression, reason=msg)
    caller = _bind_callable(state, expression)
    if caller.helper:
        msg = (
            'helpers run as plain Python without a child process, so maps cannot dispatch them; '
            + f'map `{caller.name}` as a task without `helper=True` instead'
        )
        _reject(state, node=expression, reason=msg)
    if caller.alias is not None or caller.catch or caller.fixed_inputs:
        msg = (
            'maps name their items after the mapped declaration and wire only the element; '
            + 'pass the `@task` or `@graph` itself, without `bind()` or `partial()`, instead'
        )
        _reject(state, node=expression, reason=msg)
    callee = caller.callee
    if isinstance(callee, TaskIR) and issubclass(callee.process_class, CalcJob):
        address = f"{{'map_<graph>': {{'{caller.name}': {{...}}}}}}"
        msg = (
            f'`CalcJob` tasks declare execution inputs and several outputs, so `{caller.name}` is not unary; '
            + 'wrap the call in a `@graph` with one input and map that graph, '
            + f'configuring the call under `runtime_config={address}` instead'
        )
        _reject(state, node=expression, reason=msg)
    return caller


def _check_parallel_map_collection(state: _LoweringState, *, node: ast.AST, value: _Value) -> tuple[MapContainer, type]:
    """Return the container kind and declared class of a collection wire, rejecting any other value."""
    if not isinstance(value, _Reference) or not isinstance(value.contract, LeafPortDeclaration):
        msg = (
            f'maps iterate a stored collection, and {_unstored_collection_reason(value)}; '
            + 'pass a `list[T]`, `dict[str, T]`, `DataList`, or `DataDict` graph input or task output instead'
        )
        _reject(state, node=node, reason=msg)
    if value.contract.is_union:
        msg = (
            'maps check every member against one collection contract, so a union of whole collections, '
            + 'including an optional one, cannot drive them; '
            + 'annotate a single collection type or normalize the value in a task before mapping instead'
        )
        _reject(state, node=node, reason=msg)
    if (matched := _collection_container(value.contract.types or ())) is None:
        msg = (
            'maps iterate collections element by element, so the collection contract must name its kind; '
            + 'annotate the collection as `list[T]`, `dict[str, T]`, `DataList`, or `DataDict` instead'
        )
        _reject(state, node=node, reason=msg)
    container, kind = matched
    if value.contract.element is None and not issubclass(kind, container.result_type):
        msg = (
            'native members are checked against the mapped input only through their declared type, '
            + 'so an unparameterized native collection would feed them unchecked; '
            + 'annotate the collection as `list[T]` or `dict[str, T]` instead'
        )
        _reject(state, node=node, reason=msg)
    return container, kind


def _collection_container(kinds: tuple[type, ...]) -> tuple[MapContainer, type] | None:
    """Return the container kind and class of a single collection type, or `None` for any other contract."""
    if len(kinds) != 1 or not isinstance(kind := kinds[0], type):
        return None
    for container in MapContainer:
        if issubclass(kind, container.collection_types):
            return container, kind
    return None


def _unstored_collection_reason(value: _Value) -> str:
    """Return why a literal, plain value, or namespace cannot drive a map."""
    if isinstance(value, _Reference) and not isinstance(value.contract, LeafType):
        return 'a namespace holds several values'
    return 'literals, expression results, and helper results are plain values'


def _check_owned_member_return(state: _LoweringState, *, node: ast.AST, caller: _CallTarget) -> None:
    """Reject a graph mapped over an owned container when it returns its input member unchanged."""
    callee, name = caller.callee, caller.name
    if not isinstance(callee, GraphIR):
        return
    if (passed := _passed_through_input(callee, callee.outputs[callee.result_port])) is None:
        return
    msg = (
        '`DataList` and `DataDict` members stay owned by their container, and processes cannot return one; '
        + f'`{name}` returns its input `{passed}` unchanged; '
        + 'compute a new value in the graph, or map over a `list[T]` or `dict[str, T]` instead'
    )
    _reject(state, node=node, reason=msg)


def _passed_through_input(body: GraphIR, tree: OutputTree | None) -> str | None:
    """Return the graph input an output returns unchanged, following nested graph calls."""
    if not isinstance(tree, Endpoint):
        return None
    if tree.step is None:
        return tree.port
    step = body.step(tree.step)
    if not isinstance(step, GraphCall):
        return None
    inner = _passed_through_input(step.body, step.body.outputs.get(tree.port))
    return next(
        (
            edge.source_port
            for edge in body.dependencies
            if isinstance(edge, Dependency)
            and edge.source is Source.GRAPH_INPUT
            and edge.target == step.id
            and edge.target_port == inner
        ),
        None,
    )


def _bind_positional(
    state: _LoweringState,
    expression: ast.Call,
    name: str,
    inputs: PortNamespaceDeclaration,
    *,
    fixed: Mapping[str, _FixedInput],
) -> list[ast.keyword]:
    """Bind positional arguments to the remaining inputs in declared order."""
    if not expression.args:
        keywords = list(expression.keywords)
    else:
        order = [field for field, _ in inputs.fields if field not in fixed]
        if len(expression.args) > len(order):
            msg = (
                'positional arguments follow declared input order, so extras map to nothing; '
                + f'too many positional arguments for `{name}`; drop the extras'
            )
            _reject(state, node=expression, reason=msg)
        keywords = [ast.keyword(arg=field, value=arg) for field, arg in zip(order, expression.args)]
        keywords.extend(expression.keywords)
    if any(keyword.arg is None for keyword in keywords):
        keywords = _spread_keywords(state, expression=expression, name=name, inputs=inputs, keywords=keywords)
    return keywords


def _is_namespace_reference(expression: ast.expr) -> bool:
    """Recognize existing names and static field paths without lowering computations."""
    if isinstance(expression, ast.Name):
        return True
    if isinstance(expression, ast.Attribute):
        return _is_namespace_reference(expression.value)
    if isinstance(expression, ast.Subscript) and isinstance(expression.slice, ast.Constant):
        return isinstance(expression.slice.value, str) and _is_namespace_reference(expression.value)
    return False


def _spread_keywords(
    state: _LoweringState,
    *,
    expression: ast.Call,
    name: str,
    inputs: PortNamespaceDeclaration,
    keywords: list[ast.keyword],
) -> list[ast.keyword]:
    """Expand `**bundle` against the target contract, resolving each field exactly once."""
    explicit = {keyword.arg for keyword in keywords if keyword.arg is not None}
    spread_at: dict[str, str] = {}
    expanded: list[ast.keyword] = []
    for keyword in keywords:
        if keyword.arg is not None:
            expanded.append(keyword)
            continue
        label = keyword.value.id if isinstance(keyword.value, ast.Name) else '<value>'
        reference = _lower_value(state, keyword.value) if _is_namespace_reference(keyword.value) else None
        if not isinstance(reference, _Reference) or not isinstance(reference.contract, PortNamespaceDeclaration):
            msg = (
                'spreading copies a whole namespace wire by wire, so only a namespace-typed name spreads; '
                + f'`{label}` is not a namespace; wire its ports one by one instead'
            )
            _reject(state, node=keyword, reason=msg)
        declaration = reference.contract
        for field_name, _ in declaration.fields:
            if not any(field_name == target for target, _ in inputs.fields):
                msg = (
                    f'`**{label}` field `{field_name}` matches no input of `{name}`; '
                    + 'spread a namespace matching the task inputs instead'
                )
                _reject(state, node=keyword, reason=msg)
        provides = {field_name for field_name, _ in declaration.fields}
        for field_name, _ in inputs.fields:
            if field_name not in provides:
                continue
            if field_name in explicit:
                msg = f'`{field_name}` is given twice, explicitly and through `**{label}`; ' + 'pass it once instead'
                _reject(state, node=keyword, reason=msg)
            if field_name in spread_at:
                msg = (
                    f'`{field_name}` is given twice, through `**{spread_at[field_name]}` and `**{label}`; '
                    + 'pass it once instead'
                )
                _reject(state, node=keyword, reason=msg)
            spread = ast.keyword(
                arg=field_name,
                value=ast.Attribute(value=keyword.value, attr=field_name, ctx=ast.Load()),
            )
            ast.copy_location(spread, keyword)
            ast.copy_location(spread.value, keyword)
            spread_at[field_name] = label
            expanded.append(spread)
    return expanded


def _call_inputs(
    state: _LoweringState,
    *,
    name: str,
    inputs: PortNamespaceDeclaration,
    keywords: list[ast.keyword],
) -> Iterator[tuple[str, _CallInput]]:
    """Lower arguments in source order against the target's port declarations."""
    seen: set[str] = set()
    for keyword in keywords:
        port = keyword.arg
        assert port is not None
        if port in seen:
            msg = 'one port takes one value; ' + f'duplicate input {port!r}; pass it once'
            _reject(state, node=keyword, reason=msg)
        seen.add(port)
        try:
            declaration = inputs.select(port)
        except KeyError:
            msg = (
                'calls wire against declared contracts; '
                + f'{port!r} is not an input of {name!r}; check the spelling instead'
            )
            _reject(state, node=keyword, reason=msg)
        yield from _lower_input(state, path=port, expression=keyword.value, declaration=declaration)


def _covered_by_runtime(path: str, runtime_paths: frozenset[str]) -> bool:
    """Return whether an unwired input path sits at or beneath a runtime prefix."""
    return any(path == prefix or path.startswith(f'{prefix}.') for prefix in runtime_paths)


def _missing_required_inputs(
    declaration: PortNamespaceDeclaration,
    arguments: Mapping[str, _CallInput],
    prefix: str = '',
    *,
    runtime_paths: frozenset[str] = frozenset(),
) -> list[str]:
    """Check that all required ports have an argument.

    Unwired configuration-capable inputs stay buildable: explicit wiring owns an
    input, otherwise an externally bindable one may arrive through `runtime_config`.
    """
    missing: list[str] = []
    for name, child in declaration.fields:
        path = f'{prefix}.{name}' if prefix else name
        if _covered_by_runtime(path, runtime_paths):
            continue
        if isinstance(child, PortNamespaceDeclaration):
            # A dictionary display binds fields separately, unlike an expression supplying the whole namespace.
            if not isinstance(arguments.get(path), _Reference):
                missing.extend(_missing_required_inputs(child, arguments, prefix=path, runtime_paths=runtime_paths))
        elif child.required and arguments.get(path) is None:
            missing.append(path)
    return missing


def _wire(
    state: _LoweringState,
    step_id: StepId,
    port: str,
    value: _Value,
    given: dict[str, _CapturedValue],
) -> None:
    """Store a literal input or add a value dependency from a graph input or step output."""
    if isinstance(value, Literal):
        _place(given, port, value.value)
    else:
        source = Source.GRAPH_INPUT if value.step is None else value.step
        state.dependencies.append(Dependency(source, target=step_id, source_port=value.port, target_port=port))


def _lower_input(
    state: _LoweringState, *, path: str, expression: ast.expr, declaration: PortDeclaration
) -> Iterator[tuple[str, _CallInput]]:
    """Resolve a leaf or expand dictionary syntax for a declared input namespace.

    An explicit `None` means absent unless the contract accepts it, so dropped
    `None` literals read as not provided.
    """
    if isinstance(expression, ast.Constant) and expression.value is None and _drops_none_value(declaration):
        yield path, None
        return
    if isinstance(expression, ast.Dict) and isinstance(declaration, PortNamespaceDeclaration):
        yield path, {}
        seen: set[str] = set()
        for key, value in zip(expression.keys, expression.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                msg = (
                    'dictionary syntax for fixed namespaces must be known before anything runs; '
                    + 'namespace keys must be string literals without unpacking; compute dynamic keys in tasks'
                )
                _reject(state, node=expression, reason=msg)
            name: str = key.value
            if name in seen:
                msg = 'one port takes one value; ' + f'duplicate input {name!r}; pass it once'
                _reject(state, node=expression, reason=msg)
            try:
                child = declaration.select(name)
            except KeyError:
                msg = (
                    'namespaces wire against declared contracts; '
                    + f'{name!r} is not a declared name here; check the spelling instead'
                )
                _reject(state, node=expression, reason=msg)
            seen.add(name)
            yield from _lower_input(state, path=f'{path}.{name}', expression=value, declaration=child)
        return
    if isinstance(expression, ast.Dict):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
            yield path, _lower_value(state, expression, allow_call=True)
            return
        try:
            checked = json_default(value)
        except GraphTypeCheckError:
            msg = (
                'stored inputs only hold finite JSON values; dictionary values must be finite JSON, '
                + 'so compute non-finite values in tasks instead'
            )
            _reject(state, node=expression, reason=msg)
        assert isinstance(checked, dict)
        yield path, checked
        return
    yield path, _lower_value(state, expression, allow_call=True)


def _lower_operand(
    state: _LoweringState, inputs: _ExpressionInputs, expression: ast.expr, *, allow_call: bool = True
) -> _Operand:
    return inputs.read(state, _lower_expression(state, inputs, expression, allow_call=allow_call))


_COMPARISON_SYNTAX: t.Final = {
    ast.Lt: ComparisonOperator.LT,
    ast.LtE: ComparisonOperator.LTE,
    ast.Gt: ComparisonOperator.GT,
    ast.GtE: ComparisonOperator.GTE,
    ast.Eq: ComparisonOperator.EQ,
    ast.NotEq: ComparisonOperator.NE,
    ast.Is: ComparisonOperator.IS,
    ast.IsNot: ComparisonOperator.IS_NOT,
}


def _lower_python_operator(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.BinOp | ast.UnaryOp | ast.Compare
) -> _Operand:
    """Lower binary, unary, comparison, and chained comparison syntax."""
    inputs.reserve(state)
    try:
        if isinstance(source, ast.BinOp):
            binary_operators: dict[type[ast.operator], BinaryOperator] = {
                ast.Add: BinaryOperator.ADD,
                ast.Sub: BinaryOperator.SUBTRACT,
                ast.Mult: BinaryOperator.MULTIPLY,
                ast.FloorDiv: BinaryOperator.FLOOR_DIVIDE,
                ast.Mod: BinaryOperator.MODULO,
                ast.Div: BinaryOperator.TRUE_DIVIDE,
                ast.Pow: BinaryOperator.POWER,
                ast.BitAnd: BinaryOperator.BIT_AND,
                ast.BitOr: BinaryOperator.BIT_OR,
                ast.BitXor: BinaryOperator.BIT_XOR,
                ast.LShift: BinaryOperator.LSHIFT,
                ast.RShift: BinaryOperator.RSHIFT,
            }
            if isinstance(source.op, ast.MatMult):
                msg = 'matrix multiplication is not supported in graph expressions; compute it in a task instead'
                _reject(state, node=source, reason=msg)
            if (operation := binary_operators.get(type(source.op))) is None:
                _reject(state, node=source, reason=_unsupported_reason(source))
            left = _lower_operand(state, inputs, source.left)
            right = _lower_operand(state, inputs, source.right)
            return _Operand(
                lambda resolve: BinaryOperation(operation=operation, left=resolve(left), right=resolve(right)),
                infer_arithmetic_type(operation, left.value_type, right.value_type),
            )
        if isinstance(source, ast.UnaryOp):
            if isinstance(source.op, ast.Not):
                operand = _lower_operand(state, inputs, source.operand)
                return _Operand(
                    lambda resolve: NotOperation(operand=resolve(operand)), infer_not_type(operand.value_type)
                )
            unary_operators: dict[type[ast.unaryop], UnaryOperator] = {
                ast.UAdd: UnaryOperator.POS,
                ast.USub: UnaryOperator.NEG,
            }
            if (unary := unary_operators.get(type(source.op))) is None:
                _reject(state, node=source, reason=_unsupported_reason(source))
            operand = _lower_operand(state, inputs, source.operand)
            return _Operand(
                lambda resolve: UnaryOperation(operation=unary, operand=resolve(operand)),
                infer_unary_type(unary, operand.value_type),
            )
        if len(source.ops) > 1:
            return _lower_chained_comparison(state, inputs, source)
        if isinstance(source.ops[0], (ast.In, ast.NotIn)):
            left = _lower_operand(state, inputs, source.left)
            right = _lower_operand(state, inputs, source.comparators[0])
            check = _application('membership', (left, right))
            if isinstance(source.ops[0], ast.NotIn):
                return _Operand(lambda resolve: NotOperation(operand=resolve(check)), check.value_type)
            return check
        if isinstance(source.ops[0], (ast.Is, ast.IsNot)):
            if (member := _lower_enum_test(state, inputs, source)) is not None:
                return member
        if (comparison := _COMPARISON_SYNTAX.get(type(source.ops[0]))) is None:
            _reject(state, node=source, reason=_unsupported_reason(source))
        left = _lower_operand(state, inputs, source.left)
        right = _lower_operand(state, inputs, source.comparators[0])
        return _Operand(
            lambda resolve: Comparison(operation=comparison, left=resolve(left), right=resolve(right)),
            infer_comparison_type(comparison, left.value_type, right.value_type),
        )
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))


def _lower_enum_test(state: _LoweringState, inputs: _ExpressionInputs, source: ast.Compare) -> _Operand | None:
    if (match := _match_member_test(state, source)) is None:
        return None
    operand, operation, (identifier, member) = match
    value = _lower_operand(state, inputs, operand)
    text = LeafType(types=(str,))
    test = _application(
        'enum_test', (value, _Operand(Literal(value=identifier), text), _Operand(Literal(value=member), text))
    )
    return (
        test
        if operation is ComparisonOperator.IS
        else _Operand(lambda resolve: NotOperation(operand=resolve(test)), test.value_type)
    )


def _lower_chained_comparison(state: _LoweringState, inputs: _ExpressionInputs, source: ast.Compare) -> _Operand:
    """Lower a chain, permitting process calls only in the first two operands."""
    operations: list[ComparisonOperator] = []
    for operation in source.ops:
        if (comparison := _COMPARISON_SYNTAX.get(type(operation))) is None or isinstance(
            operation, (ast.Is, ast.IsNot)
        ):
            msg = 'chained comparisons support ordering and equality only; compare two values at a time instead'
            _reject(state, node=source, reason=msg)
        operations.append(comparison)
    deferred = replace(state, deferred=state.deferred or source)
    operands = tuple(
        _lower_operand(state if index < 2 else deferred, inputs, operand)
        for index, operand in enumerate((source.left, *source.comparators))
    )
    for index, comparison in enumerate(operations):
        infer_comparison_type(comparison, operands[index].value_type, operands[index + 1].value_type)
    return _Operand(
        lambda resolve: ComparisonChain(operations=tuple(operations), operands=tuple(map(resolve, operands))),
        LeafType(types=(bool,)),
    )


def _lower_boolop(state: _LoweringState, inputs: _ExpressionInputs, source: ast.BoolOp) -> _Operand:
    """Lower `and`/`or` left-associatively, keeping every deferred side pure."""
    inputs.reserve(state)
    operation = BooleanOperator.AND if isinstance(source.op, ast.And) else BooleanOperator.OR
    deferred = replace(state, deferred=state.deferred or source)
    try:
        operands = [
            _lower_operand(state if index == 0 else deferred, inputs, value)
            for index, value in enumerate(source.values)
        ]
        for operand in operands:
            infer_not_type(operand.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))

    def build(resolve: _ResolveOperand) -> ValueExpr:
        combined = resolve(operands[0])
        for following in operands[1:]:
            combined = BooleanOperation(operation=operation, left=combined, right=resolve(following))
        return combined

    return _Operand(build, LeafType(types=(bool,)))


def _lower_ifexp(state: _LoweringState, inputs: _ExpressionInputs, source: ast.IfExp) -> _Operand:
    """Lower a ternary, allowing process calls in the condition but not the branches."""
    inputs.reserve(state)
    try:
        condition = _lower_operand(state, inputs, source.test)
        body = _lower_operand(replace(state, deferred=state.deferred or source.body), inputs, source.body)
        orelse = _lower_operand(replace(state, deferred=state.deferred or source.orelse), inputs, source.orelse)
        value_type = infer_conditional_type(condition.value_type, body.value_type, orelse.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return _Operand(
        lambda resolve: Conditional(condition=resolve(condition), body=resolve(body), orelse=resolve(orelse)),
        value_type,
    )


def _application(name: str, operands: tuple[_Operand, ...]) -> _Operand:
    return _Operand(
        lambda resolve: Application(name=name, operands=tuple(map(resolve, operands))),
        operation_spec(name).infer(tuple(item.value_type for item in operands)),
    )


def _lower_call_expression(state: _LoweringState, inputs: _ExpressionInputs, source: ast.Call) -> _Reference | _Operand:
    if _is_partial_call(state, source):
        _reject(state, node=source, reason='invoke the configured caller or assign it to a name')
    target = source.func
    scope = state.definition.function.__globals__
    candidate: object = None
    if (
        isinstance(target, ast.Name)
        and not state.has_name(target.id)
        and target.id not in state.locals
        and state.find_caller(target.id) is None
    ):
        candidate = scope.get(target.id, getattr(builtins, target.id, None))
    elif (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and not state.has_name(target.value.id)
        and target.value.id not in state.locals
        and state.find_caller(target.value.id) is None
        and scope.get(target.value.id) is builtins
    ):
        candidate = getattr(builtins, target.attr, None)
    if (operation := builtin_operation(candidate)) is not None:
        if source.keywords or any(isinstance(item, ast.Starred) for item in source.args):
            _reject(
                state, node=source, reason='builtin calls in graph expressions require explicit positional arguments'
            )
        inputs.reserve(state)
        try:
            return _application(operation, tuple(_lower_operand(state, inputs, item) for item in source.args))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))
    if isinstance(source.func, ast.Attribute):
        parent = source.func.value
        if (
            isinstance(parent, ast.Name)
            and parent.id == 'int'
            and not state.has_name(parent.id)
            and parent.id not in state.locals
            and state.find_caller(parent.id) is None
            and state.definition.function.__globals__.get(parent.id, int) is int
        ):
            return _lower_member_call(state, inputs, source, source.func, on_int_type=True)
        split = _split_dotted(source.func)
        if split is None or (
            split[0] in state.locals
            or (state.has_name(split[0]) and not inspect.ismodule(state.definition.function.__globals__.get(split[0])))
        ):
            return _lower_member_call(state, inputs, source, source.func)
    if state.deferred is None:
        inputs.before_dispatch(state)
    return _lower_process_call(state, source)


def _lower_member_call(
    state: _LoweringState,
    inputs: _ExpressionInputs,
    source: ast.Call,
    target: ast.Attribute,
    *,
    on_int_type: bool = False,
) -> _Operand:
    inputs.reserve(state)
    try:
        receiver = None if on_int_type else _lower_operand(state, inputs, target.value)
    except GraphTypeCheckError as exception:
        _reject(state, node=target, reason=str(exception))
    try:
        receiver_type = MemberReceiverType.INT if receiver is None else member_receiver_type(receiver.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=target, reason=str(exception))
    member = target.attr
    keywords: dict[str, ast.expr] = {}
    for keyword in source.keywords:
        if keyword.arg is None or keyword.arg in keywords:
            _reject(state, node=keyword, reason='member calls need explicit, unique keyword arguments')
        keywords[keyword.arg] = keyword.value
    try:
        bound = bind_member_arguments(receiver_type, member, source.args, keywords, has_receiver=receiver is not None)
        arguments = {name: _lower_operand(state, inputs, node) for name, node in bound.items()}
        check_member_argument_types(receiver_type, member, {name: item.value_type for name, item in arguments.items()})
        result_type = infer_member_result(receiver_type, member, None if receiver is None else receiver.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return _Operand(
        lambda resolve: MemberCall(
            receiver_type=receiver_type,
            member=member,
            receiver=None if receiver is None else resolve(receiver),
            arguments={name: resolve(item) for name, item in arguments.items()},
        ),
        result_type,
    )


def _lower_value(
    state: _LoweringState, expression: ast.expr, *, allow_call: bool = False, place_literal: bool = False
) -> _Value:
    """Place any steps needed by the AST expression, or return an existing value."""
    if state.order is None:
        state = replace(state, order=_EvaluationOrder())
    inputs = _ExpressionInputs()
    value = _lower_expression(state, inputs, expression, allow_call=allow_call)
    if isinstance(value, _Reference):
        return value
    if isinstance(value, Literal) and not place_literal and not isinstance(value.value, bytes):
        return value
    operand = inputs.read(state, value)
    return inputs.emit(state, operand, identity=inputs.reserve(state))


def _lower_fstring(state: _LoweringState, inputs: _ExpressionInputs, source: ast.JoinedStr) -> Literal | _Operand:
    if not source.values:
        return Literal(value='')
    first = source.values[0]
    if len(source.values) == 1 and isinstance(first, ast.Constant) and isinstance(first.value, str):
        return Literal(value=first.value)
    inputs.reserve(state)
    parts = [_lower_operand(state, inputs, item) for item in source.values]

    def build(resolve: _ResolveOperand) -> ValueExpr:
        result = resolve(parts[0])
        for part in parts[1:]:
            result = BinaryOperation(operation=BinaryOperator.ADD, left=result, right=resolve(part))
        return result

    return _Operand(build, LeafType(types=(str,)))


def _lower_format_value(state: _LoweringState, inputs: _ExpressionInputs, source: ast.FormattedValue) -> _Operand:
    if source.conversion != -1:
        _reject(state, node=source, reason='f-string formatting does not support conversion flags')
    spec = ''
    if source.format_spec is not None:
        assert isinstance(source.format_spec, ast.JoinedStr)
        for item in source.format_spec.values:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                _reject(state, node=source, reason='f-string formatting needs a literal format spec')
            spec += item.value
    try:
        operand = _lower_operand(state, inputs, source.value)
        check_format_type(spec, operand.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return _Operand(lambda resolve: FormatValue(operand=resolve(operand), spec=spec), LeafType(types=(str,)))


def _lower_expression(
    state: _LoweringState, inputs: _ExpressionInputs, expression: ast.expr, *, allow_call: bool = False
) -> Literal | _Reference | _Operand:
    """Track completed eager subtrees until a parent absorbs them or a call splits them."""
    if state.deferred is not None:
        return _lower_expression_node(state, inputs, expression, allow_call=allow_call)
    inputs.pending.append([])
    try:
        value = _lower_expression_node(state, inputs, expression, allow_call=allow_call)
    finally:
        inputs.pending.pop()
    if isinstance(value, _Operand) and callable(value.source):
        inputs.pending[-1].append(value)
    return value


def _lower_expression_node(
    state: _LoweringState, inputs: _ExpressionInputs, expression: ast.expr, *, allow_call: bool
) -> Literal | _Reference | _Operand:
    if allow_call and isinstance(expression, ast.Call):
        return _lower_call_expression(state, inputs, expression)
    if isinstance(expression, (ast.BinOp, ast.Compare)):
        return _lower_python_operator(state, inputs, expression)
    if isinstance(expression, ast.BoolOp):
        return _lower_boolop(state, inputs, expression)
    if isinstance(expression, ast.IfExp):
        return _lower_ifexp(state, inputs, expression)
    if isinstance(expression, ast.JoinedStr):
        return _lower_fstring(state, inputs, expression)
    if isinstance(expression, ast.FormattedValue):
        return _lower_format_value(state, inputs, expression)
    if isinstance(expression, ast.UnaryOp):
        try:
            folded: object = ast.literal_eval(expression)
        except (ValueError, TypeError, SyntaxError):
            return _lower_python_operator(state, inputs, expression)
        if folded is None or isinstance(folded, (int, float, str, bool, bytes)):
            try:
                return Literal(value=folded)
            except GraphTypeCheckError:
                msg = (
                    'numeric literals in graph expressions must be finite because they are saved with the graph; '
                    + 'compute non-finite values in tasks instead'
                )
                _reject(state, node=expression, reason=msg)
        return _lower_python_operator(state, inputs, expression)
    if isinstance(expression, ast.Name):
        if expression.id in state.locals:
            return state.locals[expression.id]
        if state.find_caller(expression.id) is not None:
            _reject(state, node=expression, reason='a configured caller is not a graph value; invoke it instead')
        if not state.has_name(expression.id):
            _reject_unknown_name(state, expression)
        return state.resolve(expression.id)
    if isinstance(expression, ast.Attribute):
        receiver = _lower_expression(state, inputs, expression.value, allow_call=allow_call)
        return _select_field(state, inputs, receiver, expression.attr, expression)
    if isinstance(expression, ast.Subscript):
        return _lower_subscript(state, inputs, expression, allow_call=allow_call)
    if isinstance(expression, (ast.List, ast.Dict)):
        return _lower_display(state, inputs, expression, allow_call=allow_call)
    if isinstance(expression, (ast.ListComp, ast.DictComp)):
        return _lower_comprehension(state, inputs, expression)
    if isinstance(expression, ast.Constant):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
            _reject(state, node=expression, reason=_unsupported_reason(expression))
        if value is None or isinstance(value, (int, float, str, bool, bytes)):
            try:
                return Literal(value=value)
            except GraphTypeCheckError:
                msg = (
                    'numeric literals in graph expressions must be finite because they are saved with the graph; '
                    + 'compute non-finite values in tasks instead'
                )
                _reject(state, node=expression, reason=msg)
    _reject(state, node=expression, reason=_unsupported_reason(expression))


def _reject_unknown_name(state: _LoweringState, expression: ast.Name) -> t.NoReturn:
    """Reject a read of a name nothing binds, naming the branch arm that leaves it unassigned."""
    name = expression.id
    if (gap := state.find_unassigned(name)) is not None:
        msg = f'`{name}` has no value after the branch: {gap}; assign `{name}` before the `if` or in every arm'
        _reject(state, node=expression, reason=msg)
    msg = (
        'names only exist after a call or an input introduces them; '
        + f'{name!r} is not known here; assign it on an earlier line instead'
    )
    _reject(state, node=expression, reason=msg)


def _unsupported_reason(expression: ast.expr) -> str:
    """Explain one unsupported expression with its working alternative."""
    for kinds, guidance in _VALUE_REJECTIONS.items():
        if isinstance(expression, kinds):
            return guidance
    return 'put this calculation in a task instead'


def _comprehension_bindings(state: _LoweringState, target: ast.expr, item: IterationItemType) -> dict[str, LeafType]:
    """Lower a comprehension's assignment target against the iteration item contract."""
    if isinstance(item, LeafType):
        if not isinstance(target, ast.Name):
            _reject(state, node=target, reason='this iteration source requires a single plain name, without unpacking')
        return {target.id: item}

    if not isinstance(target, (ast.Tuple, ast.List)) or len(target.elts) != len(item):
        _reject(state, node=target, reason='unpack each mapping item into two plain names for the key and value')
    names: list[str] = []
    for part in target.elts:
        if not isinstance(part, ast.Name):
            _reject(state, node=part, reason='comprehension unpacking supports only plain names')
        if part.id in names:
            _reject(state, node=part, reason='comprehension unpacking requires distinct names')
        names.append(part.id)
    return dict(zip(names, item, strict=True))


def _lower_comprehension(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.ListComp | ast.DictComp
) -> _Operand:
    inputs.reserve(state)
    if len(source.generators) != 1 or source.generators[0].is_async:
        _reject(state, node=source, reason='comprehensions support one synchronous iteration source')
    generator = source.generators[0]
    try:
        iterable = _lower_operand(state, inputs, generator.iter)
        item = iteration_item_type(iterable.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=generator.iter, reason=str(exception))
    target_types = _comprehension_bindings(state, generator.target, item)
    slots = tuple(f'local_{source.lineno}_{source.col_offset}_{index}' for index in range(len(target_types)))
    bindings = {
        name: _Operand(Reference(path=slot), kind)
        for (name, kind), slot in zip(target_types.items(), slots, strict=True)
    }
    local = replace(state, locals={**state.locals, **bindings})

    def pure(node: ast.expr) -> _Operand:
        return _lower_operand(replace(local, deferred=local.deferred or node), inputs, node)

    try:
        filters = tuple(pure(item) for item in generator.ifs)
        key = pure(source.key) if isinstance(source, ast.DictComp) else None
        value = pure(source.elt if isinstance(source, ast.ListComp) else source.value)
        for predicate in filters:
            infer_not_type(predicate.value_type)
        value_type = comprehension_result(value.value_type, None if key is None else key.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return _Operand(
        lambda resolve: Comprehension(
            source=resolve(iterable),
            slots=slots,
            filters=tuple(map(resolve, filters)),
            key=None if key is None else resolve(key),
            value=resolve(value),
        ),
        value_type,
    )


def _lower_display(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.List | ast.Dict, *, allow_call: bool
) -> _Operand:
    inputs.reserve(state)
    if isinstance(source, ast.List):
        name = 'list_display'
        nodes = source.elts
    else:
        name = 'dict_display'
        nodes = []
        for key, value in zip(source.keys, source.values, strict=True):
            if key is None:
                _reject(state, node=source, reason='dict displays do not support unpacking')
            nodes.extend((key, value))
    try:
        return _application(name, tuple(_lower_operand(state, inputs, item, allow_call=allow_call) for item in nodes))
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))


def _lower_subscript(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.Subscript, *, allow_call: bool
) -> Literal | _Reference | _Operand:
    selector = source.slice
    field = isinstance(selector, ast.Constant) and isinstance(selector.value, str)
    if not field:
        inputs.reserve(state)
    value = _lower_expression(state, inputs, source.value, allow_call=allow_call)
    if isinstance(selector, ast.Constant) and isinstance(selector.value, str):
        kind = LeafType(types=(type(value.value),)) if isinstance(value, Literal) else value.value_type
        if isinstance(kind, NamespaceType) or (not kind.element and not (kind.types and dict in kind.types)):
            return _select_field(state, inputs, value, selector.value, source)
    try:
        receiver = inputs.read(state, value)
        if isinstance(selector, ast.Slice):
            none = _Operand(Literal(value=None), LeafType(types=(type(None),)))
            bounds = tuple(
                none if bound is None else _lower_operand(state, inputs, bound, allow_call=allow_call)
                for bound in (selector.lower, selector.upper, selector.step)
            )
            return _application('slice', (receiver, *bounds))
        index = _lower_operand(state, inputs, selector, allow_call=allow_call)
        return _application('index', (receiver, index))
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))


def _select_field(
    state: _LoweringState, inputs: _ExpressionInputs, value: Literal | _Reference | _Operand, attr: str, node: ast.expr
) -> _Reference | _Operand:
    port = value.port if isinstance(value, _Reference) else 'result'
    value_type = LeafType(types=(type(value.value),)) if isinstance(value, Literal) else value.value_type
    if not isinstance(value_type, NamespaceType):
        if (
            isinstance(value, _Reference)
            and value.step is not None
            and isinstance(value.contract, LeafPortDeclaration)
            and port == attr
        ):
            return value
        if isinstance(node, ast.Attribute):
            try:
                if (operation := projection_operation(value_type, attr)) is not None:
                    return _application(operation, (inputs.read(state, value),))
                if attr in INT_PROPERTIES:
                    receiver = inputs.read(state, value)
                    if member_receiver_type(receiver.value_type) is not MemberReceiverType.INT:
                        msg = 'integer properties in graph expressions require an int receiver.'
                        raise GraphTypeCheckError(msg)
                    return _Operand(
                        lambda resolve: MemberAccess(member=attr, receiver=resolve(receiver)), LeafType(types=(int,))
                    )
            except GraphTypeCheckError as exception:
                _reject(state, node=node, reason=str(exception))
        if isinstance(value, Literal):
            msg = (
                'field selection starts from a wire with declared fields; '
                + 'pick a task output or an input group instead'
            )
            _reject(state, node=node, reason=msg)
        msg = 'a single stored value has no fields to select; use the value directly instead'
        _reject(state, node=node, reason=msg)
    assert isinstance(value, _Reference) and isinstance(value.contract, PortNamespaceDeclaration)
    path = f'{port}.{attr}' if port else attr
    try:
        declaration = input_field(value.contract, attr)
    except KeyError:
        msg = (
            'selection follows the declared inputs and outputs; '
            + f'{path!r} is not a declared field; check the spelling instead'
        )
        _reject(state, node=node, reason=msg)
    return _Reference(value.step, port=path, contract=declaration)


def _lower_graph(
    function: Callable[..., t.Any],
    *,
    identifier: str,
    stack: tuple[Callable[..., t.Any], ...],
    lowered_graphs: dict[Callable[..., t.Any], GraphIR],
) -> GraphIR:
    """Reuse lowered graph IR by function identity, not by a name that can be rebound."""
    if function in stack:
        cycle = ' -> '.join([*(_function_identifier(active) for active in stack), identifier])
        msg = (
            "a call copies the callee's steps into the graph, so self-reference never ends; "
            + f'Recursive graph call: {cycle}; express repetition with a while loop instead'
        )
        raise GraphLanguageError(msg)
    if function not in lowered_graphs:
        definition = _SourceDefinition.capture(function, identifier=identifier)
        state = _LoweringState(definition, stack=(*stack, function), lowered_graphs=lowered_graphs)
        lowered_graphs[function] = _lower_function(state)
    return lowered_graphs[function]
