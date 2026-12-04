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
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import UnionType

from aiida.common.exceptions import GraphError, GraphLanguageError, GraphTypeCheckError, GraphValidationError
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
    InlineType,
    Literal,
    MemberAccess,
    MemberCall,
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
    infer_not_type,
    infer_unary_type,
    member_receiver_type,
)
from aiida.engine.processes.graphs.inputs import _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    _CONDITION_PORT,
    BranchControl,
    CheckpointTask,
    Dependency,
    Endpoint,
    ExprStep,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OutputTree,
    Source,
    TaskCall,
    TaskIR,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.python_operations import (
    builtin_operation,
    iteration_types,
    method_operation,
    operation_spec,
    projection_operation,
)
from aiida.engine.processes.graphs.shapes import (
    Forward,
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    ValueType,
    _checkpoint_shape,
    input_field,
    input_guarantees_value,
    json_default,
    namespace_shape_for,
    required_shape,
    shape_for_annotation,
    value_type_of,
)
from aiida.engine.processes.graphs.tasks import (
    CalcJobTaskHandle,
    FunctionTaskHandle,
    PortDeclarationMapping,
    WorkChainTaskHandle,
    _build_task,
    _typevar_solution,
)
from aiida.engine.processes.ports import _node_type, checkpoint_leaves
from aiida.engine.processes.workchains.workchain import WorkChain

__all__ = ('Forward', 'GraphHandle', 'graph', 'task')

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
    """An importable source declaration that builds without executing its body."""

    def __init__(self, function: Callable[P, R], *, checkpoint: bool = True, helper: bool = False) -> None:
        self.checkpoint: bool = checkpoint
        self.helper: bool = helper
        self._definition: _SourceDefinition = _SourceDefinition.capture(function)
        self._template: GraphIR | None = None
        # Copy name and docstring, not the function state: the handle owns its identifier.
        functools.update_wrapper(self, function, updated=())

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        msg = f'`{self.identifier}` declares a graph; launch it with `run` or `submit`.'
        raise GraphError(msg)

    @property
    def identifier(self) -> str:
        """Return the fully qualified name of the graph declaration."""
        return self._definition.key

    @property
    def function(self) -> Callable[..., t.Any]:
        """Return the declared function for the lowering pipeline."""
        return self._definition.function

    def build(self) -> GraphIR:
        """Lower the declaration once and return the cached template.

        Lowering validates the source, so this raises its diagnostics early.
        """
        if self._template is None:
            self._template = _lower_graph(self, stack=())
        return self._template

    @property
    def process_class(self) -> type[GraphProcess]:
        """Return the process class executing lowered graphs."""
        return GraphProcess

    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Validate graph arguments and prepare the declaration and provenance inputs.

        Binds the function signature by name first, so every parameter arrives as a keyword.
        `task_metadata` holds `CalcJob` options for each call site. `checkpoint_config`
        maps call-site paths to independent `checkpoint` and `durable` boolean overrides.
        Standard `metadata` passes through.
        """
        if self.helper:
            msg = f'helper graph `{self.identifier}` runs only inside a parent graph.'
            raise GraphError(msg)
        # Launch configuration belongs to this run, never the cached graph declaration.
        task_metadata = inputs.pop('task_metadata', None)
        checkpoint_config = inputs.pop('checkpoint_config', None)
        metadata = inputs.pop('metadata', None)
        if isinstance(metadata, Mapping) and any(
            key != 'options' and isinstance(value, Mapping) and 'options' in value for key, value in metadata.items()
        ):
            msg = (
                'pass options under `task_metadata`, keyed by call site name; '
                'standard keys (label, `store_provenance`, ...) go directly under `metadata`'
            )
            raise GraphValidationError(msg)
        # Launching binds by name, so positional-only parameters accept keywords at launch.
        # Keyword-only parameters already bind by name and must keep their kind: converting
        # them breaks signatures where a default precedes them.
        parameters = [
            parameter.replace(kind=inspect.Parameter.POSITIONAL_OR_KEYWORD)
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY
            else parameter
            for parameter in inspect.signature(self.function).parameters.values()
        ]
        bound = inspect.Signature(parameters).bind_partial(**inputs)
        body = self.build()
        if checkpoint_config is not None:
            body = _configure_checkpoints(body, checkpoint_config)
        launch_inputs = GraphProcess._launch_inputs(body, dict(bound.arguments), task_metadata=task_metadata)
        if metadata is not None:
            launch_inputs['metadata'] = metadata
        return launch_inputs


def _configure_checkpoints(body: GraphIR, config: object) -> GraphIR:
    """Override helper execution and durability independently for this launch."""
    if not isinstance(config, Mapping):
        msg = '`checkpoint_config` must map call-site paths to checkpoint/durable boolean overrides.'
        raise GraphValidationError(msg)
    result = body
    for path, override in t.cast(Mapping[object, object], config).items():
        if (
            not isinstance(path, str)
            or not path
            or not isinstance(override, Mapping)
            or not override
            or set(override) - {'checkpoint', 'durable'}
            or any(type(value) is not bool for value in override.values())
        ):
            msg = f'checkpoint_config[{path!r}] must contain checkpoint/durable boolean overrides.'
            raise GraphValidationError(msg)
        result, found = _configure_task(result, path.split('.'), path, t.cast(Mapping[str, bool], override))
        if not found:
            msg = f'unknown checkpoint_config call-site path `{path}`.'
            raise GraphValidationError(msg)
    return result


def _configure_task(body: GraphIR, parts: list[str], path: str, override: Mapping[str, bool]) -> tuple[GraphIR, bool]:
    """Replace a matching helper task, retaining the original graph template."""
    changed = False
    steps: list[GraphTask] = []
    for step in body.tasks:
        configured: GraphTask = step
        if step.name == parts[0]:
            if len(parts) == 1:
                if not isinstance(step, ProcessTask) or not step.spec.helper:
                    msg = f'checkpoint_config call site `{path}` must name a helper task.'
                    raise GraphValidationError(msg)
                configured = replace(
                    step,
                    spec=replace(
                        step.spec,
                        helper=not override.get('checkpoint', False),
                        checkpoint_only=not override.get('durable', False),
                    ),
                )
                if override.get('durable', False) and (
                    next(checkpoint_leaves(configured.spec.inputs), None) is not None
                    or next(checkpoint_leaves(configured.spec.outputs), None) is not None
                ):
                    msg = f'checkpoint_config call site `{path}` has checkpoint-only ports that cannot become durable.'
                    raise GraphValidationError(msg)
                changed = True
            elif isinstance(step, (SubgraphTask, BranchControl, LoopControl)):
                if step.body.helper or (isinstance(step, BranchControl) and step.otherwise.helper):
                    msg = f'checkpoint_config call site `{path}` cannot override inside an inline helper graph.'
                    raise GraphValidationError(msg)
                nested, found = _configure_task(step.body, parts[1:], path, override)
                if isinstance(step, BranchControl):
                    other, other_found = _configure_task(step.otherwise, parts[1:], path, override)
                    if found or other_found:
                        configured = replace(step, body=nested, otherwise=other)
                        changed = True
                elif found:
                    configured = replace(step, body=nested)
                    changed = True
        steps.append(configured)
    return (replace(body, tasks=tuple(steps)) if changed else body), changed


@dataclass(frozen=True)
class _SourceDefinition:
    """The source and annotations captured by a graph handle."""

    key: str
    function: Callable[..., t.Any]
    source: str
    filename: str
    first_line: int
    hints: Mapping[str, t.Any]

    @classmethod
    def capture(cls, function: Callable[..., t.Any]) -> _SourceDefinition:
        """Capture a graph declaration without executing its body."""
        key = _function_identifier(function)
        try:
            lines, first_line = inspect.getsourcelines(function)
        except OSError as exception:
            msg = f'Cannot read the source of {key}: definitions need retrievable source.'
            raise GraphLanguageError(msg) from exception
        try:
            hints = t.get_type_hints(function, include_extras=True)
        except (NameError, AttributeError, SyntaxError, TypeError) as exception:
            msg = f'Cannot resolve type hints for {key}: {exception}'
            raise GraphLanguageError(msg) from exception
        return cls(
            key=key,
            function=function,
            source=textwrap.dedent(''.join(lines)),
            filename=inspect.getsourcefile(function) or '<unknown>',
            first_line=first_line,
            hints=hints,
        )


@dataclass(frozen=True)
class _Reference:
    """A parsed reference to a leaf or fixed input namespace."""

    task: str | None  # None denotes a graph input.
    port: str
    shape: PortDeclaration | LeafType

    @property
    def value_type(self) -> ValueType:
        """Ignore boundary policies when typing a read of this value."""
        return self.shape if isinstance(self.shape, LeafType) else value_type_of(self.shape)

    @property
    def boundary_shape(self) -> PortDeclaration:
        """Declare the reference as an input of a dispatched child region."""
        return required_shape(self.shape) if isinstance(self.shape, LeafType) else self.shape


_Value: t.TypeAlias = _Reference | Literal
_CallInput: t.TypeAlias = _Value | dict[str, object] | None
_CapturedValue: t.TypeAlias = 'Scalar | dict[str, _CapturedValue]'
_ReferenceTree: t.TypeAlias = '_Reference | dict[str, _ReferenceTree]'


@dataclass(frozen=True)
class _Operand:
    """A slice of the final evaluator expression and its inferred type."""

    expression: ValueExpr
    value_type: ValueType


@dataclass
class _ExpressionInputs:
    """Collect the dependencies and input types of a single evaluator step."""

    instance: str | None = None
    captures: dict[tuple[str | None, str], str] = field(default_factory=dict)
    types: dict[str, ValueType] = field(default_factory=dict)

    def step_name(self, state: _LoweringState) -> str:
        """Reserve the step name before creating its dependencies."""
        if self.instance is None:
            self.instance = _claim_name(state, 'inline')
        return self.instance

    def read(self, state: _LoweringState, value: Literal | _Reference | _Operand) -> _Operand:
        """Read an evaluator value, adding a dependency if it comes from outside the step."""
        if isinstance(value, _Operand):
            return value
        if isinstance(value, Literal):
            return _Operand(value, LeafType(types=(type(value.value),)))
        if not isinstance(value.shape, LeafType) and not input_guarantees_value(value.shape):
            msg = 'an expression operand may be absent; use a value guaranteed to be present.'
            raise GraphTypeCheckError(msg)
        key = (value.task, value.port)
        if key not in self.captures:
            name = f'operand_{len(self.types)}'
            self.captures[key] = name
            self.types[name] = value.value_type
            _wire(state, self.step_name(state), name, value, {})
        return _Operand(Reference(path=self.captures[key]), value.value_type)


@dataclass
class _LoweringState:
    """The steps, dependencies, and references collected while lowering one graph body."""

    definition: _SourceDefinition
    stack: tuple[str, ...]
    tasks: list[GraphStep] = field(default_factory=list)
    checkpoint: str | None = None
    dependencies: list[Dependency] = field(default_factory=list)
    input_shapes: dict[str, PortDeclaration] = field(default_factory=dict)
    names: dict[str, _Reference] = field(default_factory=dict)
    used: Counter[str] = field(default_factory=Counter)
    locals: Mapping[str, _Operand] = field(default_factory=dict)
    deferred: ast.expr | None = None
    helper: bool = False

    @property
    def key(self) -> str:
        """Return the fully qualified name of the lowered graph."""
        return self.definition.key


class _Arm(t.NamedTuple):
    """One lowered branch arm with its region state."""

    name: str
    child: _LoweringState
    body: GraphIR
    alias: bool = False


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
    checkpoint: bool = True,
    helper: bool = False,
) -> CalcJobTaskHandle: ...


@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[WorkChain],
    *,
    inputs: PortDeclarationMapping | None = None,
    outputs: PortDeclarationMapping | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
    checkpoint: bool = True,
    helper: bool = False,
) -> WorkChainTaskHandle: ...


@t.overload
def task(function: Callable[P, R], *, checkpoint: bool = True, helper: bool = False) -> FunctionTaskHandle[P, R]: ...


@t.overload
def task(
    function: None = None,
    *,
    checkpoint: bool = True,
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
    checkpoint: bool = True,
    helper: bool = False,
) -> t.Any:
    """Register an importable task with static ports and fixed graph inputs.

    Accepts a task function, a `CalcJob` subclass, or a `WorkChain` subclass.
    Task inputs can come from graph inputs or earlier task outputs.
    `CalcJob` tasks read their metadata from the launch inputs instead.

    :param function: the function, `CalcJob` subclass, or `WorkChain` subclass to decorate.
    :param inputs: names and node types inside dynamic input namespaces of a process class,
        e.g. ``{'nodes': {'text': SinglefileData}}``.
    :param outputs: names and node types of the dynamic outputs of a process class.
    :param errors: an `ExitCodeEnum` subclass, or a union of them, mapping the exit
        statuses a `CalcJob` or `WorkChain` task may finish with onto declared failures.
    :param checkpoint: persist scheduling progress after each synchronous call of this task.
    :param helper: run synchronously inside the parent graph without provenance or child checkpointing.
    :return: a callable task handle.
    """

    def decorate(target: Callable[..., t.Any] | type[CalcJob] | type[WorkChain]) -> t.Any:
        """Validate the importable task reference and construct its process wrapper."""
        if not inspect.isclass(target):
            _function_identifier(target)
        return _build_task(target, inputs=inputs, outputs=outputs, errors=errors, checkpoint=checkpoint, helper=helper)

    if function is not None:
        return decorate(function)

    return decorate


@t.overload
def graph(function: Callable[P, R], *, checkpoint: bool = True, helper: bool = False) -> GraphHandle[P, R]: ...


@t.overload
def graph(
    function: None = None, *, checkpoint: bool = True, helper: bool = False
) -> Callable[[Callable[P, R]], GraphHandle[P, R]]: ...


def graph(function: Callable[..., t.Any] | None = None, *, checkpoint: bool = True, helper: bool = False) -> t.Any:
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
    :param checkpoint: persist scheduling progress after each synchronous call of this graph.
    :param helper: run synchronously inside a parent graph; only other helpers may be called.
    :return: A handle that can build a graph; non-helper graphs can also be run or submitted.
    """

    def decorate(target: Callable[..., t.Any]) -> GraphHandle[t.Any, t.Any]:
        """Capture the graph source without executing its body."""
        return GraphHandle(target, checkpoint=checkpoint, helper=helper)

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
    """Route every graph parameter to its input shape."""
    parameters = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    defaults = _parameter_defaults(state, function=function)
    boundary = namespace_shape_for(state.definition.hints, tuple(arg.arg for arg in parameters), defaults=defaults)
    if state.helper:
        boundary = t.cast(PortNamespaceDeclaration, _checkpoint_shape(boundary))
    for arg in parameters:
        shape = boundary.select(arg.arg)
        state.input_shapes[arg.arg] = shape
        state.names[arg.arg] = _Reference(None, port=arg.arg, shape=shape)
    return boundary


def _lower_function(state: _LoweringState) -> GraphIR:
    """Lower one registered graph definition to a static template."""
    function = _parse_function(state.definition)
    _check_signature(state, function=function)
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
    for statement in statements[:-1]:
        if state.helper and isinstance(statement, (ast.If, ast.While)):
            msg = f'helper graph `{state.key}` cannot contain non-helper or control-flow steps.'
            raise GraphTypeCheckError(msg)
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
        elif (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Tuple)
        ):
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
    declaration = shape_for_annotation(state.definition.hints.get('return'))
    if state.helper:
        declaration = _checkpoint_shape(declaration)
    prefix = 'result' if state.helper and len(outputs) == 1 and 'result' in outputs else ''
    checkpoint_outputs = (
        tuple(_checkpoint_paths(declaration, prefix))
        if isinstance(declaration, PortNamespaceDeclaration)
        else (() if declaration.durable else ('result',))
    )
    return GraphIR(
        steps=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        outputs=outputs,
        identifier=state.key,
        output_typehints=output_typehints,
        input_declaration=boundary,
        checkpoint_outputs=checkpoint_outputs,
    )


def _insert_checkpoint_boundary(state: _LoweringState) -> None:
    """Order every earlier step before an internal boundary, and later steps after it."""
    instance = _claim_name(state, 'checkpoint')
    state.dependencies.extend(
        Dependency(task.name, instance, source_port='', target_port='')
        for task in state.tasks
        if task.name != state.checkpoint
    )
    state.tasks.append(CheckpointTask(name=instance))
    state.checkpoint = instance


def _checkpoint_paths(shape: PortNamespaceDeclaration, prefix: str = '') -> t.Iterator[str]:
    """Yield the dotted paths of checkpoint-only leaves in a declared shape."""
    for name, child in shape.fields:
        path = f'{prefix}{name}' if not prefix else f'{prefix}.{name}'
        if isinstance(child, PortNamespaceDeclaration):
            yield from _checkpoint_paths(child, path)
        elif not child.durable:
            yield path


def _lower_outputs(
    state: _LoweringState, result: ast.expr
) -> tuple[dict[str, OutputTree], dict[str, tuple[type, ...]]]:
    """Lower the return statement to named endpoints and their type hints."""
    hints = state.definition.hints
    references = _lower_return(state, expression=result)
    returned = shape_for_annotation(hints.get('return'))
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
    if isinstance(reference.shape, PortNamespaceDeclaration):
        return {name: _endpoint_tree(field) for name, field in _fields(reference).items()}
    return Endpoint(task=reference.task, port=reference.port)


def _fields(reference: _Reference) -> dict[str, _Reference]:
    """Return one reference per field of a namespace reference."""
    assert isinstance(reference.shape, PortNamespaceDeclaration)
    prefix = f'{reference.port}.' if reference.port else ''
    return {
        name: _Reference(reference.task, port=f'{prefix}{name}', shape=shape) for name, shape in reference.shape.fields
    }


def _lower_return(state: _LoweringState, expression: ast.expr) -> dict[str, _ReferenceTree]:
    """Return a leaf reference, a namespace reference, or a nested mapping of those."""
    if isinstance(expression, ast.Dict):
        lowered = _lower_return_value(state, expression)
        assert isinstance(lowered, dict)
        return lowered
    reference = _lower_value(state, expression, allow_call=True)
    if not isinstance(reference, _Reference) or (
        not reference.port and not isinstance(reference.shape, PortNamespaceDeclaration)
    ):
        msg = 'graphs return existing nodes rather than creating data; ' + 'return a task output or graph input instead'
        _reject(state, node=expression, reason=msg)
    assert isinstance(reference, _Reference)
    if isinstance(reference.shape, PortNamespaceDeclaration):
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
    """Lower the assigned value and make it available under each target name."""
    if isinstance(statement, ast.AnnAssign):
        msg = 'drop the annotation; types come from the task or input instead'
        _reject(state, node=statement, reason=msg)
    if not isinstance(statement, ast.Assign) or not statement.targets:
        msg = (
            'the body declares a template and never executes, so only calls, branches, and loops belong here; '
            + 'this statement is not supported here; move it into a task instead'
        )
        _reject(state, node=statement, reason=msg)
    names: list[str] = [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if len(names) != len(statement.targets):
        msg = 'assignment targets cannot nest or repeat; ' + 'assign to a plain name instead, one per line'
        _reject(state, node=statement, reason=msg)
    for name in names:
        if name in state.names and not rebind:
            if name in state.input_shapes:
                msg = (
                    'graph inputs are recorded once at launch and cannot be reassigned; '
                    + 'bind the result to a new name instead'
                )
                _reject(state, node=statement, reason=msg)
            msg = (
                'a name cannot be reassigned at the graph level; '
                + 'assign each result a new name instead of reusing one'
            )
            _reject(state, node=statement, reason=msg)
    reference = _lower_value(
        state, statement.value, allow_call=isinstance(statement.value, ast.Call), place_literal=True
    )
    assert isinstance(reference, _Reference)
    for name in names:
        state.names[name] = reference
    return names[0]


def _lower_unpack(state: _LoweringState, statement: ast.Assign, *, rebind: bool = False) -> None:
    """Bind each tuple element to one output of a multi-output call."""
    target: ast.expr = statement.targets[0]
    assert isinstance(target, ast.Tuple)
    names: list[str] = [elt.id for elt in target.elts if isinstance(elt, ast.Name)]
    if not names or len(names) != len(target.elts) or (not rebind and any(name in state.names for name in names)):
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
    if not isinstance(ref.shape, PortNamespaceDeclaration):
        if len(names) == 1:
            state.names[names[0]] = ref
            return
        msg = (
            'a single stored value has no fields to select; '
            + 'this task has one output; assign it to one name instead'
        )
        _reject(state, node=statement.value, reason=msg)
    fields: tuple[tuple[str, PortDeclaration], ...] = ref.shape.fields
    if len(names) != len(fields):
        msg = 'leaving ports unwired would drop declared outputs; ' + f'name all {len(fields)} outputs, one name each'
        _reject(state, node=statement, reason=msg)
    for name, (field_name, field_shape) in zip(names, fields):
        # `_` discards its arm: it never becomes a wire, so regions never route it.
        if name != '_':
            state.names[name] = _Reference(ref.task, port=field_name, shape=field_shape)


def _lower_arm(state: _LoweringState, statements: list[ast.stmt]) -> _Arm:
    """Lower one branch arm to a named region body."""
    child = _collect_region_inputs(state, statements=statements)
    statement = statements[0]
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, ast.Name)
    ):
        name = statement.targets[0].id
        outer = state.names[statement.value.id]  # _collect_region_inputs rejects unknown reads above
        if isinstance(outer.shape, PortNamespaceDeclaration):
            return _namespace_arm(child, name=name, value=child.names[statement.value.id], alias=True)
        # The outer port may be a dotted field path, so the region output takes the assigned name.
        child.names[name] = _Reference(None, port=name, shape=outer.shape)
        body = _lower_region_body(child, {name: _Reference(None, port=statement.value.id, shape=outer.shape)})
        return _Arm(name, child=child, body=body, alias=True)
    elif (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, (ast.Attribute, ast.Subscript))
    ):
        # A field selection reads like an alias but names a field inside a namespace.
        # A leaf re-keys the region output under the assigned name; dotted paths are
        # references, not port names, and only the assigned name is a port.
        name = statement.targets[0].id
        field = _lower_value(child, statement.value)
        assert isinstance(field, _Reference)  # `_select_field` returns a reference or rejects
        if isinstance(field.shape, PortNamespaceDeclaration):
            return _namespace_arm(child, name=name, value=field, alias=True)
        child.names[name] = _Reference(None, port=name, shape=field.shape)
        body = _lower_region_body(child, {name: _Reference(None, port=field.port, shape=field.shape)})
        return _Arm(name, child=child, body=body, alias=True)
    elif isinstance(statement, ast.While):
        _lower_loop(child, statement=statement)
        rebound = [name for name in _body_state_names(statement.body) if name in state.names]
        if len(rebound) != 1:
            msg = (
                'a loop arm exposes one wire, so it must rebind exactly one outer name; '
                + 'rebind one name in the loop instead'
            )
            _reject(state, node=statement, reason=msg)
        name = rebound[0]
        reference = child.names[name]
    elif isinstance(statement, ast.If):
        name = _lower_branch(child, statement=statement)
        reference = child.names[name]
        if isinstance(reference.shape, PortNamespaceDeclaration):
            return _namespace_arm(child, name=name, value=reference, alias=False)
        # A nested branch only forwards its exposed wire, so the enclosing
        # branch may rekey it like an alias arm when the other arm calls.
        return _Arm(name, child=child, body=_lower_region_body(child, {reference.port: reference}), alias=True)
    else:
        name = _lower_assignment(child, statement=statement, rebind=True)
        reference = child.names[name]
    if isinstance(reference.shape, PortNamespaceDeclaration):
        return _namespace_arm(child, name=name, value=reference, alias=False)
    return _Arm(name, child=child, body=_lower_region_body(child, {reference.port: reference}))


def _namespace_arm(child: _LoweringState, *, name: str, value: _Reference, alias: bool) -> _Arm:
    """Bind a namespace arm, exposing its fields at the region root.

    `_lower_branch` restarts the carried name at the branch root, so every
    namespace arm takes this layout, whichever statement binds it.
    """
    child.names[name] = value
    return _Arm(name, child=child, body=_lower_region_body(child, _fields(value)), alias=alias)


def _is_namespace_arm(arm: _Arm) -> bool:
    """Return whether an arm binds a namespace, so its fields sit at the region root."""
    return isinstance(arm.child.names[arm.name].shape, PortNamespaceDeclaration)


def _single_assign_target(statement: ast.stmt) -> str | None:
    """Return the assigned plain name, or `None` for other statements."""
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
        return statement.targets[0].id
    return None


def _passthrough_arm(state: _LoweringState, *, name: str, port: str, shape: PortDeclaration) -> _Arm:
    """Lower a missing `else` arm to a region passing the prior binding through."""
    child = _LoweringState(state.definition, stack=state.stack)
    child.input_shapes[name] = shape
    child.names[name] = _Reference(None, port=name, shape=shape)
    if isinstance(shape, PortNamespaceDeclaration):
        return _namespace_arm(child, name=name, value=child.names[name], alias=False)
    return _Arm(name, child=child, body=_lower_region_body(child, {port: _Reference(None, port=name, shape=shape)}))


def _merge_port(first: _Arm, second: _Arm) -> str | None:
    """Return the port alias arms rewire to: the call arm's port, or the first alias port.

    Rekeying is unconditional; validation judges whether the types agree. Namespace
    outputs already share field names, so they never rekey.
    """
    if _is_namespace_arm(first) or _is_namespace_arm(second):
        return None
    call_ports = {port for arm in (first, second) if not arm.alias for port in arm.body.outputs}
    if len(call_ports) == 1:
        return next(iter(call_ports))
    if call_ports:
        return None
    first_ports = list(first.body.outputs)
    second_ports = list(second.body.outputs)
    if len(first_ports) == 1 and len(second_ports) == 1:
        return first_ports[0]
    return None


def _rekey_alias(arm: _Arm, port: str) -> _Arm:
    """Expose an alias arm's passthrough value under the merged port."""
    [(_, endpoint)] = list(arm.body.outputs.items())
    assert isinstance(endpoint, Endpoint)
    return arm._replace(body=replace(arm.body, outputs={port: endpoint}))


def _lower_branch(state: _LoweringState, statement: ast.If) -> str:
    """Lower an if statement to a branch step and return a reference to its output."""
    _check_branch_shape(state, statement=statement)
    test: ast.expr = statement.test
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
    condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
    condition_member: tuple[str, str] | None = None
    if (none_test := _match_none_test(test)) is not None:
        test, condition_test = none_test
    elif (matched := _match_member_test(state, test)) is not None:
        test, condition_test, condition_member = matched
    first = _lower_arm(state, statements=statement.body)
    if statement.orelse:
        second = _lower_arm(state, statements=statement.orelse)
    else:
        if first.name not in state.names:
            msg = (
                'without an `else` arm the branch keeps the prior binding, so '
                + f'`{first.name}` must be assigned before the `if`; assign it first or add an `else` arm instead'
            )
            _reject(state, node=statement, reason=msg)
        selected = first.child.names[first.name]
        second = _passthrough_arm(state, name=first.name, port=selected.port, shape=selected.boundary_shape)
    _check_arms_agree(state, statement=statement, first=first, second=second)
    port = _merge_port(first, second)
    if port is not None:
        first = _rekey_alias(first, port) if first.alias else first
        second = _rekey_alias(second, port) if second.alias else second
    instance = _claim_name(state, f'branch_{len(state.tasks) + 1}')
    given = _wire_branch_inputs(state, instance=instance, first=first, second=second, test=test)
    state.tasks.append(
        BranchControl(
            name=instance,
            inputs=given,
            body=first.body,
            otherwise=second.body,
            condition_test=condition_test,
            condition_member=condition_member,
        )
    )
    selected = first.child.names[first.name]
    # Namespace arms expose their fields at the branch root, so the carried
    # name restarts at the whole branch namespace instead of the call port.
    carried = '' if _is_namespace_arm(first) or _is_namespace_arm(second) else port or selected.port
    state.names[first.name] = _Reference(instance, port=carried, shape=selected.shape)
    return first.name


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
) -> tuple[ast.expr, t.Literal['is_member', 'is_not_member'], tuple[str, str]] | None:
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
            kind: t.Literal['is_member', 'is_not_member'] = 'is_member' if is_test else 'is_not_member'
            return wire, kind, member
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
    return isinstance(value, ast.Name) and value.id in state.names and isinstance(other, (ast.Name, ast.Attribute))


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
    if not isinstance(base, ast.Name) or base.id in state.names:
        return None
    resolved = state.definition.function.__globals__.get(base.id)
    return resolved if isinstance(resolved, type) and issubclass(resolved, enum.Enum) else None


def _known_name(state: _LoweringState, node: ast.expr) -> bool:
    """Return whether a name or dotted path starts from a known binding or global."""
    base, _ = _attribute_path(node)
    if not isinstance(base, ast.Name):
        return True
    return base.id in state.names or base.id in state.definition.function.__globals__


def _resolve_enum_member(state: _LoweringState, node: ast.expr) -> tuple[str, str] | None:
    """Return the enum identifier and member name behind a reference, or `None`."""
    base, parts = _attribute_path(node)
    # A local binding shadows globals, as with dotted calls.
    if not isinstance(base, ast.Name) or base.id in state.names or base.id in state.locals:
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


def _check_branch_shape(state: _LoweringState, statement: ast.If) -> None:
    """Reject branch statements that do not assign one name on both sides."""
    if len(statement.body) != 1 or (statement.orelse and len(statement.orelse) != 1):
        msg = (
            'only one side runs, but wiring resolves beforehand against one name; '
            + 'assign the same name on both sides instead'
        )
        _reject(state, node=statement, reason=msg)
    if not statement.orelse:
        target = _single_assign_target(statement.body[0])
        if target is not None and target not in state.names:
            msg = (
                'without an `else` arm the branch keeps the prior binding, so '
                + f'`{target}` must be assigned before the `if`; assign it first or add an `else` arm instead'
            )
            _reject(state, node=statement, reason=msg)


def _check_arms_agree(state: _LoweringState, statement: ast.If, first: _Arm, second: _Arm) -> None:
    """Reject arms assigning different names or the condition port."""
    if statement.orelse and first.name != second.name:
        msg = (
            'the branch exposes one wire no matter which side runs, so it must be fresh and shared; '
            + 'both sides must share one new name instead'
        )
        _reject(state, node=statement, reason=msg)
    if _CONDITION_PORT in first.body.input_names or _CONDITION_PORT in second.body.input_names:
        msg = (
            'the condition travels on a reserved port, so a body input with that name would collide; '
            + 'condition conflicts with a branch input; rename one of them'
        )
        _reject(state, node=statement, reason=msg)


def _wire_branch_inputs(
    state: _LoweringState, instance: str, first: _Arm, second: _Arm, test: ast.expr
) -> dict[str, _CapturedValue]:
    """Supply the branch condition and add dependencies for region inputs."""
    given: dict[str, _CapturedValue] = {}
    _wire(state, instance=instance, port=_CONDITION_PORT, value=_lower_value(state, test), given=given)
    read = first.child.input_shapes.keys() | second.child.input_shapes.keys()
    for name in sorted(read):
        _wire(state, instance=instance, port=name, value=state.names[name], given=given)
    return given


def _body_state_names(body: list[ast.stmt]) -> set[str]:
    """Return the state names a loop body assigns, at any nesting depth."""
    assigned: set[str] = set()
    for node in body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            assigned.add(node.targets[0].id)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            # A `_` element discards its arm, so it never carries across iterations.
            assigned.update(elt.id for elt in node.targets[0].elts if isinstance(elt, ast.Name) and elt.id != '_')
        elif isinstance(node, ast.If):
            assigned.update(_body_state_names([*node.body, *node.orelse]))
        elif isinstance(node, ast.While):
            assigned.update(_body_state_names(node.body))
    return assigned


def _lower_loop(state: _LoweringState, statement: ast.While) -> None:
    """Lower a while statement to a resumable loop control task."""
    body: list[ast.stmt] = list(statement.body)
    test: ast.expr = statement.test
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
        update = ast.Assign(targets=[ast.Name(id=test.id, ctx=ast.Store())], value=copy.deepcopy(statement.test))
        ast.copy_location(update, statement.test)
        ast.copy_location(update.targets[0], statement.test)
        body.append(update)
    if statement.orelse or not isinstance(test, ast.Name) or test.id not in state.names:
        msg = (
            'the loop runs again from one stored true/false value each pass and has no other exit; '
            + 'while loops need a named check and no else'
        )
        _reject(state, node=statement, reason=msg)
    condition = test.id
    child = _collect_region_inputs(state, statements=body)
    # Loop state is read from the previous iteration, including values rebound in the body.
    # Branches in the body assign loop state through their arms, and nested loops through
    # their own state, so both join it; every name still starts from an enclosing binding.
    assigned = _body_state_names(body)
    for name in assigned:
        if name not in state.names:
            msg = (
                'loop state comes from enclosing names, so unknown names have nothing to start from; '
                + f'set {name!r} before the loop instead'
            )
            _reject(state, node=statement, reason=msg)
        shape = state.names[name].boundary_shape
        child.input_shapes[name] = shape
        child.names[name] = _Reference(None, port=name, shape=shape)
    if condition not in assigned:
        msg = 'without an update the loop never ends; ' + 'update the check inside the loop body instead'
        _reject(state, node=statement, reason=msg)
    for node in body:
        if isinstance(node, ast.If):
            _lower_branch(child, statement=node)
            continue
        if isinstance(node, ast.While):
            _lower_loop(child, statement=node)
            continue
        if not isinstance(node, ast.Assign):
            msg = 'loop bodies only record task calls, branches, and loops; ' + 'move anything else into a task instead'
            _reject(state, node=node, reason=msg)
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            _lower_unpack(child, node, rebind=True)
            continue
        _lower_assignment(child, node, rebind=True)
    outputs: dict[str, _Reference] = {name: child.names[name] for name in assigned}
    body_spec = _lower_region_body(child, outputs=outputs)
    instance = _claim_name(state, f'loop_{len(state.tasks) + 1}')
    given: dict[str, _CapturedValue] = {}
    _route_region(state, child=child, instance=instance, given=given)
    state.tasks.append(LoopControl(name=instance, inputs=given, body=body_spec, condition_port=condition))
    for name in assigned:
        state.names[name] = _Reference(instance, port=name, shape=child.names[name].shape)


def _walk_region(statements: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield every node of each region statement, in order."""

    def walk(node: ast.AST, local: frozenset[str]) -> Iterator[ast.AST]:
        if isinstance(node, ast.Name) and node.id in local:
            return
        yield node
        if isinstance(node, (ast.ListComp, ast.DictComp)):
            for generator in node.generators:
                yield from walk(generator.iter, local)
                local = local.union(part.id for part in ast.walk(generator.target) if isinstance(part, ast.Name))
                for condition in generator.ifs:
                    yield from walk(condition, local)
            members = (node.elt,) if isinstance(node, ast.ListComp) else (node.key, node.value)
            for member in members:
                yield from walk(member, local)
        else:
            for child in ast.iter_child_nodes(node):
                yield from walk(child, local)

    for stmt in statements:
        yield from walk(stmt, frozenset())


def _assigned_names(statements: list[ast.stmt]) -> set[str]:
    """Return the plain names a region body binds, at any nesting depth."""
    return {
        node.id for node in _walk_region(statements) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }


def _callee_ids(statements: list[ast.stmt], enclosing: Mapping[str, _Reference]) -> set[int]:
    """Return the identities of called expressions and unshadowed module bases."""
    callees: set[int] = set()
    for node in _walk_region(statements):
        if not isinstance(node, ast.Call):
            continue
        callees.add(id(node.func))
        # Dotted calls read through a module, not a wire; a base shadowing an
        # enclosing wire stays a read so the call rejects the ambiguity.
        func: ast.expr = node.func
        while isinstance(func, ast.Attribute):
            func = func.value
        if isinstance(func, ast.Name) and func.id not in enclosing:
            callees.add(id(func))
    return callees


def _member_test_skips(state: _LoweringState, statements: list[ast.stmt]) -> set[int]:
    """Return the identities of names in a member-test position.

    A compared enum member resolves when the graph is built and never
    travels as a region input, so collection skips it; the tested expression
    is collected as usual. An unknown compared name skips too, so the
    member matcher reports the spelling instead of a generic rejection.
    """
    skipped: set[int] = set()
    for node in _walk_region(statements):
        compared = _identity_compare(node)
        if compared is None:
            continue
        left, right, _ = compared
        for value, other in ((left, right), (right, left)):
            if _resolve_enum_member(state, other) is not None or (
                _compares_wire_to_name(state, value, other) and not _known_name(state, other)
            ):
                skipped.update(id(part) for part in ast.walk(other) if isinstance(part, ast.Name))
    return skipped


def _collect_region_inputs(state: _LoweringState, statements: list[ast.stmt]) -> _LoweringState:
    """Collect the enclosing values a nested body reads as region inputs."""
    # Names read in the body become inputs of the nested graph. Calls are not values.
    assigned = _assigned_names(statements)
    callees = _callee_ids(statements, state.names)
    skipped = _member_test_skips(state, statements)
    reads: dict[str, ast.Name] = {}
    for node in _walk_region(statements):
        if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        if node.id in assigned or id(node) in callees or id(node) in skipped or node.id in reads:
            continue
        reads[node.id] = node
    child = _LoweringState(state.definition, stack=state.stack)
    for name in sorted(reads):
        if name not in state.names:
            msg = (
                'a branch or loop body only sees names defined around it; '
                + f'{name!r} is not known here; assign it before the branch or loop instead'
            )
            _reject(state, node=reads[name], reason=msg)
        shape = state.names[name].boundary_shape
        child.input_shapes[name] = shape
        child.names[name] = _Reference(None, port=name, shape=shape)
    for name in sorted(assigned):
        if name in state.names:
            shape = state.names[name].boundary_shape
            child.input_shapes[name] = shape
            child.names[name] = _Reference(None, port=name, shape=shape)
    return child


def _route_region(
    state: _LoweringState, child: _LoweringState, instance: str, given: dict[str, _CapturedValue]
) -> None:
    """Route the enclosing values a nested region reads."""
    for name in child.input_shapes:
        if name in state.names:
            _wire(state, instance=instance, port=name, value=state.names[name], given=given)


def _bind_call_condition(state: _LoweringState, test: ast.Call) -> ast.Name:
    """Lower a call condition to a fresh binding."""
    name = 'condition'
    count = 2
    while name in state.names:
        name = f'condition_{count}'
        count += 1
    bound = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=test)
    ast.copy_location(bound, test)
    ast.copy_location(bound.targets[0], test)
    _lower_assignment(state, statement=bound)
    return ast.Name(id=name, ctx=ast.Load())


def _lower_region_body(state: _LoweringState, outputs: dict[str, _Reference]) -> GraphIR:
    """Lower collected region state to a nested graph template."""
    endpoints: dict[str, OutputTree] = {name: _endpoint_tree(value) for name, value in outputs.items()}
    return GraphIR(
        steps=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        outputs=endpoints,
        input_declaration=PortNamespaceDeclaration(fields=tuple(state.input_shapes.items())),
    )


def _call_target_name(state: _LoweringState, expression: ast.expr) -> str:
    """Return the name of a direct call site, rejecting shadowed or indirect calls."""
    if not isinstance(expression, ast.Call):
        msg = (
            'calls resolve by module-level name to importable declarations; '
            + 'call tasks and graphs by their plain names instead'
        )
        _reject(state, node=expression, reason=msg)
    if isinstance(expression.func, ast.Name):
        if expression.func.id in state.names:
            msg = (
                'a name cannot be both a wire and a declaration; '
                + f'{expression.func.id!r} is also used as a result name; rename one of them instead'
            )
            _reject(state, node=expression, reason=msg)
        return expression.func.id
    if isinstance(expression.func, ast.Attribute):
        return _dotted_name(state, expression=expression)
    msg = (
        'calls resolve by module-level name to importable declarations; '
        + 'call tasks and graphs by their plain names instead'
    )
    _reject(state, node=expression, reason=msg)


def _split_dotted(expression: ast.Call) -> tuple[str, list[str]] | None:
    """Split a dotted call target into its base name and attributes, innermost first."""
    if not isinstance(expression.func, ast.Attribute):
        return None
    node: ast.expr = expression.func
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return node.id, parts


def _dotted_name(state: _LoweringState, expression: ast.Call) -> str:
    """Return the last attribute of a dotted call target like `my_module.add`."""
    split = _split_dotted(expression)
    if split is None:
        msg = (
            'calls resolve by module-level name to importable declarations; '
            + 'call tasks and graphs by their plain names instead'
        )
        _reject(state, node=expression, reason=msg)
    base, parts = split
    if base in state.names:
        msg = (
            'a name cannot be both a wire and a declaration; '
            + f'{base!r} is also used as a result name; rename one of them instead'
        )
        _reject(state, node=expression, reason=msg)
    return parts[0]


def _registered_target(
    state: _LoweringState, expression: ast.expr, name: str
) -> FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle:
    """Return the task handle or graph behind a call target."""
    namespace = state.definition.function.__globals__
    label = name
    if isinstance(expression, ast.Call) and isinstance(expression.func, ast.Attribute):
        target, label = _resolve_dotted(state, expression=expression)
    else:
        target = namespace.get(name)
    if isinstance(target, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle)):
        return target
    if target is None and label in vars(builtins):
        msg = (
            'built-ins run as plain Python with no record kept; '
            + f'built-in {label!r} cannot run here; wrap it in a task instead'
        )
        _reject(state, node=expression, reason=msg)
    if target is None and label not in namespace:
        msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
        _reject(state, node=expression, reason=msg)
    msg = (
        'only registered declarations carry input and output contracts; '
        + f'unregistered call {label!r}; add `@task` or `@graph` above it instead'
    )
    _reject(state, node=expression, reason=msg)


def _resolve_dotted(state: _LoweringState, expression: ast.Call) -> tuple[t.Any, str]:
    """Resolve a dotted call target through modules, returning the declaration and its path."""
    split = _split_dotted(expression)
    assert split is not None, 'dotted targets are validated before resolution'
    base, parts = split
    namespace = state.definition.function.__globals__
    dotted = '.'.join([base, *reversed(parts)])
    target = namespace.get(base)
    if target is None:
        msg = 'calls must name an importable declaration; ' + f'unknown name {dotted!r}; check the spelling instead'
        _reject(state, node=expression, reason=msg)
    if not inspect.ismodule(target):
        msg = (
            'calls resolve through modules to registered declarations; '
            + f'{base!r} is not a module; import the module instead'
        )
        _reject(state, node=expression, reason=msg)
    for attr in reversed(parts):
        target = getattr(target, attr, None)
        if target is None:
            msg = 'calls must name an importable declaration; ' + f'unknown name {dotted!r}; check the spelling instead'
            _reject(state, node=expression, reason=msg)
    return target, dotted


def _claim_name(state: _LoweringState, name: str) -> str:
    """Return a step name unused in this graph body."""
    state.used[name] += 1
    count = state.used[name]
    taken: set[str] = {step.name for step in state.tasks}
    instance = name if count == 1 else f'{name}_{count}'
    while instance in taken:
        count += 1
        instance = f'{name}_{count}'
    state.used[name] = count
    if state.checkpoint is not None:
        state.dependencies.append(Dependency(state.checkpoint, instance, source_port='', target_port=''))
    return instance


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


def _solved_spec(
    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle,
    arguments: Mapping[str, _CallInput],
    *,
    spec: TaskIR,
    result_port: str,
) -> TaskIR:
    """Solve a generic result from the types of the supplied arguments."""
    typevars, output_var = _typevar_solution(target)
    if output_var is None or not result_port:
        return spec
    kinds: list[type] = []
    tainted = False
    for name in typevars.get(output_var, []):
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
    name = _call_target_name(state, expression=source)
    handle = _registered_target(state, expression=source, name=name)
    if state.helper and not getattr(handle, 'helper', False):
        msg = f'helper graph `{state.key}` cannot contain non-helper or control-flow step `{name}`.'
        raise GraphTypeCheckError(msg)
    if state.deferred is not None:
        msg = (
            'deferred operands and branches run only when selected, so a call inside one would '
            + 'speculatively dispatch a child process; bind the call on its own line first '
            + 'and use its result here instead'
        )
        _reject(state, node=state.deferred, reason=msg)
    target: TaskIR | GraphIR = (
        _lower_graph(handle, stack=state.stack) if isinstance(handle, GraphHandle) else handle._task_spec
    )
    inputs = target.input_declaration
    if isinstance(handle, CalcJobTaskHandle):
        assert all(field != 'metadata' for field, _ in inputs.fields), 'CalcJob metadata is not a graph input'
    keywords = _bind_positional(state, expression=source, name=name, inputs=inputs)
    instance = _claim_name(state, name)
    values, given = _lower_call_inputs(state, instance=instance, name=name, inputs=inputs, keywords=keywords)
    if missing := _missing_required_inputs(inputs, values):
        msg = (
            'required inputs must be wired before the graph is stored; '
            + f'task {name!r} is missing required inputs: {missing}; pass them as call arguments'
        )
        _reject(state, node=source, reason=msg)
    if not isinstance(handle, GraphHandle):
        assert isinstance(target, TaskIR)
        target = _solved_spec(handle, values, spec=target, result_port=target.result_port)
    if isinstance(target, GraphIR):
        state.tasks.append(GraphCall(name=instance, inputs=given, body=target))
    else:
        state.tasks.append(TaskCall(name=instance, inputs=given, spec=target))
    # Helpers evaluate inline with the parent step and keep no checkpoint of their own.
    if (
        (isinstance(handle, FunctionTaskHandle) or isinstance(handle, GraphHandle))
        and handle.checkpoint
        and not state.helper
        and not handle.helper
    ):
        _insert_checkpoint_boundary(state)
    return _Reference(instance, port=target.result_port, shape=target.result_shape)


def _bind_positional(
    state: _LoweringState, expression: ast.Call, name: str, inputs: PortNamespaceDeclaration
) -> list[ast.keyword]:
    """Bind positional arguments through declared input order, like the explicit keywords."""
    if not expression.args:
        keywords = list(expression.keywords)
    else:
        order: list[str] = [field for field, _ in inputs.fields]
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
        reference = _lower_value(state, keyword.value)
        if not isinstance(reference, _Reference) or not isinstance(reference.shape, PortNamespaceDeclaration):
            msg = (
                'spreading copies a whole namespace wire by wire, so only a namespace-typed name spreads; '
                + f'`{label}` is not a namespace; wire its ports one by one instead'
            )
            _reject(state, node=keyword, reason=msg)
        shape = reference.shape
        for field_name, _ in shape.fields:
            if not any(field_name == target for target, _ in inputs.fields):
                msg = (
                    f'`**{label}` field `{field_name}` matches no input of `{name}`; '
                    + 'spread a namespace matching the task inputs instead'
                )
                _reject(state, node=keyword, reason=msg)
        provides = {field_name for field_name, _ in shape.fields}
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


def _lower_call_inputs(
    state: _LoweringState, *, instance: str, name: str, inputs: PortNamespaceDeclaration, keywords: list[ast.keyword]
) -> tuple[dict[str, _CallInput], dict[str, _CapturedValue]]:
    """Lower arguments in source order into literal inputs and dependencies."""
    seen: set[str] = set()
    values: dict[str, _CallInput] = {}
    given: dict[str, _CapturedValue] = {}
    for keyword in keywords:
        port = keyword.arg
        assert port is not None
        if port in seen:
            msg = 'one port takes one value; ' + f'duplicate input {port!r}; pass it once'
            _reject(state, node=keyword, reason=msg)
        seen.add(port)
        try:
            shape = inputs.select(port)
        except KeyError:
            msg = (
                'calls wire against declared contracts; '
                + f'{port!r} is not an input of {name!r}; check the spelling instead'
            )
            _reject(state, node=keyword, reason=msg)
        for path, argument in _lower_input(state, path=port, expression=keyword.value, shape=shape):
            values[path] = argument
            if isinstance(argument, dict):
                _place(given, path, copy.deepcopy(argument))
            elif argument is not None:
                _wire(state, instance, path, argument, given)
    return values, given


def _missing_required_inputs(
    shape: PortNamespaceDeclaration, arguments: Mapping[str, _CallInput], prefix: str = ''
) -> list[str]:
    """Check that all required ports have an argument."""
    missing: list[str] = []
    for name, child in shape.fields:
        path = f'{prefix}.{name}' if prefix else name
        if isinstance(child, PortNamespaceDeclaration):
            # A dictionary display binds fields separately, unlike an expression supplying the whole namespace.
            if not isinstance(arguments.get(path), _Reference):
                missing.extend(_missing_required_inputs(child, arguments, prefix=path))
        elif child.required and arguments.get(path) is None:
            missing.append(path)
    return missing


def _wire(
    state: _LoweringState,
    instance: str,
    port: str,
    value: _Value,
    given: dict[str, _CapturedValue],
) -> None:
    """Store a literal input or add a value dependency from a graph input or step output."""
    if isinstance(value, Literal):
        _place(given, port, value.value)
    else:
        source = Source.GRAPH_INPUT if value.task is None else value.task
        state.dependencies.append(Dependency(source, target=instance, source_port=value.port, target_port=port))


def _lower_input(
    state: _LoweringState, *, path: str, expression: ast.expr, shape: PortDeclaration
) -> Iterator[tuple[str, _CallInput]]:
    """Resolve a leaf or expand dictionary syntax for a declared input namespace.

    An explicit `None` means absent unless the contract accepts it, so dropped
    `None` literals read as not provided.
    """
    if isinstance(expression, ast.Constant) and expression.value is None and _drops_none_value(shape):
        yield path, None
        return
    if isinstance(expression, ast.Dict) and isinstance(shape, PortNamespaceDeclaration):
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
                child = shape.select(name)
            except KeyError:
                msg = (
                    'namespaces wire against declared contracts; '
                    + f'{name!r} is not a declared name here; check the spelling instead'
                )
                _reject(state, node=expression, reason=msg)
            seen.add(name)
            yield from _lower_input(state, path=f'{path}.{name}', expression=value, shape=child)
        return
    if isinstance(expression, ast.Dict):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
            for key, item in zip(expression.keys, expression.values, strict=True):
                try:
                    ast.literal_eval(item)
                except (ValueError, TypeError):
                    name = f' `{key.value}`' if isinstance(key, ast.Constant) and isinstance(key.value, str) else ''
                    msg = (
                        'dictionary syntax for fixed namespaces must be known before anything runs; '
                        + f'dictionary entry{name} must be a literal value; '
                        + 'compute it in a task or pass the whole mapping instead'
                    )
                    _reject(state, node=item, reason=msg)
            msg = (
                'a mapping here either spells out fixed inputs or points at a whole input, nothing in between; '
                + 'dictionary-valued ports require a literal value or a reference to the whole port'
            )
            _reject(state, node=expression, reason=msg)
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
    inputs.step_name(state)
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
                BinaryOperation(operation=operation, left=left.expression, right=right.expression),
                infer_arithmetic_type(operation, left.value_type, right.value_type),
            )
        if isinstance(source, ast.UnaryOp):
            if isinstance(source.op, ast.Not):
                operand = _lower_operand(state, inputs, source.operand)
                return _Operand(NotOperation(operand=operand.expression), infer_not_type(operand.value_type))
            unary_operators: dict[type[ast.unaryop], UnaryOperator] = {
                ast.UAdd: UnaryOperator.POS,
                ast.USub: UnaryOperator.NEG,
            }
            if (unary := unary_operators.get(type(source.op))) is None:
                _reject(state, node=source, reason=_unsupported_reason(source))
            operand = _lower_operand(state, inputs, source.operand)
            return _Operand(
                UnaryOperation(operation=unary, operand=operand.expression), infer_unary_type(unary, operand.value_type)
            )
        if len(source.ops) > 1:
            return _lower_chained_comparison(state, inputs, source)
        if isinstance(source.ops[0], (ast.In, ast.NotIn)):
            left = _lower_operand(state, inputs, source.left)
            right = _lower_operand(state, inputs, source.comparators[0])
            check = _application('membership', (left, right))
            if isinstance(source.ops[0], ast.NotIn):
                return _Operand(NotOperation(operand=check.expression), check.value_type)
            return check
        if isinstance(source.ops[0], (ast.Is, ast.IsNot)):
            if (member := _lower_enum_test(state, inputs, source)) is not None:
                return member
        if (comparison := _COMPARISON_SYNTAX.get(type(source.ops[0]))) is None:
            _reject(state, node=source, reason=_unsupported_reason(source))
        left = _lower_operand(state, inputs, source.left)
        right = _lower_operand(state, inputs, source.comparators[0])
        return _Operand(
            Comparison(operation=comparison, left=left.expression, right=right.expression),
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
    return test if operation == 'is_member' else _Operand(NotOperation(operand=test.expression), test.value_type)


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
        ComparisonChain(operations=tuple(operations), operands=tuple(operand.expression for operand in operands)),
        LeafType(types=(bool,)),
    )


def _lower_boolop(state: _LoweringState, inputs: _ExpressionInputs, source: ast.BoolOp) -> _Operand:
    """Lower `and`/`or` left-associatively, keeping every deferred side pure."""
    inputs.step_name(state)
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
    combined = operands[0].expression
    for following in operands[1:]:
        combined = BooleanOperation(operation=operation, left=combined, right=following.expression)
    return _Operand(combined, LeafType(types=(bool,)))


def _lower_ifexp(state: _LoweringState, inputs: _ExpressionInputs, source: ast.IfExp) -> _Operand:
    """Lower a ternary, allowing process calls in the condition but not the branches."""
    inputs.step_name(state)
    try:
        condition = _lower_operand(state, inputs, source.test)
        body = _lower_operand(replace(state, deferred=state.deferred or source.body), inputs, source.body)
        orelse = _lower_operand(replace(state, deferred=state.deferred or source.orelse), inputs, source.orelse)
        value_type = infer_conditional_type(condition.value_type, body.value_type, orelse.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return _Operand(
        Conditional(condition=condition.expression, body=body.expression, orelse=orelse.expression), value_type
    )


def _application(name: str, operands: tuple[_Operand, ...]) -> _Operand:
    return _Operand(
        Application(name=name, operands=tuple(item.expression for item in operands)),
        operation_spec(name).infer(tuple(item.value_type for item in operands)),
    )


def _lower_call_expression(state: _LoweringState, inputs: _ExpressionInputs, source: ast.Call) -> _Reference | _Operand:
    target = source.func
    scope = state.definition.function.__globals__
    candidate: object = None
    if isinstance(target, ast.Name) and target.id not in state.names and target.id not in state.locals:
        candidate = scope.get(target.id, getattr(builtins, target.id, None))
    elif (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id not in state.names
        and target.value.id not in state.locals
        and scope.get(target.value.id) is builtins
    ):
        candidate = getattr(builtins, target.attr, None)
    if (operation := builtin_operation(candidate)) is not None:
        if source.keywords or any(isinstance(item, ast.Starred) for item in source.args):
            _reject(
                state, node=source, reason='builtin calls in graph expressions require explicit positional arguments'
            )
        inputs.step_name(state)
        try:
            return _application(operation, tuple(_lower_operand(state, inputs, item) for item in source.args))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))
    if isinstance(source.func, ast.Attribute):
        parent = source.func.value
        if (
            isinstance(parent, ast.Name)
            and parent.id == 'int'
            and parent.id not in state.names
            and parent.id not in state.locals
            and state.definition.function.__globals__.get(parent.id, int) is int
        ):
            return _lower_member_call(state, inputs, source, source.func, on_int_type=True)
        split = _split_dotted(source)
        if split is None or (
            split[0] in state.locals
            or (split[0] in state.names and not inspect.ismodule(state.definition.function.__globals__.get(split[0])))
        ):
            return _lower_member_call(state, inputs, source, source.func)
    return _lower_process_call(state, source)


def _lower_member_call(
    state: _LoweringState,
    inputs: _ExpressionInputs,
    source: ast.Call,
    target: ast.Attribute,
    *,
    on_int_type: bool = False,
) -> _Operand:
    inputs.step_name(state)
    try:
        receiver = None if on_int_type else _lower_operand(state, inputs, target.value)
    except GraphTypeCheckError as exception:
        _reject(state, node=target, reason=str(exception))
    if receiver is not None and (operation := method_operation(receiver.value_type, target.attr)) is not None:
        if source.keywords or any(isinstance(item, ast.Starred) for item in source.args):
            _reject(
                state, node=source, reason='method calls in graph expressions require explicit positional arguments'
            )
        try:
            return _application(operation, (receiver, *(_lower_operand(state, inputs, item) for item in source.args)))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))

    try:
        receiver_type = InlineType.INT if receiver is None else member_receiver_type(receiver.value_type)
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
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    expression = MemberCall(
        receiver_type=receiver_type,
        member=member,
        receiver=None if receiver is None else receiver.expression,
        arguments={name: item.expression for name, item in arguments.items()},
    )
    return _Operand(expression, expression.value_type)


def _lower_value(
    state: _LoweringState, expression: ast.expr, *, allow_call: bool = False, place_literal: bool = False
) -> _Value:
    """Place any steps needed by the AST expression, or return an existing value."""
    inputs = _ExpressionInputs()
    value = _lower_expression(state, inputs, expression, allow_call=allow_call)
    if isinstance(value, _Reference):
        return value
    if isinstance(value, Literal) and not place_literal and not isinstance(value.value, bytes):
        return value
    operand = inputs.read(state, value)
    instance = inputs.step_name(state)
    step = ExprStep(
        name=instance, expression=operand.expression, input_type=NamespaceType(fields=tuple(inputs.types.items()))
    )
    state.tasks.append(step)
    result_type = step.output_type.select('result')
    assert isinstance(result_type, LeafType)
    return _Reference(instance, port='result', shape=result_type)


def _lower_fstring(state: _LoweringState, inputs: _ExpressionInputs, source: ast.JoinedStr) -> Literal | _Operand:
    if not source.values:
        return Literal(value='')
    first = source.values[0]
    if len(source.values) == 1 and isinstance(first, ast.Constant) and isinstance(first.value, str):
        return Literal(value=first.value)
    inputs.step_name(state)
    parts: list[ValueExpr] = []
    for item_node in source.values:
        if isinstance(item_node, ast.Constant) and isinstance(item_node.value, str):
            parts.append(Literal(value=item_node.value))
            continue
        assert isinstance(item_node, ast.FormattedValue)
        if item_node.conversion != -1:
            _reject(state, node=item_node, reason='f-string formatting does not support conversion flags')
        spec = ''
        if item_node.format_spec is not None:
            assert isinstance(item_node.format_spec, ast.JoinedStr)
            for item in item_node.format_spec.values:
                if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                    _reject(state, node=item_node, reason='f-string formatting needs a literal format spec')
                spec += item.value
        try:
            operand = _lower_operand(state, inputs, item_node.value)
            check_format_type(spec, operand.value_type)
        except GraphTypeCheckError as exception:
            _reject(state, node=item_node, reason=str(exception))
        parts.append(FormatValue(operand=operand.expression, spec=spec))
    result = parts[0]
    for part in parts[1:]:
        result = BinaryOperation(operation=BinaryOperator.ADD, left=result, right=part)
    return _Operand(result, LeafType(types=(str,)))


def _lower_expression(
    state: _LoweringState, inputs: _ExpressionInputs, expression: ast.expr, *, allow_call: bool = False
) -> Literal | _Reference | _Operand:
    """Resolve an AST node to a literal, a graph endpoint, or an evaluator operand."""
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
        if expression.id not in state.names:
            msg = (
                'names only exist after a call or an input introduces them; '
                + f'{expression.id!r} is not known here; assign it on an earlier line instead'
            )
            _reject(state, node=expression, reason=msg)
        return state.names[expression.id]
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


def _unsupported_reason(expression: ast.expr) -> str:
    """Explain one unsupported expression with its working alternative."""
    for kinds, guidance in _VALUE_REJECTIONS.items():
        if isinstance(expression, kinds):
            return guidance
    return 'put this calculation in a task instead'


def _lower_comprehension(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.ListComp | ast.DictComp
) -> _Operand:
    inputs.step_name(state)
    if len(source.generators) != 1 or source.generators[0].is_async:
        _reject(state, node=source, reason='comprehensions support one synchronous iteration source')
    generator = source.generators[0]
    target = generator.target
    targets = target.elts if isinstance(target, ast.Tuple) else [target]
    if not all(isinstance(item, ast.Name) for item in targets):
        _reject(state, node=target, reason='comprehension targets must be plain names')
    names = [item.id for item in targets if isinstance(item, ast.Name)]
    try:
        iterable = _lower_operand(state, inputs, generator.iter)
        types = iteration_types(iterable.value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=generator.iter, reason=str(exception))
    if len(types) != len(names) or len(set(names)) != len(names):
        _reject(state, node=target, reason='comprehension targets must match the iteration member shape')
    slots = tuple(f'local_{source.lineno}_{source.col_offset}_{index}' for index in range(len(names)))
    bindings = {
        name: _Operand(Reference(path=slot), kind) for name, slot, kind in zip(names, slots, types, strict=True)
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
        Comprehension(
            source=iterable.expression,
            slots=slots,
            filters=tuple(predicate.expression for predicate in filters),
            key=None if key is None else key.expression,
            value=value.expression,
        ),
        value_type,
    )


def _lower_display(
    state: _LoweringState, inputs: _ExpressionInputs, source: ast.List | ast.Dict, *, allow_call: bool
) -> _Operand:
    inputs.step_name(state)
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
        inputs.step_name(state)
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
        graph_input = isinstance(value, _Reference) and value.task is None
        if port == attr and not graph_input and not isinstance(value, Literal):
            return value
        if isinstance(node, ast.Attribute):
            try:
                if (operation := projection_operation(value_type, attr)) is not None:
                    return _application(operation, (inputs.read(state, value),))
                if attr in INT_PROPERTIES:
                    receiver = inputs.read(state, value)
                    if member_receiver_type(receiver.value_type) is not InlineType.INT:
                        msg = 'integer properties in graph expressions require an int receiver.'
                        raise GraphTypeCheckError(msg)
                    member = MemberAccess(member=attr, receiver=receiver.expression)
                    return _Operand(member, member.value_type)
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
    assert isinstance(value, _Reference) and isinstance(value.shape, PortNamespaceDeclaration)
    path = f'{port}.{attr}' if port else attr
    try:
        shape = input_field(value.shape, attr)
    except KeyError:
        msg = (
            'selection follows the declared inputs and outputs; '
            + f'{path!r} is not a declared field; check the spelling instead'
        )
        _reject(state, node=node, reason=msg)
    return _Reference(value.task, port=path, shape=shape)


def _lower_graph(handle: GraphHandle, stack: tuple[str, ...]) -> GraphIR:
    """Lower a graph and its callees, rejecting recursive calls."""
    definition = handle._definition
    key = definition.key
    if key in stack:
        msg = (
            "a call copies the callee's steps into the graph, so self-reference never ends; "
            + f'Recursive graph call: {" -> ".join((*stack, key))}; express repetition with a while loop instead'
        )
        raise GraphLanguageError(msg)
    result = _lower_function(_LoweringState(definition, stack=(*stack, key), helper=handle.helper))
    return replace(result, helper=True) if handle.helper else result
