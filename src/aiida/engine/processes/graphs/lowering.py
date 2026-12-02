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
    _BYTES_ENCODINGS,
    Attribute,
    BinaryOperation,
    BuiltinCall,
    Comparison,
    DictComprehension,
    Expression,
    FormatField,
    FormattedString,
    Index,
    IsMember,
    IsNone,
    ListComprehension,
    Literal,
    Reference,
    Slice,
    UnaryOperation,
    literal,
    ref,
)
from aiida.engine.processes.graphs.inputs import _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    _CONDITION_PORT,
    _GRAPH_IR_ERROR_RETURN_VERSION,
    BranchControl,
    Dependency,
    Endpoint,
    ExpressionTask,
    GraphIR,
    LoopControl,
    MapControl,
    OutputTree,
    ProcessTask,
    Route,
    SubgraphTask,
    TaskIR,
)
from aiida.engine.processes.graphs.par_map import par_map
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.results import Err, Ok, _error_types, _result_contract
from aiida.engine.processes.graphs.shapes import (
    Forward,
    LeafShape,
    NamespaceShape,
    Shape,
    json_default,
    namespace_shape_for,
    shape_for_annotation,
)
from aiida.engine.processes.graphs.tasks import (
    CalcJobTaskHandle,
    FunctionTaskHandle,
    PortDeclaration,
    WorkChainTaskHandle,
    _build_task,
    _typevar_solution,
)
from aiida.engine.processes.ports import _node_type
from aiida.engine.processes.workchains.workchain import WorkChain
from aiida.orm import Bool, Float, Int

__all__ = ('Forward', 'GraphHandle', 'dataflow', 'graph', 'par_map', 'task')

P = t.ParamSpec('P')
R = t.TypeVar('R')


# Value forms the language rejects, with the guidance each carries. The key sets
# are the unsupported list; anything missing here reports the generic fallback.
_VALUE_REJECTIONS: dict[tuple[type[ast.expr], ...], str] = {
    (ast.BoolOp, ast.Compare): (
        'operators compute a new value, which only a task can create and record; '
        + 'put this check in a task and use its result instead'
    ),
    (ast.IfExp,): 'an inline conditional evaluates Python instead of branching; write this as if and else instead',
    (ast.NamedExpr,): (
        '`:=` binds a wire where it runs, so it cannot sit inside an inline calculation; '
        + 'bind the value on its own line first instead'
    ),
    (ast.Subscript,): (
        'untyped subscripts cannot select statically; '
        + 'index a typed `list[T]`/`dict[str, T]`/`str` wire or slice it inline instead'
    ),
    (ast.Starred,): (
        'each input wires by name, so spreading a sequence hides which is which; '
        + 'cannot unpack here; list each input by name instead'
    ),
    (ast.JoinedStr,): 'formatting is computation; build this text in a task instead',
    (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp): (
        'only `[element for item in values]` over a `list` input or an earlier comprehension runs inline; '
        + 'other forms need a task instead'
    ),
    (ast.Lambda,): 'anonymous functions carry no importable declaration; write a task instead',
    (ast.Call,): 'nested calls hide a call site; put the inner call on its own line first',
    (ast.Dict,): 'outputs stay flat leaves; list each output by name instead of nesting them',
    (ast.List, ast.Tuple, ast.Set): 'collections enter as declared inputs; provide collections as graph inputs instead',
    (ast.Await, ast.Yield, ast.YieldFrom): (
        'tasks run to completion on workers; tasks cannot wait or pause; write plain steps instead'
    ),
}


class GraphHandle(t.Generic[P, R]):
    """An importable source declaration that builds without executing its body."""

    def __init__(self, function: Callable[P, R]) -> None:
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
        `task_metadata` holds `CalcJob` options for each call site. Standard `metadata` passes through.
        """
        # `task_metadata` carries `CalcJob` options for each call site, not graph inputs.
        task_metadata = inputs.pop('task_metadata', None)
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
        launch_inputs = GraphProcess._launch_inputs(self.build(), dict(bound.arguments), task_metadata=task_metadata)
        if metadata is not None:
            launch_inputs['metadata'] = metadata
        return launch_inputs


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
    shape: Shape


_CapturedValue: t.TypeAlias = '_Reference | int | float | str | bool | dict[str, _CapturedValue] | None'
_ReferenceTree: t.TypeAlias = '_Reference | dict[str, _ReferenceTree]'


@dataclass
class _PartialBinding:
    """A `partial` bound in one graph body, fixing some inputs of a task or graph.

    The binding places nothing: it records the ultimate target and the fixed
    input values captured at declaration time. Each fixed value is a lowered
    `_CapturedValue` holding declaration-time references, so a later rebinding
    of the same name cannot change it. Each use merges these with its own
    arguments into one ordinary placement. `fixed` keys are top-level input
    names; namespace values nest per field.
    """

    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle
    call_name: str
    fixed: dict[str, _CapturedValue]


@dataclass
class _LoweringState:
    """The steps, wiring, and references collected while lowering one graph body."""

    definition: _SourceDefinition
    stack: tuple[str, ...]
    tasks: list[ProcessTask | SubgraphTask | BranchControl | LoopControl | ExpressionTask | MapControl] = field(
        default_factory=list
    )
    dependencies: list[Dependency] = field(default_factory=list)
    inputs: dict[str, list[Route]] = field(default_factory=dict)
    input_shapes: dict[str, Shape] = field(default_factory=dict)
    names: dict[str, _Reference] = field(default_factory=dict)
    used: Counter[str] = field(default_factory=Counter)
    explicit_names: set[str] = field(default_factory=set)
    partials: dict[str, _PartialBinding] = field(default_factory=dict)
    synthetic_fixed: dict[str, _CapturedValue] = field(default_factory=dict)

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
    inputs: PortDeclaration | None = None,
    outputs: PortDeclaration | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> CalcJobTaskHandle: ...


@t.overload
def task(  # type: ignore[overload-overlap]
    function: type[WorkChain],
    *,
    inputs: PortDeclaration | None = None,
    outputs: PortDeclaration | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> WorkChainTaskHandle: ...


@t.overload
def task(function: Callable[P, R]) -> FunctionTaskHandle[P, R]: ...


@t.overload
def task(
    function: None = None,
) -> Callable[
    [Callable[P, R] | type[CalcJob] | type[WorkChain]],
    FunctionTaskHandle[P, R] | CalcJobTaskHandle | WorkChainTaskHandle,
]: ...


def task(
    function: Callable[..., t.Any] | type[CalcJob] | type[WorkChain] | None = None,
    *,
    inputs: PortDeclaration | None = None,
    outputs: PortDeclaration | None = None,
    errors: type[ExitCodeEnum] | UnionType | None = None,
) -> t.Any:
    """Register an importable task with static ports and fixed graph inputs.

    Accepts a task function, a `CalcJob` subclass, or a `WorkChain` subclass; task inputs
    wire task outputs and graph inputs alike. `CalcJob` tasks read their metadata from the
    launch inputs instead.

    :param function: the function, `CalcJob` subclass, or `WorkChain` subclass to decorate.
    :param inputs: names and node types inside dynamic input namespaces of a process class,
        e.g. ``{'nodes': {'text': SinglefileData}}``.
    :param outputs: names and node types of the dynamic outputs of a process class.
    :param errors: an `ExitCodeEnum` subclass, or a union of them, mapping the exit
        statuses a `CalcJob` or `WorkChain` task may finish with onto declared failures.
    :return: a callable, launchable task handle.
    """

    def decorate(target: Callable[..., t.Any] | type[CalcJob] | type[WorkChain]) -> t.Any:
        """Validate the importable task reference and construct its process wrapper."""
        if getattr(target, '__name__', None) == 'partial':
            msg = '`partial` is reserved for binding fixed inputs without an import; rename the task instead'
            raise GraphLanguageError(msg)
        if not inspect.isclass(target):
            _function_identifier(target)
        return _build_task(target, inputs=inputs, outputs=outputs, errors=errors)

    if function is not None:
        return decorate(function)

    return decorate


def dataflow() -> t.Any:
    """Declare a block of placements that may run together in a `@graph` body.

    Placements in the block wait for their inputs rather than for source order.
    The block changes nothing outside it: placements before and after still run
    around the entire block, in dependency order.

    :raises GraphLanguageError: if called directly rather than compiled as graph source.
    """
    msg = '`dataflow` is a graph declaration; use `with dataflow():` inside a `@graph` body.'
    raise GraphLanguageError(msg)


@t.overload
def graph(function: Callable[P, R]) -> GraphHandle[P, R]: ...


@t.overload
def graph(function: None = None) -> Callable[[Callable[P, R]], GraphHandle[P, R]]: ...
def graph(function: Callable[..., t.Any] | None = None) -> t.Any:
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

    def decorate(target: Callable[..., t.Any]) -> GraphHandle[t.Any, t.Any]:
        """Capture the graph source without executing its body."""
        if getattr(target, '__name__', None) == 'partial':
            msg = '`partial` is reserved for binding fixed inputs without an import; rename the graph instead'
            raise GraphLanguageError(msg)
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


def _declare_graph_inputs(state: _LoweringState, function: ast.FunctionDef) -> NamespaceShape:
    """Route every graph parameter to its input shape."""
    parameters = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    defaults = _parameter_defaults(state, function=function)
    boundary = namespace_shape_for(state.definition.hints, tuple(arg.arg for arg in parameters), defaults=defaults)
    for arg in parameters:
        if arg.arg == 'partial':
            msg = (
                '`partial` is reserved for binding fixed inputs without an import, '
                + 'so no graph input may take that name; rename the input instead'
            )
            _reject(state, node=arg, reason=msg)
        if arg.arg == 'dataflow':
            msg = (
                '`dataflow` is reserved for explicit parallel regions, '
                + 'so no graph input may take that name; rename the input instead'
            )
            _reject(state, node=arg, reason=msg)
        state.inputs[arg.arg] = []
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
    annotation = state.definition.hints.get('return')
    try:
        _success, error_codes = _result_contract(annotation)
    except GraphTypeCheckError as exception:
        _reject(state, node=function, reason=str(exception))
    if error_codes:
        return _lower_result_function(state, function=function, statements=statements, boundary=boundary)
    statements = _desugar_early_returns(state, statements, _fresh_wire(state, 'early_return'))
    if not statements or not isinstance(statements[-1], ast.Return):
        msg = (
            f'{state.key}: the final return declares the graph outputs, so without it the graph promises nothing; '
            + 'end the graph with a return declaring its outputs'
        )
        raise GraphLanguageError(msg)
    for statement in statements[:-1]:
        if isinstance(statement, ast.If):
            _lower_branch(state, statement=statement)
        elif isinstance(statement, ast.While):
            _lower_loop(state, statement=statement)
        elif isinstance(statement, (ast.For, ast.AsyncFor)):
            _lower_for(state, statement=statement)
        elif isinstance(statement, ast.With):
            _lower_dataflow(state, statement)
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
        elif isinstance(statement, ast.AugAssign):
            _lower_augassign(state, statement=statement)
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
        tasks=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        inputs={name: tuple(targets) for name, targets in state.inputs.items()},
        outputs=outputs,
        identifier=state.key,
        output_typehints=output_typehints,
        input_shape=boundary,
    )


def _lower_result_function(
    state: _LoweringState,
    *,
    function: ast.FunctionDef,
    statements: list[ast.stmt],
    boundary: NamespaceShape,
) -> GraphIR:
    """Lower a graph annotated with `Result[Success, Errors]`.

    The final return must wrap its outputs in `Ok(...)`; each top-level `if`
    with a sole `return Err(...)` and no `else` declares an early failure.
    Placements after a guard wait for it, so a taken guard fails the graph
    with the declared status instead of dispatching further tasks.
    """
    annotation = state.definition.hints.get('return')
    success, error_codes = _result_contract(annotation)
    kinds = _error_types(t.get_args(annotation)[1])
    error_enums = {get_object_loader().identify_object(kind) for kind in kinds}
    for label, code in error_codes.items():
        if code.status == 400 or label == 'ERROR_TASK_FAILED':
            msg = f'graph error `{label}` ({code.status}) conflicts with an engine exit code.'
            _reject(state, node=function, reason=msg)
    if not statements or not isinstance(statements[-1], ast.Return):
        msg = (
            f'{state.key}: the final return declares the graph outputs, so without it the graph promises nothing; '
            + 'end the graph with `return Ok(...)` declaring its outputs'
        )
        raise GraphLanguageError(msg)
    previous_guard: str | None = None
    for statement in statements[:-1]:
        start = len(state.tasks)
        guard: str | None = None
        if isinstance(statement, ast.If):
            if len(statement.body) == 1 and isinstance(statement.body[0], ast.Return):
                guard = _lower_error_guard(state, statement, statement.body[0], error_enums)
            else:
                _lower_branch(state, statement=statement)
        elif isinstance(statement, ast.While):
            _lower_loop(state, statement=statement)
        elif isinstance(statement, (ast.For, ast.AsyncFor)):
            _lower_for(state, statement=statement)
        elif isinstance(statement, ast.With):
            _lower_dataflow(state, statement)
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
        elif isinstance(statement, ast.AugAssign):
            _lower_augassign(state, statement=statement)
        else:
            _lower_assignment(state, statement=statement)
        _order_after_guard(state, previous_guard, start)
        if guard is not None:
            previous_guard = guard
    result: ast.expr | None = statements[-1].value
    if result is None:
        msg = (
            'graphs only pass along existing nodes, so a bare return with no value names nothing; '
            + 'return must use task outputs, graph inputs, or mappings of them'
        )
        _reject(state, node=statements[-1], reason=msg)
    result = _result_argument(state, result, Ok)
    start = len(state.tasks)
    outputs, output_typehints = _lower_outputs(state, result=result, annotation=success)
    _order_after_guard(state, previous_guard, start)
    return GraphIR(
        tasks=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        inputs={name: tuple(targets) for name, targets in state.inputs.items()},
        outputs=outputs,
        identifier=state.key,
        output_typehints=output_typehints,
        input_shape=boundary,
        exit_codes=dict(error_codes),
        error_enums=tuple(sorted(error_enums)),
        version=_GRAPH_IR_ERROR_RETURN_VERSION,
    )


def _result_argument(state: _LoweringState, expression: ast.expr, wrapper: type[Ok] | type[Err]) -> ast.expr:
    """Unwrap the single positional argument of an explicit result constructor."""
    if isinstance(expression, ast.Call):
        base, parts = _attribute_path(expression.func)
        if isinstance(base, ast.Name) and base.id not in state.names:
            resolved: t.Any = state.definition.function.__globals__.get(base.id)
            for part in parts:
                resolved = getattr(resolved, part, None)
            if resolved is wrapper and len(expression.args) == 1 and not expression.keywords:
                return expression.args[0]
    _reject(state, node=expression, reason=f'expected `{wrapper.__name__}(...)` with one positional argument')


def _lower_error_guard(state: _LoweringState, statement: ast.If, returned: ast.Return, error_enums: set[str]) -> str:
    """Place an outputless branch which returns a declared error when selected."""
    if statement.orelse or not error_enums or returned.value is None:
        _reject(
            state, node=returned, reason='early returns require `if condition: return Err(...)` and a Result annotation'
        )
    error = _result_argument(state, returned.value, Err)
    member = _resolve_enum_member(state, error)
    if member is None or member[0] not in error_enums:
        _reject(state, node=error, reason='Err must name a member of an exit-code enum declared in Result')
    test, condition_test, condition_member = _lower_error_condition(state, statement.test)
    instance = _claim_name(state, f'branch_{len(state.tasks) + 1}')
    given: dict[str, _CapturedValue] = {}
    _wire(state, instance=instance, port=_CONDITION_PORT, value=_lower_value(state, test), given=given)
    empty = GraphIR(tasks=(), input_shape=NamespaceShape(fields=()))
    state.tasks.append(
        BranchControl(
            name=instance,
            inputs=given,
            body=empty,
            otherwise=empty,
            condition_test=condition_test,
            condition_member=condition_member,
            return_error=member,
        )
    )
    return instance


def _lower_error_condition(
    state: _LoweringState, test: ast.expr
) -> tuple[
    ast.expr, t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'], tuple[str, str] | None
]:
    """Lower an error-guard test with the same rules as a branch condition."""
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
    elif _is_computed_bool(test):
        test = _bind_bool_condition(state, test=test)
    elif _is_ifexp(test):
        assert isinstance(test, ast.IfExp)
        cond = _fresh_wire(state, 'condition')
        state.names[cond] = _lower_ifexp(state, test)
        try:
            _bool_kind(state, test, state.names[cond].shape)
        except GraphLanguageError:
            msg = 'error guards decide between returning and continuing, so they must be true or false.'
            _reject(state, node=test, reason=msg)
        test = ast.Name(id=cond, ctx=ast.Load())
    test = _hoist_walrus(state, test)
    condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
    condition_member: tuple[str, str] | None = None
    if (none_test := _match_none_test(test)) is not None:
        test, condition_test = none_test
    elif (matched := _match_member_test(state, test)) is not None:
        test, condition_test, condition_member = matched
    return test, condition_test, condition_member


def _order_after_guard(state: _LoweringState, guard: str | None, start: int) -> None:
    """Do not start placements after an early return until its guard has passed."""
    if guard is not None:
        state.dependencies.extend(Dependency(guard, target=task.name) for task in state.tasks[start:])


def _lower_outputs(
    state: _LoweringState, result: ast.expr, annotation: object | None = None
) -> tuple[dict[str, OutputTree], dict[str, tuple[type, ...]]]:
    """Lower the return statement to named endpoints and their type hints."""
    hints = state.definition.hints
    references = _lower_return(state, expression=result)
    returned = shape_for_annotation(annotation if annotation is not None else hints.get('return'))
    outputs: dict[str, OutputTree] = {name: _endpoint_tree(reference) for name, reference in references.items()}
    if len(outputs) == 1 and not isinstance(result, ast.Dict):
        outputs = {'result': next(iter(outputs.values()))}
    typehints: dict[str, tuple[type, ...]] = (
        {next(iter(outputs)): returned.types}
        if len(outputs) == 1
        and isinstance(returned, LeafShape)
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
    if isinstance(reference.shape, NamespaceShape):
        return {name: _endpoint_tree(field) for name, field in _fields(reference).items()}
    return Endpoint(task=reference.task, port=reference.port)


def _fields(reference: _Reference) -> dict[str, _Reference]:
    """Return one reference per field of a namespace reference."""
    assert isinstance(reference.shape, NamespaceShape)
    prefix = f'{reference.port}.' if reference.port else ''
    return {
        name: _Reference(reference.task, port=f'{prefix}{name}', shape=shape) for name, shape in reference.shape.fields
    }


_COMPUTED_RETURN_MESSAGE = (
    'computed values are not stored nodes, so graphs cannot return them directly; '
    + 'pass the value to a task and return the task output instead'
)
"""Guidance for returning an inline value instead of routing it through a task."""


def _reject_computed_output(state: _LoweringState, node: ast.AST, reference: _Reference) -> None:
    """Reject a graph output that would return a computed inline value.

    Inline expressions evaluate to a plain value for an explicit task argument; returning one
    directly would imply the graph creates data. Route computed values through a task that
    records the provenance instead.
    """
    for task in state.tasks:
        if isinstance(task, ExpressionTask) and task.name == reference.task:
            _reject(state, node=node, reason=_COMPUTED_RETURN_MESSAGE)


def _lower_return(state: _LoweringState, expression: ast.expr) -> dict[str, _ReferenceTree]:
    """Return a leaf reference, a namespace reference, or a nested mapping of those."""
    if isinstance(expression, ast.Dict):
        lowered = _lower_return_value(state, expression)
        assert isinstance(lowered, dict)
        return lowered
    reference = _lower_return_leaf(state, expression)
    if isinstance(reference.shape, NamespaceShape):
        return {'result': reference}
    port = reference.port.split('.')[-1]
    return {port: reference}


def _branch_contains_computed(task: BranchControl) -> bool:
    """Return whether a branch selection computes inline values instead of wiring task outputs."""
    from aiida.engine.processes.graphs.ir import ExpressionTask as _ExpressionTask

    def _contains_computed(tasks: tuple) -> bool:
        for child in tasks:
            if isinstance(child, _ExpressionTask) and not isinstance(child.expression, Reference):
                return True
            if isinstance(child, BranchControl) and _branch_contains_computed(child):
                return True
            body = getattr(child, 'body', None)
            if body is not None and _contains_computed(getattr(body, 'tasks', ())):
                return True
            otherwise = getattr(child, 'otherwise', None)
            if otherwise is not None and _contains_computed(getattr(otherwise, 'tasks', ())):
                return True
        return False

    return _contains_computed(task.body.tasks) or _contains_computed(task.otherwise.tasks)


def _is_computed_str(expression: ast.expr) -> bool:
    """Return whether a value node computes an inline string (`lower` or `+` on strings)."""
    if _is_lower_call(expression):
        return True
    if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
        return _is_computed_str(expression.left) or _is_computed_str(expression.right)
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return False
    return False


def _lower_return_leaf(state: _LoweringState, expression: ast.expr) -> _Reference:
    """Lower one returned leaf, rejecting computed inline values with one message."""
    if (
        _is_arithmetic(expression)
        or _is_comprehension(expression)
        or _is_bool_expr(expression)
        or _is_lower_call(expression)
        or _is_computed_str(expression)
        or _is_fstring(expression)
        or _is_len_call(expression)
        or _is_abs_call(expression)
        or _is_sum_call(expression)
        or _is_bytes_call(expression)
    ):
        _reject(state, node=expression, reason=_COMPUTED_RETURN_MESSAGE)
    if _is_ifexp(expression):
        assert isinstance(expression, ast.IfExp)
        reference = _lower_ifexp(state, expression)
        task = state.tasks[-1]
        assert isinstance(task, BranchControl)
        if _branch_contains_computed(task):
            _reject(state, node=expression, reason=_COMPUTED_RETURN_MESSAGE)
        _reject_computed_output(state, expression, reference)
        return reference
    loaded = _lower_value(state, expression, allow_call=True)
    if not isinstance(loaded, _Reference) or (not loaded.port and not isinstance(loaded.shape, NamespaceShape)):
        msg = 'graphs return existing nodes rather than creating data; ' + 'return a task output or graph input instead'
        _reject(state, node=expression, reason=msg)
    assert isinstance(loaded, _Reference)
    _reject_computed_output(state, expression, loaded)
    return loaded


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
    return _lower_return_leaf(state, expression)


_ARITHMETIC_BINOPS: dict[type[ast.operator], t.Literal['add', 'sub', 'mul', 'floordiv', 'mod', 'truediv']] = {
    ast.Add: 'add',
    ast.Sub: 'sub',
    ast.Mult: 'mul',
    ast.FloorDiv: 'floordiv',
    ast.Mod: 'mod',
    ast.Div: 'truediv',
}


def _is_arithmetic(node: ast.expr) -> bool:
    """Return whether a value node needs inline arithmetic lowering.

    Signed literals stay literals: ``ast.literal_eval`` already folds ``-1`` so existing
    finite-literal diagnostics keep firing on the literal itself.
    """
    if isinstance(node, ast.BinOp):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        try:
            ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return True
        return False
    return False


def _numeric_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> type[int] | type[float]:
    """Return the arithmetic kind of a leaf contract, rejecting the rest with a source diagnostic."""
    if not isinstance(shape, LeafShape):
        msg = (
            'inline arithmetic needs numbers, not collections; '
            + 'pick a numeric field or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    types = shape.types
    if types is None or not types:
        msg = (
            'inline arithmetic needs known `int` or `float` types; '
            + 'annotate the value or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    assert types is not None
    if not shape.required or type(None) in types:
        msg = (
            'inline arithmetic cannot use a nullable value that may be absent; '
            + 'wire a present number or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    kinds: set[type[int] | type[float]] = set()
    for kind in types:
        if kind is bool or kind is Bool:
            msg = '`bool` values do not support inline arithmetic; put this calculation in a task instead.'
            _reject(state, node=node, reason=msg)
        elif kind is int or issubclass(kind, Int):
            kinds.add(int)
        elif kind is float or issubclass(kind, Float):
            kinds.add(float)
        else:
            name = getattr(kind, '__name__', repr(kind))
            msg = f'inline arithmetic needs `int` or `float`, not `{name}`; ' + 'put this calculation in a task instead'
            _reject(state, node=node, reason=msg)
    if len(kinds) != 1:
        msg = (
            'inline arithmetic needs one known number type per operand; '
            + 'annotate a single `int` or `float` or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    return next(iter(kinds))


def _add_operand_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> type[int] | type[float] | type[bool]:
    """Return the `+` operand kind, accepting `bool` only for addition with `int`.

    Other operators keep rejecting `bool` through `_numeric_kind`; `bool` with `float`
    stays rejected here so only `bool + int` in either order (or `bool + bool`) mixes.
    """
    if not isinstance(shape, LeafShape):
        msg = (
            'inline `+` needs numbers or `bool`, not collections; '
            + 'pick a scalar field or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    types = shape.types
    if types is None or not types:
        msg = (
            'inline `+` needs known `int`, `float`, or `bool` types; '
            + 'annotate the value or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    assert types is not None
    if not shape.required or type(None) in types:
        msg = (
            'inline `+` cannot use a nullable value that may be absent; '
            + 'wire a present value or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    kinds: set[type[int] | type[float] | type[bool]] = set()
    for kind in types:
        if kind is bool or kind is Bool:
            kinds.add(bool)
        elif kind is int or issubclass(kind, Int):
            kinds.add(int)
        elif kind is float or issubclass(kind, Float):
            kinds.add(float)
        else:
            name = getattr(kind, '__name__', repr(kind))
            msg = f'inline `+` needs `int`, `float`, or `bool`, not `{name}`; ' + (
                'put this calculation in a task instead'
            )
            _reject(state, node=node, reason=msg)
    if len(kinds) != 1:
        msg = (
            'inline `+` needs one known type per operand; '
            + 'annotate a single `int`, `float`, or `bool` or put this calculation in a task instead'
        )
        _reject(state, node=node, reason=msg)
    return next(iter(kinds))


def _str_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> type[str]:
    """Return the string kind of a leaf contract, rejecting the rest with a diagnostic."""
    from aiida.orm import Str

    if not isinstance(shape, LeafShape):
        msg = 'inline string operations read scalar `str` leaves, not collections.'
        _reject(state, node=node, reason=msg)
    types = shape.types
    if types is None or not types:
        msg = 'inline string operations need a known `str` type; annotate the value instead.'
        _reject(state, node=node, reason=msg)
    assert types is not None
    if not shape.required or type(None) in types:
        msg = 'inline string operations cannot use a nullable value that may be absent.'
        _reject(state, node=node, reason=msg)
    for kind in types:
        if kind is not str and not (inspect.isclass(kind) and issubclass(kind, Str)):
            name = getattr(kind, '__name__', repr(kind))
            msg = f'inline string operations read `str`, not `{name}`.'
            _reject(state, node=node, reason=msg)
    return str


def _is_lower_call(node: ast.expr) -> bool:
    """Return whether a value node calls `str.lower(...)`; arity is checked when lowering."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'lower'


def _lower_str_operand(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> Expression:
    """Lower one `str` operand: a literal, a wire, or a nested `lower()` call."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        try:
            return literal(node.value)
        except GraphTypeCheckError:
            msg = 'inline strings must be JSON values; build longer text in a task instead.'
            _reject(state, node=node, reason=msg)
    if _is_lower_call(node):
        assert isinstance(node, ast.Call)
        expression, _ = _lower_lower_call(state, node, item, captures)
        return expression
    if _is_fstring(node):
        assert isinstance(node, ast.JoinedStr)
        expression, _ = _lower_fstring(state, node, item, captures)
        return expression
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        _str_kind(state, node, reference.shape)
        return ref(_capture_wire(captures, reference))
    msg = 'only `str` wires, literals, and `str.lower()` run inline here; put this calculation in a task instead.'
    _reject(state, node=node, reason=msg)


def _lower_lower_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[str]]:
    """Lower one `str.lower()` call to a builtin expression."""
    assert isinstance(node.func, ast.Attribute)
    if node.args or node.keywords:
        msg = '`str.lower()` takes no arguments; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    if item is not None and _names_base(node.func.value) == item[0]:
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    operand = _lower_str_operand(state, node.func.value, item, captures)
    return BuiltinCall(func='lower', args=(operand,)), str


def _is_startswith_call(node: ast.expr) -> bool:
    """Return whether a value node calls `str.startswith(...)`; arity is checked when lowering."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'startswith'


def _lower_startswith_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[bool]]:
    """Lower one `str.startswith(prefix)` call to a builtin boolean expression."""
    assert isinstance(node.func, ast.Attribute)
    if len(node.args) != 1 or node.keywords:
        msg = '`str.startswith()` takes one positional prefix; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    if item is not None and (_names_base(node.func.value) == item[0] or _names_base(node.args[0]) == item[0]):
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    obj = _lower_str_operand(state, node.func.value, item, captures)
    prefix = _lower_str_operand(state, node.args[0], item, captures)
    return BuiltinCall(func='startswith', args=(obj, prefix)), bool


def _is_fstring(node: ast.expr) -> bool:
    """Return whether a value node is an f-string."""
    return isinstance(node, ast.JoinedStr)


def _check_field_spec(state: _LoweringState, node: ast.expr, kind: type, spec: str) -> None:
    """Reject a format spec outside the explicit allowlist for one scalar kind."""
    import re as _re

    if kind is int:
        if spec == '' or _re.fullmatch(r'0?\d*d', spec):
            return
        msg = f'unsupported integer format specifier `{spec}`; use ``, `d`, or a width like `04d` instead.'
        _reject(state, node=node, reason=msg)
    if kind is float:
        if spec in ('', 'f', 'e') or _re.fullmatch(r'\.\d+[fe]', spec):
            return
        msg = f'unsupported float format specifier `{spec}`; use ``, `f`, or a precision like `.2f` instead.'
        _reject(state, node=node, reason=msg)
    if kind is str:
        if spec in ('', 's'):
            return
        msg = f'unsupported string format specifier `{spec}`; use `` or `s` instead.'
        _reject(state, node=node, reason=msg)
    if kind is bool:
        if spec in ('', 's'):
            return
        msg = f'unsupported boolean format specifier `{spec}`; use `` or `s` instead.'
        _reject(state, node=node, reason=msg)
    msg = 'inline f-strings format `int`, `float`, `str`, or `bool` fields only.'
    _reject(state, node=node, reason=msg)


def _lower_format_field_value(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int] | type[float] | type[str] | type[bool]]:
    """Lower one f-string field value: a scalar wire, literal, or `lower()` call."""
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            return literal(value), bool
        if isinstance(value, str):
            try:
                return literal(value), str
            except GraphTypeCheckError:
                msg = 'inline strings must be JSON values; build longer text in a task instead.'
                _reject(state, node=node, reason=msg)
        if value is None or not isinstance(value, (int, float)):
            name = type(value).__name__
            msg = f'inline f-strings format `int`, `float`, `str`, or `bool`, not `{name}`.'
            _reject(state, node=node, reason=msg)
        try:
            return literal(value), int if isinstance(value, int) else float
        except GraphTypeCheckError:
            msg = 'inline numbers must be finite; compute non-finite values in tasks instead.'
            _reject(state, node=node, reason=msg)
    if _is_lower_call(node):
        assert isinstance(node, ast.Call)
        return _lower_lower_call(state, node, item, captures)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            if (looped := _loop_value_read(state, node, item)) is not None:
                return looped
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        shape = reference.shape
        if not isinstance(shape, LeafShape):
            msg = 'inline f-strings format present scalar wires; annotate a single `int`, `float`, `str`, or `bool`.'
            _reject(state, node=node, reason=msg)
        types = shape.types
        if not types or not shape.required or type(None) in types:
            msg = 'inline f-strings format present scalar wires; annotate a single `int`, `float`, `str`, or `bool`.'
            _reject(state, node=node, reason=msg)
        assert types is not None
        from aiida.orm import Bool as _Bool
        from aiida.orm import Float as _Float
        from aiida.orm import Int as _Int
        from aiida.orm import Str as _Str

        kinds: set[type] = set()
        for option in types:
            if option is bool or option is _Bool:
                kinds.add(bool)
            elif option is int or (inspect.isclass(option) and issubclass(option, _Int)):
                kinds.add(int)
            elif option is float or (inspect.isclass(option) and issubclass(option, _Float)):
                kinds.add(float)
            elif option is str or (inspect.isclass(option) and issubclass(option, _Str)):
                kinds.add(str)
            else:
                name = getattr(option, '__name__', repr(option))
                msg = f'inline f-strings format `int`, `float`, `str`, or `bool`, not `{name}`.'
                _reject(state, node=node, reason=msg)
        if len(kinds) != 1:
            msg = 'inline f-strings need one known scalar type per field; annotate a single type instead.'
            _reject(state, node=node, reason=msg)
        return ref(_capture_wire(captures, reference)), next(iter(kinds))
    msg = 'inline f-strings format wires, literals, and `str.lower()` calls; put anything else in a task instead.'
    _reject(state, node=node, reason=msg)


def _lower_fstring(
    state: _LoweringState,
    node: ast.JoinedStr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[str]]:
    """Lower one scalar f-string to a `FormattedString` with an explicit spec allowlist."""
    template: list[str] = ['']
    fields: list[FormatField] = []
    for value in node.values:
        if isinstance(value, ast.Constant):
            if not isinstance(value.value, str):
                msg = 'inline f-strings hold text and scalar fields; put this calculation in a task instead.'
                _reject(state, node=value, reason=msg)
            template[-1] += value.value
            continue
        if not isinstance(value, ast.FormattedValue):
            msg = 'inline f-strings hold text and scalar fields; put this calculation in a task instead.'
            _reject(state, node=value, reason=msg)
        if value.conversion != -1:
            msg = 'inline f-strings take plain fields without `!s`, `!r`, or `!a` conversions.'
            _reject(state, node=value, reason=msg)
        spec = ''
        if value.format_spec is not None:
            if not isinstance(value.format_spec, ast.JoinedStr):
                msg = 'inline f-string specs are literal text; compute dynamic specs in a task instead.'
                _reject(state, node=value.format_spec, reason=msg)
            parts: list[str] = []
            for piece in value.format_spec.values:
                if not isinstance(piece, ast.Constant) or not isinstance(piece.value, str):
                    msg = 'inline f-string specs are literal text; compute dynamic specs in a task instead.'
                    _reject(state, node=value.format_spec, reason=msg)
                parts.append(piece.value)
            spec = ''.join(parts)
        expression, kind = _lower_format_field_value(state, value.value, item, captures)
        _check_field_spec(state, value, kind, spec)
        fields.append(FormatField(value=expression, spec=spec))
        template.append('')
    return FormattedString(template=tuple(template), fields=tuple(fields)), str


def _lower_add_operand(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int] | type[float] | type[bool] | type[str]]:
    """Lower one `+` operand, accepting numbers, `bool`, and `str` wires and literals."""
    if isinstance(node, ast.Name) and item is not None and node.id == item[0]:
        return ref(item[1]), item[2]
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            return literal(value), bool
        if isinstance(value, str):
            try:
                return literal(value), str
            except GraphTypeCheckError:
                msg = 'inline strings must be JSON values; build longer text in a task instead.'
                _reject(state, node=node, reason=msg)
        if value is None or not isinstance(value, (int, float)):
            name = type(value).__name__
            msg = (
                f'inline `+` needs `int`, `float`, `bool`, or `str` literals, not `{name}`; '
                + 'put this calculation in a task instead'
            )
            _reject(state, node=node, reason=msg)
        try:
            expression = literal(value)
        except GraphTypeCheckError:
            msg = (
                'literals are saved with the graph, which only holds finite values; '
                + 'inline numbers must be finite; compute non-finite values in tasks instead'
            )
            _reject(state, node=node, reason=msg)
        return expression, int if isinstance(value, int) else float
    if _is_lower_call(node):
        assert isinstance(node, ast.Call)
        return _lower_lower_call(state, node, item, captures)
    if _is_fstring(node):
        assert isinstance(node, ast.JoinedStr)
        return _lower_fstring(state, node, item, captures)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, left_kind = _lower_add_operand(state, node.left, item, captures)
        right, right_kind = _lower_add_operand(state, node.right, item, captures)
        return BinaryOperation(op='add', left=left, right=right), _join_add_kinds(state, node, left_kind, right_kind)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            if (looped := _loop_value_read(state, node, item)) is not None:
                return looped
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        if isinstance(reference.shape, LeafShape) and reference.shape.types:
            from aiida.orm import Str as _Str

            if all(kind is str or (inspect.isclass(kind) and issubclass(kind, _Str)) for kind in reference.shape.types):
                if not reference.shape.required or type(None) in reference.shape.types:
                    msg = 'inline string operations cannot use a nullable value that may be absent.'
                    _reject(state, node=node, reason=msg)
                return ref(_capture_wire(captures, reference)), str
        return ref(_capture_wire(captures, reference)), _add_operand_kind(state, node, reference.shape)
    return _lower_inline_expression(state, node, item, captures)


def _join_add_kinds(
    state: _LoweringState,
    node: ast.AST,
    left: type[int] | type[float] | type[bool] | type[str],
    right: type[int] | type[float] | type[bool] | type[str],
) -> type[int] | type[float] | type[str]:
    """Return the result kind of `+`: numbers promote, `bool` mixes only with `int`, `str` only with `str`."""
    if left is str or right is str:
        if left is str and right is str:
            return str
        msg = 'inline `+` concatenates `str` with `str` only; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    if left is bool and right is bool:
        return int
    if left is bool or right is bool:
        other = right if left is bool else left
        if other is int:
            return int
        msg = 'inline `+` mixes `bool` only with `int`, not `float`; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    assert left in (int, float) and right in (int, float)
    return int if left is int and right is int else float


_ORDERING_OPS: dict[type[ast.cmpop], t.Literal['lt', 'le', 'gt', 'ge']] = {
    ast.Lt: 'lt',
    ast.LtE: 'le',
    ast.Gt: 'gt',
    ast.GtE: 'ge',
}


_EQUALITY_OPS: dict[type[ast.cmpop], t.Literal['eq', 'ne']] = {
    ast.Eq: 'eq',
    ast.NotEq: 'ne',
}

_COMPARISON_OPS: dict[type[ast.cmpop], t.Literal['lt', 'le', 'gt', 'ge', 'eq', 'ne']] = {
    **_ORDERING_OPS,
    **_EQUALITY_OPS,
}


def _is_ordering(node: ast.expr) -> bool:
    """Return whether a value node uses a numeric ordering comparison.

    Chained comparisons also match so they fail with the single-comparison guidance
    instead of the generic operator diagnostic.
    """
    return isinstance(node, ast.Compare) and any(type(op) in _ORDERING_OPS for op in node.ops)


def _is_equality(node: ast.expr) -> bool:
    """Return whether a value node uses `==` or `!=`."""
    return isinstance(node, ast.Compare) and any(type(op) in _EQUALITY_OPS for op in node.ops)


def _is_comparison(node: ast.expr) -> bool:
    """Return whether a value node uses an ordering or equality comparison."""
    return _is_ordering(node) or _is_equality(node)


def _bool_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> type[bool]:
    """Return the boolean kind of a leaf contract, rejecting the rest with a diagnostic."""
    if not isinstance(shape, LeafShape):
        msg = 'inline boolean operations read scalar `bool` leaves, not collections.'
        _reject(state, node=node, reason=msg)
    types = shape.types
    if types is None or not types:
        msg = 'inline boolean operations need a known `bool` type; annotate the value instead.'
        _reject(state, node=node, reason=msg)
    assert types is not None
    if not shape.required or type(None) in types:
        msg = 'inline boolean operations cannot use a nullable value that may be absent.'
        _reject(state, node=node, reason=msg)
    for kind in types:
        if kind is not bool and kind is not Bool:
            name = getattr(kind, '__name__', repr(kind))
            msg = f'inline boolean operations read `bool`, not `{name}`.'
            _reject(state, node=node, reason=msg)
    return bool


def _is_not(node: ast.expr) -> bool:
    """Return whether a value node is a `not` negation."""
    return isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not)


def _is_presence(node: ast.expr) -> bool:
    """Return whether a value node tests presence with `is None` or `is not None`."""
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        return False
    if not isinstance(node.ops[0], (ast.Is, ast.IsNot)):
        return False
    left_none = isinstance(node.left, ast.Constant) and node.left.value is None
    right_none = isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None
    return left_none or right_none


def _is_member(node: ast.expr, state: _LoweringState | None = None) -> bool:
    """Return whether a value node tests a declared error member with `is` or `is not`.

    Without state, any `is`/`is not` against a non-`None` constant counts, so the check
    fails with the member guidance instead of the generic operator diagnostic. With state,
    only a resolvable declared member counts.
    """
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        return False
    if not isinstance(node.ops[0], (ast.Is, ast.IsNot)):
        return False
    left_none = isinstance(node.left, ast.Constant) and node.left.value is None
    right_none = isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None
    if left_none or right_none:
        return False
    if state is None:
        return True
    return _match_member_test(state, node) is not None


def _is_bool_literal(node: ast.expr) -> bool:
    """Return whether a value node is a `True` or `False` literal."""
    return isinstance(node, ast.Constant) and isinstance(node.value, bool)


def _is_boolop(node: ast.expr) -> bool:
    """Return whether a value node combines booleans with `and` or `or`."""
    return isinstance(node, ast.BoolOp)


def _is_bool_expr(node: ast.expr) -> bool:
    """Return whether a value node computes an inline boolean."""
    return (
        _is_comparison(node)
        or _is_not(node)
        or _is_presence(node)
        or _is_member(node)
        or _is_boolop(node)
        or _is_bool_literal(node)
        or _is_startswith_call(node)
    )


def _is_computed_bool(node: ast.expr) -> bool:
    """Return whether a branch test needs binding to a fresh boolean wire.

    Presence (`is None`) and member (`is Enum`) tests select a side directly through
    their own condition kinds, so they never bind first. All other inline booleans
    (comparisons, negation, combinations, literals, selections) materialize to a wire
    the branch then tests for truthiness.
    """
    return (
        _is_comparison(node)
        or _is_not(node)
        or _is_boolop(node)
        or _is_bool_literal(node)
        or _is_ifexp(node)
        or _is_startswith_call(node)
    )


def _is_ifexp(node: ast.expr) -> bool:
    """Return whether a value node selects one value with a conditional expression."""
    return isinstance(node, ast.IfExp)


def _lower_ifexp(state: _LoweringState, node: ast.IfExp) -> _Reference:
    """Lower a conditional expression to a branch selecting one arm, returning the joined wire.

    Only the taken arm ever runs: each arm lowers inside its own region, so task calls there
    become placements of the taken side alone, keeping task-call visibility and node identity.
    """
    armed = _fresh_wire(state, 'conditional')
    statement = ast.If(
        test=node.test,
        body=[ast.Assign(targets=[ast.Name(id=armed, ctx=ast.Store())], value=node.body)],
        orelse=[ast.Assign(targets=[ast.Name(id=armed, ctx=ast.Store())], value=node.orelse)],
    )
    ast.copy_location(statement, node)
    ast.fix_missing_locations(statement)
    _lower_branch(state, statement=statement)
    return state.names[armed]


def _fresh_wire(state: _LoweringState, base: str) -> str:
    """Return a wire name unused by any enclosing binding."""
    name = base
    count = 2
    while name in state.names:
        name = f'{base}_{count}'
        count += 1
    return name


def _lower_boolop_operand(state: _LoweringState, expression: ast.expr, *, op: str) -> _Reference:
    """Lower one `and`/`or` operand to a boolean reference, rejecting non-booleans.

    Python returns the operand itself (`1 and 2` gives `2`); graphs have no such values, so
    every operand must statically read as a boolean instead.
    """
    if isinstance(expression, ast.BoolOp):
        return _lower_boolop(state, node=expression)
    if isinstance(expression, ast.Call):
        reference = _lower_call(state, expression=expression)
    elif _is_bool_expr(expression):
        return _materialize_bool_expr(state, expression)
    else:
        lowered = _lower_value(state, expression)
        if not isinstance(lowered, _Reference):
            if not isinstance(lowered, bool):
                msg = (
                    f'boolean `{op}` combines true/false values, so operands must be boolean; '
                    + 'compare values or call a task returning a boolean instead'
                )
                _reject(state, node=expression, reason=msg)
            instance = _claim_name(state, 'expression')
            task = ExpressionTask(
                name=instance,
                expression=literal(lowered),
                input_shape=NamespaceShape(fields=()),
                result_shape=LeafShape(types=(bool,)),
            )
            state.tasks.append(task)
            return _Reference(instance, port='result', shape=LeafShape(types=(bool,)))
        reference = lowered
    try:
        _bool_kind(state, expression, reference.shape)
    except GraphLanguageError:
        msg = (
            f'boolean `{op}` combines true/false values, so operands must be boolean; '
            + 'compare values or call a task returning a boolean instead'
        )
        _reject(state, node=expression, reason=msg)
    return reference


def _combine_bool(state: _LoweringState, op: str, left: ast.expr, right: ast.expr, node: ast.BoolOp) -> _Reference:
    """Lower one `and`/`or` pair to a branch selecting the joined boolean.

    The right side lowers inside the taken arm, so it never runs when skipped: `and` evaluates
    it only when the left side holds, `or` only when it does not. Presence and member tests on
    the left stay branch tests instead of values, reusing the same selection machinery.
    """
    armed = _fresh_wire(state, 'conjunction')
    if _match_none_test(left) is None and _match_member_test(state, left) is None:
        state.names[armed] = _lower_boolop_operand(state, left, op=op)
        test: ast.expr = ast.Name(id=armed, ctx=ast.Load())
        ast.copy_location(test, left)
    else:
        test = left
    taken: ast.expr = right
    skipped: ast.expr = ast.Constant(value=op == 'or')
    ast.copy_location(skipped, node)
    if op == 'and':
        body, orelse = taken, skipped
    else:
        body, orelse = skipped, taken
    statement = ast.If(
        test=test,
        body=[ast.Assign(targets=[ast.Name(id=armed, ctx=ast.Store())], value=body)],
        orelse=[ast.Assign(targets=[ast.Name(id=armed, ctx=ast.Store())], value=orelse)],
    )
    ast.copy_location(statement, node)
    ast.fix_missing_locations(statement)
    _lower_branch(state, statement=statement)
    joined = state.names[armed]
    try:
        _bool_kind(state, node, joined.shape)
    except GraphLanguageError:
        msg = (
            f'boolean `{op}` combines true/false values, so operands must be boolean; '
            + 'compare values or call a task returning a boolean instead'
        )
        _reject(state, node=node, reason=msg)
    return joined


def _lower_boolop(state: _LoweringState, node: ast.BoolOp) -> _Reference:
    """Lower an `and`/`or` chain to left-folded branch selections, returning the joined boolean."""
    op = 'and' if isinstance(node.op, ast.And) else 'or'
    if not isinstance(node.op, (ast.And, ast.Or)):
        msg = f'boolean `{op}` combines true/false values; only `and` and `or` run inline.'
        _reject(state, node=node, reason=msg)
    combined = _combine_bool(state, op, node.values[0], node.values[1], node)
    for extra in node.values[2:]:
        alias = _fresh_wire(state, 'conjunction')
        state.names[alias] = combined
        name = ast.Name(id=alias, ctx=ast.Load())
        ast.copy_location(name, node)
        combined = _combine_bool(state, op, name, extra, node)
    return combined


def _lower_member(
    state: _LoweringState,
    node: ast.Compare,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[bool]]:
    """Lower one `is` or `is not` test against a declared error member."""
    if captures is None:
        captures = {}
    matched = _match_member_test(state, node)
    if matched is None:
        msg = (
            'only `is None`, `is not None`, and `is` against a declared error member are supported; '
            'arbitrary `is` identity tests never run.'
        )
        _reject(state, node=node, reason=msg)
    wire, kind, member = matched
    if item is not None and isinstance(wire, ast.Name) and wire.id == item[0]:
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    reference = _lower_value(state, wire)
    assert isinstance(reference, _Reference)
    enum_id, member_name = member
    op: t.Literal['is_member', 'is_not_member'] = kind
    return (
        IsMember(op=op, operand=ref(_capture_wire(captures, reference)), enum_id=enum_id, member=member_name),
        bool,
    )


def _lower_presence(
    state: _LoweringState,
    node: ast.Compare,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[bool]]:
    """Lower one `is None` or `is not None` test to a typed boolean expression."""
    if captures is None:
        captures = {}
    if len(node.ops) != 1 or len(node.comparators) != 1 or not isinstance(node.ops[0], (ast.Is, ast.IsNot)):
        msg = 'only `is None` and `is not None` run inline; test presence explicitly instead.'
        _reject(state, node=node, reason=msg)
    left_none = isinstance(node.left, ast.Constant) and node.left.value is None
    right_none = isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None
    if not left_none and not right_none:
        msg = 'only `is None` and `is not None` run inline; test presence explicitly instead.'
        _reject(state, node=node, reason=msg)
    if left_none and right_none:
        msg = 'comparing `None` with `None` is always true; write the constant directly instead.'
        _reject(state, node=node, reason=msg)
    wire = node.comparators[0] if left_none else node.left
    is_test = isinstance(node.ops[0], ast.Is)
    # `None is wire` inverts the sense of `wire is None`; normalize to the wire-first form.
    if left_none:
        is_test = not is_test
    op: t.Literal['is_none', 'is_not_none'] = 'is_none' if is_test else 'is_not_none'
    if isinstance(wire, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(wire) == item[0]:
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, wire)
        assert isinstance(reference, _Reference)
        return IsNone(op=op, operand=ref(_capture_wire(captures, reference))), bool
    msg = 'presence tests read a wire; test a bound name or field instead.'
    _reject(state, node=node, reason=msg)


def _lower_bool_operand(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[bool]]:
    """Lower one boolean operand to a typed expression, accepting names and comparisons."""
    if captures is None:
        captures = {}
    if isinstance(node, ast.IfExp):
        reference = _lower_ifexp(state, node)
        return ref(_capture_wire(captures, reference)), _bool_kind(state, node, reference.shape)
    if isinstance(node, ast.BoolOp):
        if item is not None:
            msg = 'boolean combinations run in straight-line code; compute the combination before mapping instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_boolop(state, node)
        return ref(_capture_wire(captures, reference)), bool
    if isinstance(node, ast.Call):
        if item is not None:
            msg = 'calls run once per line; put the collection on its own line before mapping instead.'
            _reject(state, node=node, reason=msg)
        if _is_startswith_call(node):
            return _lower_startswith_call(state, node, item, captures)
        if _is_len_call(node):
            msg = 'inline `len()` reads `int`, not `bool`; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        if _is_abs_call(node):
            msg = 'inline `abs()` reads `int`, not `bool`; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        if _is_sum_call(node):
            msg = 'inline `sum()` reads numbers, not `bool`; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        if _is_bytes_call(node):
            msg = 'inline `bytes()` reads `bytes`, not `bool`; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_call(state, expression=node)
        return ref(_capture_wire(captures, reference)), _bool_kind(state, node, reference.shape)
    if _is_startswith_call(node):
        assert isinstance(node, ast.Call)
        if item is not None:
            msg = 'string checks run in straight-line code; compute the check before mapping instead.'
            _reject(state, node=node, reason=msg)
        return _lower_startswith_call(state, node, item, captures)
    if _is_presence(node):
        assert isinstance(node, ast.Compare)
        return _lower_presence(state, node, item, captures)
    if _is_member(node):
        assert isinstance(node, ast.Compare)
        return _lower_member(state, node, item, captures)
    if _is_comparison(node):
        assert isinstance(node, ast.Compare)
        return _lower_ordering(state, node, item, captures)
    if _is_not(node):
        assert isinstance(node, ast.UnaryOp)
        return _lower_not(state, node, item, captures)
    if isinstance(node, ast.Constant):
        value = node.value
        if not isinstance(value, bool):
            name = type(value).__name__
            msg = f'inline `not` reads `bool`, not `{name}`; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        return literal(value), bool
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        read = _lower_value(state, node)
        assert isinstance(read, _Reference)
        return ref(_capture_wire(captures, read)), _bool_kind(state, node, read.shape)
    msg = 'boolean `not` combines true/false values; compare values or call a task returning a boolean instead.'
    _reject(state, node=node, reason=msg)


def _lower_not(
    state: _LoweringState,
    node: ast.UnaryOp,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[bool]]:
    """Lower one `not` negation to a typed boolean expression."""
    if captures is None:
        captures = {}
    operand, _ = _lower_bool_operand(state, node.operand, item, captures)
    return UnaryOperation(op='not', operand=operand), bool


def _materialize_bool_expr(state: _LoweringState, node: ast.expr) -> _Reference:
    """Evaluate one inline boolean as an expression step or a short-circuit branch."""
    if isinstance(node, ast.IfExp):
        reference = _lower_ifexp(state, node)
        try:
            _bool_kind(state, node, reference.shape)
        except GraphLanguageError:
            msg = 'boolean `not` combines true/false values; compare values or call a task returning a boolean instead.'
            _reject(state, node=node, reason=msg)
        return reference
    if isinstance(node, ast.BoolOp):
        return _lower_boolop(state, node)
    captures: dict[str, _Reference] = {}
    if _is_presence(node):
        assert isinstance(node, ast.Compare)
        expression, kind = _lower_presence(state, node, captures=captures)
    elif _is_member(node):
        assert isinstance(node, ast.Compare)
        expression, kind = _lower_member(state, node, captures=captures)
    elif isinstance(node, ast.Compare):
        expression, kind = _lower_ordering(state, node, captures=captures)
    elif _is_not(node):
        assert isinstance(node, ast.UnaryOp)
        expression, kind = _lower_not(state, node, captures=captures)
    elif _is_bool_literal(node):
        assert isinstance(node, ast.Constant)
        expression, kind = literal(node.value), bool
    elif _is_startswith_call(node):
        assert isinstance(node, ast.Call)
        expression, kind = _lower_startswith_call(state, node, None, captures)
    else:
        msg = 'boolean `not` combines true/false values; compare values or call a task returning a boolean instead.'
        _reject(state, node=node, reason=msg)
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _bind_bool_condition(state: _LoweringState, test: ast.expr) -> ast.Name:
    """Lower an inline boolean test to a fresh binding."""
    name = 'condition'
    count = 2
    while name in state.names:
        name = f'condition_{count}'
        count += 1
    state.names[name] = _materialize_bool_expr(state, test)
    return ast.Name(id=name, ctx=ast.Load())


def _lower_ordering(
    state: _LoweringState,
    node: ast.Compare,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[bool]]:
    """Lower one comparison to a typed boolean expression, keeping `bool` apart from numbers."""
    if captures is None:
        captures = {}
    if len(node.ops) != 1 or len(node.comparators) != 1 or type(node.ops[0]) not in _COMPARISON_OPS:
        msg = 'only one comparison per line runs inline; compare two values per line instead.'
        _reject(state, node=node, reason=msg)
    op = _COMPARISON_OPS[type(node.ops[0])]
    if op in ('eq', 'ne'):
        left_expr, left_kind = _lower_comparison_operand(state, node.left, item, captures)
        right_expr, right_kind = _lower_comparison_operand(state, node.comparators[0], item, captures)
        if (left_kind is bool) != (right_kind is bool):
            msg = 'inline `==` and `!=` compare numbers with numbers or `bool` with `bool`.'
            _reject(state, node=node, reason=msg)
        return Comparison(op=op, left=left_expr, right=right_expr), bool
    left, _ = _lower_inline_expression(state, node.left, item, captures)
    right, _ = _lower_inline_expression(state, node.comparators[0], item, captures)
    return Comparison(op=op, left=left, right=right), bool


def _lower_comparison_operand(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int] | type[float] | type[bool]]:
    """Lower one equality operand, accepting numbers or booleans but never mixing them."""
    if isinstance(node, ast.IfExp):
        reference = _lower_ifexp(state, node)
        try:
            return ref(_capture_wire(captures, reference)), _numeric_kind(state, node, reference.shape)
        except GraphLanguageError:
            pass
        return ref(_capture_wire(captures, reference)), _bool_kind(state, node, reference.shape)
    if isinstance(node, ast.BoolOp):
        if item is not None:
            msg = 'boolean combinations run in straight-line code; compute the combination before mapping instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_boolop(state, node)
        return ref(_capture_wire(captures, reference)), bool
    if isinstance(node, ast.Call):
        if item is not None:
            msg = 'calls run once per line; put the collection on its own line before mapping instead.'
            _reject(state, node=node, reason=msg)
        if _is_startswith_call(node):
            return _lower_startswith_call(state, node, item, captures)
        if _is_len_call(node):
            return _lower_len_call(state, node, item, captures)
        if _is_abs_call(node):
            return _lower_abs_call(state, node, item, captures)
        if _is_sum_call(node):
            return _lower_sum_call(state, node, item, captures)
        if _is_bytes_call(node):
            msg = 'inline `bytes()` feeds a `bytes` task input; bind it on its own line first.'
            _reject(state, node=node, reason=msg)
        reference = _lower_call(state, expression=node)
        try:
            return ref(_capture_wire(captures, reference)), _numeric_kind(state, node, reference.shape)
        except GraphLanguageError:
            pass
        return ref(_capture_wire(captures, reference)), _bool_kind(state, node, reference.shape)
    if _is_presence(node):
        assert isinstance(node, ast.Compare)
        return _lower_presence(state, node, item, captures)
    if _is_member(node):
        assert isinstance(node, ast.Compare)
        return _lower_member(state, node, item, captures)
    if _is_not(node):
        assert isinstance(node, ast.UnaryOp)
        return _lower_not(state, node, item, captures)
    if _is_comparison(node):
        assert isinstance(node, ast.Compare)
        return _lower_ordering(state, node, item, captures)
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            try:
                return literal(value), bool
            except GraphTypeCheckError:
                msg = 'inline boolean literals must be finite JSON values.'
                _reject(state, node=node, reason=msg)
        if value is None or not isinstance(value, (int, float)):
            name = type(value).__name__
            msg = f'inline comparisons need `int`, `float`, or `bool` literals, not `{name}`.'
            _reject(state, node=node, reason=msg)
        try:
            expression = literal(value)
        except GraphTypeCheckError:
            msg = 'inline numbers must be finite; compute non-finite values in tasks instead.'
            _reject(state, node=node, reason=msg)
        return expression, int if isinstance(value, int) else float
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            if (looped := _loop_value_read(state, node, item)) is not None:
                if looped[1] is str:
                    msg = 'inline comparisons need `int`, `float`, or `bool`, not `str`.'
                    _reject(state, node=node, reason=msg)
                return looped[0], t.cast('type[int] | type[float] | type[bool]', looped[1])
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        read = _lower_value(state, node)
        assert isinstance(read, _Reference)
        try:
            return ref(_capture_wire(captures, read)), _numeric_kind(state, node, read.shape)
        except GraphLanguageError:
            pass
        return ref(_capture_wire(captures, read)), _bool_kind(state, node, read.shape)
    inline_expression, inline_kind = _lower_inline_expression(state, node, item, captures)
    if inline_kind is str:
        msg = 'inline comparisons need `int`, `float`, or `bool`, not `str`.'
        _reject(state, node=node, reason=msg)
    # `is` does not narrow `type[...]` unions; the rejection above settled the `str` case.
    return inline_expression, t.cast('type[int] | type[float]', inline_kind)


def _materialize_ordering(state: _LoweringState, node: ast.Compare) -> _Reference:
    """Evaluate one comparison inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, kind = _lower_ordering(state, node, captures=captures)
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _bind_ordering_condition(state: _LoweringState, test: ast.Compare) -> ast.Name:
    """Lower a comparison test to a fresh boolean binding."""
    name = 'condition'
    count = 2
    while name in state.names:
        name = f'condition_{count}'
        count += 1
    state.names[name] = _materialize_ordering(state, test)
    return ast.Name(id=name, ctx=ast.Load())


_InlineItem: t.TypeAlias = 'tuple[str, str, type[int] | type[float]]'
"""A comprehension iteration variable: user name, placeholder, and element kind."""

_COMPREHENSION_ITEM = '__item'
"""The placeholder a comprehension binds per element, never colliding with `argN` captures."""

_COMPREHENSION_KEY = '__key'
"""The placeholder a dict comprehension binds per key, never colliding with `argN` captures."""


def _is_value_read(node: ast.expr) -> bool:
    """Return whether a value node reads `.value` off a scalar."""
    return isinstance(node, ast.Attribute) and node.attr == 'value'


def _primitive_of_scalar(shape: Shape) -> type[int] | type[float] | type[str] | type[bool] | None:
    """Return the plain kind behind one scalar node contract, if it names a single one."""
    from aiida.orm import Bool as _Bool
    from aiida.orm import Float as _Float
    from aiida.orm import Int as _Int
    from aiida.orm import Str as _Str

    if not isinstance(shape, LeafShape):
        return None
    kinds = {kind for kind in shape.types or () if kind is not type(None)}
    if not kinds:
        return None
    mapped: set[type[int] | type[float] | type[str] | type[bool]] = set()
    for kind in kinds:
        if kind is bool or kind is _Bool:
            mapped.add(bool)
        elif kind is int or (inspect.isclass(kind) and issubclass(kind, _Int)):
            mapped.add(int)
        elif kind is float or (inspect.isclass(kind) and issubclass(kind, _Float)):
            mapped.add(float)
        elif kind is str or (inspect.isclass(kind) and issubclass(kind, _Str)):
            mapped.add(str)
        else:
            return None
    return next(iter(mapped)) if len(mapped) == 1 else None


def _loop_value_read(
    state: _LoweringState, node: ast.expr, item: _InlineItem
) -> tuple[Expression, type[int] | type[float] | type[str] | type[bool]] | None:
    """Lower `item.value` over the bound element, or return `None` when it is no `.value` read."""
    if not (isinstance(node, ast.Attribute) and node.attr == 'value'):
        return None
    base = node.value
    if not (isinstance(base, ast.Name) and base.id == item[0]):
        return None
    return Attribute(target=ref(item[1]), attr='value'), item[2]


def _lower_inline_expression(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None = None,
    captures: dict[str, _Reference] | None = None,
) -> tuple[Expression, type[int] | type[float] | type[str]]:
    """Lower a whole arithmetic tree to one typed expression.

    ``item`` carries a lexically local iteration variable shadowing the graph wires; only a
    simple name intercepts it, so attributes on locals stay unsupported in this slice.
    ``captures`` collects each distinct typed wire under its placeholder input name.
    """
    if captures is None:
        captures = {}

    if _is_len_call(node):
        assert isinstance(node, ast.Call)
        return _lower_len_call(state, node, item, captures)
    if _is_abs_call(node):
        assert isinstance(node, ast.Call)
        return _lower_abs_call(state, node, item, captures)
    if _is_sum_call(node):
        assert isinstance(node, ast.Call)
        return _lower_sum_call(state, node, item, captures)
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or value is None or not isinstance(value, (int, float)):
            name = type(value).__name__
            msg = (
                f'inline arithmetic needs `int` or `float` literals, not `{name}`; '
                + 'put this calculation in a task instead'
            )
            _reject(state, node=node, reason=msg)
        try:
            expression = literal(value)
        except GraphTypeCheckError:
            msg = (
                'literals are saved with the graph, which only holds finite values; '
                + 'inline numbers must be finite; compute non-finite values in tasks instead'
            )
            _reject(state, node=node, reason=msg)
        return expression, int if isinstance(value, int) else float
    if isinstance(node, ast.Name) and item is not None and node.id == item[0]:
        return ref(item[1]), item[2]
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            if (looped := _loop_value_read(state, node, item)) is not None:
                return looped
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        return ref(_capture_wire(captures, reference)), _numeric_kind(state, node, reference.shape)
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub)):
            msg = 'only unary `+` and `-` run inline; put this calculation in a task instead.'
            _reject(state, node=node, reason=msg)
        operand, kind = _lower_inline_expression(state, node.operand, item, captures)
        return UnaryOperation(op='pos' if isinstance(node.op, ast.UAdd) else 'neg', operand=operand), kind
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _ARITHMETIC_BINOPS:
            if isinstance(node.op, ast.Pow):
                msg = 'powers `**` are not supported inline; put this calculation in a task instead.'
            else:
                msg = 'only `+`, `-`, `*`, `//`, `%`, and `/` run inline; put this calculation in a task instead.'
            _reject(state, node=node, reason=msg)
        if isinstance(node.op, ast.Add):
            left, left_kind = _lower_add_operand(state, node.left, item, captures)
            right, right_kind = _lower_add_operand(state, node.right, item, captures)
            return BinaryOperation(op='add', left=left, right=right), _join_add_kinds(
                state, node, left_kind, right_kind
            )
        left, left_kind = _lower_inline_expression(state, node.left, item, captures)
        right, right_kind = _lower_inline_expression(state, node.right, item, captures)
        op = _ARITHMETIC_BINOPS[type(node.op)]
        if op == 'truediv':
            return BinaryOperation(op=op, left=left, right=right), float
        return BinaryOperation(op=op, left=left, right=right), (
            int if left_kind is int and right_kind is int else float
        )
    if isinstance(node, ast.Call):
        if _is_lower_call(node):
            msg = 'only `str` concatenation takes `str.lower()` inline here; bind it on its own line first.'
            _reject(state, node=node, reason=msg)
        if _is_startswith_call(node):
            msg = '`str.startswith()` reads `bool`, not numbers; compare values or call a task instead.'
            _reject(state, node=node, reason=msg)
        msg = 'nested calls hide a call site; put the inner call on its own line first.'
        _reject(state, node=node, reason=msg)
    _reject(state, node=node, reason=_unsupported_reason(node))


def _names_base(node: ast.expr) -> str | None:
    """Return the base name of a field selection, or `None` when it has none."""
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _materialize_inline_expression(state: _LoweringState, node: ast.expr) -> _Reference:
    """Evaluate one arithmetic tree inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, kind = _lower_inline_expression(state, node, captures=captures)
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _materialize_builtin(state: _LoweringState, node: ast.Call, *, kind: type) -> _Reference:
    """Evaluate one allowlisted builtin or method call inline as an expression step."""
    captures: dict[str, _Reference] = {}
    if _is_lower_call(node):
        expression, _ = _lower_lower_call(state, node, None, captures)
        return _place_expression(state, expression=expression, captures=captures, kind=kind)
    if _is_startswith_call(node):
        expression, _ = _lower_startswith_call(state, node, None, captures)
        return _place_expression(state, expression=expression, captures=captures, kind=kind)
    if _is_len_call(node):
        expression, _ = _lower_len_call(state, node, None, captures)
        return _place_expression(state, expression=expression, captures=captures, kind=kind)
    if _is_abs_call(node):
        expression, _ = _lower_abs_call(state, node, None, captures)
        return _place_expression(state, expression=expression, captures=captures, kind=kind)
    if _is_sum_call(node):
        expression, kind = _lower_sum_call(state, node, None, captures)
        return _place_expression(state, expression=expression, captures=captures, kind=kind)
    msg = 'only allowlisted builtins run inline; put this calculation in a task instead.'
    _reject(state, node=node, reason=msg)


def _materialize_fstring(state: _LoweringState, node: ast.JoinedStr) -> _Reference:
    """Evaluate one scalar f-string inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, _ = _lower_fstring(state, node, None, captures)
    return _place_expression(state, expression=expression, captures=captures, kind=str)


def _is_abs_call(node: ast.expr) -> bool:
    """Return whether a value node calls the `abs()` builtin."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'abs'


def _lower_abs_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int]]:
    """Lower one `abs()` call over a known `int` to a builtin expression."""
    if len(node.args) != 1 or node.keywords:
        msg = '`abs()` takes one positional value; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    operand_node = node.args[0]
    if isinstance(operand_node, ast.Constant) and type(operand_node.value) is int:
        try:
            return BuiltinCall(func='abs', args=(literal(operand_node.value),)), int
        except GraphTypeCheckError:
            msg = 'inline numbers must be finite; compute non-finite values in tasks instead.'
            _reject(state, node=operand_node, reason=msg)
    if isinstance(operand_node, (ast.Name, ast.Attribute, ast.Subscript)) and not (
        item is not None and _names_base(operand_node) == item[0]
    ):
        reference = _lower_value(state, operand_node)
        assert isinstance(reference, _Reference)
        shape = reference.shape
        from aiida.orm import Int as _Int

        if not isinstance(shape, LeafShape):
            msg = '`abs()` reads a present `int`; annotate a single `int` instead.'
            _reject(state, node=operand_node, reason=msg)
        types = shape.types
        if not types or not shape.required or type(None) in types:
            msg = '`abs()` reads a present `int`; annotate a single `int` instead.'
            _reject(state, node=operand_node, reason=msg)
        assert types is not None
        for option in types:
            if option is bool or option is float or (inspect.isclass(option) and issubclass(option, float)):
                msg = '`abs()` reads `int`, not `bool` or `float`; put this calculation in a task instead.'
                _reject(state, node=operand_node, reason=msg)
            if option is not int and not (inspect.isclass(option) and issubclass(option, _Int)):
                name = getattr(option, '__name__', repr(option))
                msg = f'`abs()` reads `int`, not `{name}`.'
                _reject(state, node=node, reason=msg)
        return BuiltinCall(func='abs', args=(ref(_capture_wire(captures, reference)),)), int
    expression, kind = _lower_inline_expression(state, operand_node, item, captures)
    if kind is not int:
        msg = '`abs()` reads `int`, not `bool` or `float`; put this calculation in a task instead.'
        _reject(state, node=operand_node, reason=msg)
    return BuiltinCall(func='abs', args=(expression,)), int


def _is_sum_call(node: ast.expr) -> bool:
    """Return whether a value node calls the `sum()` builtin."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'sum'


def _sum_source_kind(state: _LoweringState, node: ast.expr, reference: _Reference) -> type[int] | type[float]:
    """Return the element kind of a `sum()` source: a `list[T]` graph input or an earlier map."""
    if reference.task is not None:
        for task in state.tasks:
            if (
                isinstance(task, ExpressionTask)
                and task.name == reference.task
                and isinstance(task.expression, ListComprehension)
            ):
                return task.expression.kind
        msg = (
            '`sum()` aggregates a `list` graph input or an earlier map; '
            + 'pass any other collection through a task instead'
        )
        _reject(state, node=node, reason=msg)
    if isinstance(reference.shape, LeafShape) and (_kind := _scalar_element_kind(reference.shape)) is not None:
        return _kind
    annotation = state.definition.hints.get(reference.port)
    if t.get_origin(annotation) is list:
        args = t.get_args(annotation)
        if args == (int,):
            return int
        if args == (float,):
            return float
    msg = '`sum()` needs a statically typed `list[T]` source; annotate it as `list[int]` or `list[float]`.'
    _reject(state, node=node, reason=msg)


def _lower_sum_start(
    state: _LoweringState,
    node: ast.expr,
    kind: type[int] | type[float],
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> Expression:
    """Lower one `sum()` start value, accepting `int` (or `float` for `float` lists)."""
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        try:
            return literal(node.value)
        except GraphTypeCheckError:
            msg = 'inline numbers must be finite; compute non-finite values in tasks instead.'
            _reject(state, node=node, reason=msg)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        shape = reference.shape
        if not isinstance(shape, LeafShape):
            msg = '`sum()` start reads a present number; wire a present value instead.'
            _reject(state, node=node, reason=msg)
        types = shape.types
        if not types or not shape.required or type(None) in types:
            msg = '`sum()` start reads a present number; wire a present value instead.'
            _reject(state, node=node, reason=msg)
        assert types is not None
        from aiida.orm import Float as _Float
        from aiida.orm import Int as _Int

        start_kinds: set[type] = set()
        for option in types:
            if option is bool or option is Bool:
                msg = '`sum()` start reads `int` or `float`, not `bool`.'
                _reject(state, node=node, reason=msg)
            elif option is int or (inspect.isclass(option) and issubclass(option, _Int)):
                start_kinds.add(int)
            elif option is float or (inspect.isclass(option) and issubclass(option, _Float)):
                start_kinds.add(float)
            else:
                name = getattr(option, '__name__', repr(option))
                msg = f'`sum()` start reads `int` or `float`, not `{name}`.'
                _reject(state, node=node, reason=msg)
        if len(start_kinds) != 1:
            msg = '`sum()` start needs one known number type; annotate a single `int` or `float` instead.'
            _reject(state, node=node, reason=msg)
        start_kind = next(iter(start_kinds))
        if kind is int and start_kind is not int:
            msg = '`sum()` over `list[int]` takes an `int` start; pass an `int` instead.'
            _reject(state, node=node, reason=msg)
        return ref(_capture_wire(captures, reference))
    msg = '`sum()` start reads an `int` or `float` wire or literal; put anything else in a task instead.'
    _reject(state, node=node, reason=msg)


def _lower_sum_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int] | type[float]]:
    """Lower one `sum()` call over a typed list with an optional start."""
    if len(node.args) not in (1, 2) or node.keywords:
        msg = '`sum()` takes a list and an optional positional start; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    if item is not None and (_names_base(node.args[0]) == item[0]):
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    source = node.args[0]
    if isinstance(source, (ast.List, ast.Dict)):
        found = _collection_literal(state, source)
        assert found is not None
        source_literal, container, element = found
        if container != 'list':
            msg = '`sum()` aggregates a `list` of numbers, not `dict`.'
            _reject(state, node=source, reason=msg)
        kinds = set(element.types or ())
        if kinds != {int} and kinds != {float}:
            msg = '`sum()` aggregates `int` or `float` lists; put other collections in a task instead.'
            _reject(state, node=source, reason=msg)
        kind = next(iter(kinds))
        args: list[Expression] = [source_literal]
    else:
        if not isinstance(source, (ast.Name, ast.Attribute, ast.Subscript)):
            msg = '`sum()` aggregates a `list` graph input or an earlier map; bind it on its own line first.'
            _reject(state, node=source, reason=msg)
        reference = _lower_value(state, source)
        assert isinstance(reference, _Reference)
        kind = _sum_source_kind(state, source, reference)
        args = [ref(_capture_wire(captures, reference))]
    if len(node.args) == 2:
        args.append(_lower_sum_start(state, node.args[1], kind, item, captures))
    elif kind is float:
        args.append(literal(0.0))
    return BuiltinCall(func='sum', args=tuple(args)), kind


def _is_bytes_call(node: ast.expr) -> bool:
    """Return whether a value node calls the `bytes()` constructor."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'bytes'


def _lower_bytes_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[bytes]]:
    """Lower one `bytes(str, encoding)` call with an allowlisted literal encoding."""
    if len(node.args) != 2 or node.keywords:
        msg = '`bytes()` takes a string and an encoding; pass `bytes(text, encoding)` instead.'
        _reject(state, node=node, reason=msg)
    if item is not None and (_names_base(node.args[0]) == item[0]):
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    text = _lower_str_operand(state, node.args[0], item, captures)
    encoding_node = node.args[1]
    if not isinstance(encoding_node, ast.Constant) or not isinstance(encoding_node.value, str):
        msg = f'`bytes()` encoding is known at build time; use one of {sorted(_BYTES_ENCODINGS)} instead.'
        _reject(state, node=encoding_node, reason=msg)
    if encoding_node.value not in _BYTES_ENCODINGS:
        msg = f'unsupported encoding `{encoding_node.value}`; use one of {sorted(_BYTES_ENCODINGS)} instead.'
        _reject(state, node=encoding_node, reason=msg)
    return BuiltinCall(func='bytes', args=(text, literal(encoding_node.value))), bytes


def _is_len_call(node: ast.expr) -> bool:
    """Return whether a value node calls the `len()` builtin."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'len'


def _lower_len_operand(
    state: _LoweringState,
    node: ast.expr,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> Expression:
    """Lower one `len()` operand: a `str`/`list` wire, a `str` literal, or a nested `str` expression."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        try:
            return literal(node.value)
        except GraphTypeCheckError:
            msg = 'inline strings must be JSON values; build longer text in a task instead.'
            _reject(state, node=node, reason=msg)
    if isinstance(node, (ast.List, ast.Dict)):
        found = _collection_literal(state, node)
        assert found is not None
        target_literal, _, _ = found
        return target_literal
    if _is_lower_call(node):
        assert isinstance(node, ast.Call)
        expression, _ = _lower_lower_call(state, node, item, captures)
        return expression
    if _is_fstring(node):
        assert isinstance(node, ast.JoinedStr)
        expression, _ = _lower_fstring(state, node, item, captures)
        return expression
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        if item is not None and _names_base(node) == item[0]:
            msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
            _reject(state, node=node, reason=msg)
        reference = _lower_value(state, node)
        assert isinstance(reference, _Reference)
        shape = reference.shape
        if not isinstance(shape, LeafShape):
            msg = '`len()` reads a present `str`, `list`, or `dict`; annotate a single type instead.'
            _reject(state, node=node, reason=msg)
        types = shape.types
        if not types or not shape.required or type(None) in types:
            msg = '`len()` reads a present `str`, `list`, or `dict`; annotate a single type instead.'
            _reject(state, node=node, reason=msg)
        assert types is not None
        from aiida.orm import Str as _Str
        from aiida.orm.nodes.data.container import DataDict as _DataDict
        from aiida.orm.nodes.data.container import DataList as _DataList
        from aiida.orm.nodes.data.dict import Dict as _Dict
        from aiida.orm.nodes.data.list import List as _List

        kinds: set[str] = set()
        for option in types:
            if option is str or (inspect.isclass(option) and issubclass(option, _Str)):
                kinds.add('str')
            elif option is list or (inspect.isclass(option) and issubclass(option, (_List, _DataList))):
                kinds.add('list')
            elif option is dict or (inspect.isclass(option) and issubclass(option, (_Dict, _DataDict))):
                kinds.add('dict')
            else:
                name = getattr(option, '__name__', repr(option))
                msg = f'`len()` reads `str`, `list`, or `dict`, not `{name}`.'
                _reject(state, node=node, reason=msg)
        if len(kinds) != 1:
            msg = '`len()` needs one known type per operand; annotate a single type instead.'
            _reject(state, node=node, reason=msg)
        return ref(_capture_wire(captures, reference))
    msg = '`len()` reads a `str` or `list` wire, a `str` literal, or a `str` expression on its own line.'
    _reject(state, node=node, reason=msg)


def _lower_len_call(
    state: _LoweringState,
    node: ast.Call,
    item: _InlineItem | None,
    captures: dict[str, _Reference],
) -> tuple[Expression, type[int]]:
    """Lower one `len()` call to a builtin expression."""
    if len(node.args) != 1 or node.keywords:
        msg = '`len()` takes one positional value; put this calculation in a task instead.'
        _reject(state, node=node, reason=msg)
    if item is not None and _names_base(node.args[0]) == item[0]:
        msg = 'attributes on the iteration variable are not supported; use the variable directly instead.'
        _reject(state, node=node, reason=msg)
    return BuiltinCall(func='len', args=(_lower_len_operand(state, node.args[0], item, captures),)), int


def _is_comprehension(node: ast.expr) -> bool:
    """Return whether a value node needs inline comprehension lowering."""
    return isinstance(node, (ast.ListComp, ast.DictComp))


def _is_dictcomp(node: ast.expr) -> bool:
    """Return whether a value node needs inline dict comprehension lowering."""
    return isinstance(node, ast.DictComp)


def _scalar_element_kind(shape: Shape) -> type[int] | type[float] | None:
    """Return the `int`/`float` member kind of a `list[T]` element contract, if it names one."""
    if not isinstance(shape, LeafShape) or not isinstance(shape.element, LeafShape):
        return None
    types = shape.element.types
    if not types:
        return None
    from aiida.orm import Float as _Float
    from aiida.orm import Int as _Int

    kinds: set[type[int] | type[float]] = set()
    for option in types:
        if option is int or (inspect.isclass(option) and issubclass(option, _Int)):
            kinds.add(int)
        elif option is float or (inspect.isclass(option) and issubclass(option, _Float)):
            kinds.add(float)
        else:
            return None
    return next(iter(kinds)) if len(kinds) == 1 else None


def _comprehension_source_kind(state: _LoweringState, node: ast.expr, reference: _Reference) -> type[int] | type[float]:
    """Return the element kind of a comprehension source: a `list[T]` graph input or an earlier map."""
    if reference.task is not None:
        for task in state.tasks:
            if (
                isinstance(task, ExpressionTask)
                and task.name == reference.task
                and isinstance(task.expression, ListComprehension)
            ):
                return task.expression.kind
        msg = (
            'comprehensions map over a `list` graph input or an earlier comprehension; '
            + 'pass any other collection through a task instead'
        )
        _reject(state, node=node, reason=msg)
    if isinstance(reference.shape, LeafShape) and (_kind := _scalar_element_kind(reference.shape)) is not None:
        return _kind
    annotation = state.definition.hints.get(reference.port)
    if t.get_origin(annotation) is list:
        args = t.get_args(annotation)
        if args == (int,):
            return int
        if args == (float,):
            return float
    msg = 'comprehensions need a statically typed `list[T]` source; annotate it as `list[int]` or `list[float]`.'
    _reject(state, node=node, reason=msg)


def _is_list_index(node: ast.expr) -> bool:
    """Return whether a subscript spells a static integer position into a list."""
    if not isinstance(node, ast.Subscript) or isinstance(node.slice, ast.Slice):
        return False
    target = node.slice
    if isinstance(target, ast.Constant):
        return type(target.value) is int
    if isinstance(target, ast.UnaryOp) and isinstance(target.op, (ast.UAdd, ast.USub)):
        return isinstance(target.operand, ast.Constant) and type(target.operand.value) is int
    return False


def _is_collection_index(node: ast.expr) -> bool:
    """Return whether a subscript reads a collection element, with the kind solved later."""
    return isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice)


def _is_dict_index(node: ast.expr) -> bool:
    """Return whether a subscript spells a static string key into a mapping."""
    if not isinstance(node, ast.Subscript) or isinstance(node.slice, ast.Slice):
        return False
    target = node.slice
    if isinstance(target, ast.Constant):
        return type(target.value) is str
    return False


def _dict_element_shape(state: _LoweringState, node: ast.AST, shape: Shape) -> LeafShape:
    """Return the value contract of a `dict[str, T]` target, rejecting anything else statically."""
    if not isinstance(shape, LeafShape):
        msg = 'indexing a dict needs a `dict[str, T]` collection with a declared value type; pick a mapping instead.'
        _reject(state, node=node, reason=msg)
    element = shape.element
    if element is None or not isinstance(element, LeafShape):
        msg = 'indexing needs a declared value type; annotate the collection as `dict[str, T]` instead.'
        _reject(state, node=node, reason=msg)
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.dict import Dict as _Dict

    kinds = {kind for kind in shape.types or () if kind is not type(None)}
    if not kinds or any(
        not (kind is dict or (inspect.isclass(kind) and issubclass(kind, (_Dict, _DataDict)))) for kind in kinds
    ):
        names = ', '.join(f'`{kind.__name__}`' for kind in kinds) if kinds else 'an unknown type'
        msg = f'indexing a dict reads `dict` collections, not {names}.'
        _reject(state, node=node, reason=msg)
    return element


def _index_key_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> None:
    """Reject a mapping key whose static type is not a present `str`."""
    from aiida.orm import Str as _Str

    if not isinstance(shape, LeafShape):
        msg = 'indexing a dict needs a `str` key.'
        _reject(state, node=node, reason=msg)
    types = shape.types
    if not types or not shape.required or type(None) in types:
        msg = 'indexing a dict needs a present `str` key.'
        _reject(state, node=node, reason=msg)
    assert types is not None
    for kind in types:
        if kind is not str and not (inspect.isclass(kind) and issubclass(kind, _Str)):
            name = getattr(kind, '__name__', repr(kind))
            msg = f'indexing a dict needs a `str` key, not `{name}`.'
            _reject(state, node=node, reason=msg)


def _list_element_shape(state: _LoweringState, node: ast.AST, shape: Shape) -> LeafShape:
    """Return the member contract of a `list[T]` target, rejecting anything else statically."""
    if not isinstance(shape, LeafShape):
        msg = 'indexing a list needs a `list[T]` collection with a declared member type; pick a list instead.'
        _reject(state, node=node, reason=msg)
    element = shape.element
    if element is None or not isinstance(element, LeafShape):
        msg = 'indexing needs a declared member type; annotate the collection as `list[T]` instead.'
        _reject(state, node=node, reason=msg)
    from aiida.orm.nodes.data.container import DataList as _DataList
    from aiida.orm.nodes.data.list import List as _List

    kinds = {kind for kind in shape.types or () if kind is not type(None)}
    if not kinds or any(
        not (kind is list or (inspect.isclass(kind) and issubclass(kind, (_List, _DataList)))) for kind in kinds
    ):
        names = ', '.join(f'`{kind.__name__}`' for kind in kinds) if kinds else 'an unknown type'
        msg = f'indexing a list reads `list` collections, not {names}.'
        _reject(state, node=node, reason=msg)
    return element


def _index_position_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> None:
    """Reject a list position whose static type is not a present `int`."""
    from aiida.orm import Int as _Int

    if not isinstance(shape, LeafShape):
        msg = 'indexing a list needs an `int` index.'
        _reject(state, node=node, reason=msg)
    types = shape.types
    if not types or not shape.required or type(None) in types:
        msg = 'indexing a list needs a present `int` index.'
        _reject(state, node=node, reason=msg)
    assert types is not None
    for kind in types:
        if kind is not int and not (inspect.isclass(kind) and issubclass(kind, _Int)):
            name = getattr(kind, '__name__', repr(kind))
            msg = f'indexing a list needs an `int` index, not `{name}`.'
            _reject(state, node=node, reason=msg)


_LITERAL_SCALARS: t.Final = (bool, int, float, str)
"""Exact scalar types a collection literal may hold; `bool` stays distinct from `int`."""


def _collection_literal(
    state: _LoweringState, node: ast.expr
) -> tuple[Literal, t.Literal['list'] | t.Literal['dict'], LeafShape] | None:
    """Lower a nonempty homogeneous scalar list/dict literal, or return `None`.

    Collection literals only run inside collection expressions (indexing, slicing,
    `len`, `sum`, and comprehension sources), so the member type must be known
    statically: every element shares one exact scalar type, mappings key on `str`,
    and unpacking never runs. Anything else is rejected with its working alternative.
    """
    if isinstance(node, ast.List):
        if not node.elts:
            msg = (
                'collection literals carry their member type, so they cannot be empty; '
                + 'pass a `list[T]` input or task output instead'
            )
            _reject(state, node=node, reason=msg)
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                msg = (
                    'collection literals list every element, so they take no unpacking; '
                    + 'list each element literally instead'
                )
                _reject(state, node=elt, reason=msg)
            if not isinstance(elt, ast.Constant) or type(elt.value) not in _LITERAL_SCALARS:
                msg = (
                    'collection literals hold `int`, `float`, `str`, or `bool` constants; '
                    + 'compute other values in a task instead'
                )
                _reject(state, node=elt, reason=msg)
        kinds = {type(elt.value) for elt in node.elts if isinstance(elt, ast.Constant)}
        if len(kinds) != 1:
            msg = (
                'collection literals hold one scalar type; '
                + 'use one type per literal or compute the mix in a task instead'
            )
            _reject(state, node=node, reason=msg)
        kind = next(iter(kinds))
        try:
            return (
                literal([elt.value for elt in node.elts if isinstance(elt, ast.Constant)]),
                'list',
                LeafShape(types=(kind,)),
            )
        except GraphTypeCheckError:
            msg = (
                'literals are saved with the graph, which only holds finite values; '
                + 'inline numbers must be finite; compute non-finite values in tasks instead'
            )
            _reject(state, node=node, reason=msg)
    if isinstance(node, ast.Dict):
        if not node.keys:
            msg = (
                'collection literals carry their member type, so they cannot be empty; '
                + 'pass a `dict[str, T]` input or task output instead'
            )
            _reject(state, node=node, reason=msg)
        for key in node.keys:
            if key is None:
                msg = (
                    'collection literals list every entry, so they take no unpacking; '
                    + 'list each entry literally instead'
                )
                _reject(state, node=node, reason=msg)
            if not isinstance(key, ast.Constant) or type(key.value) is not str:
                msg = (
                    'mapping literals key on `str` constants; '
                    + 'compute dynamic keys in a task instead'
                )
                _reject(state, node=key, reason=msg)
        for value in node.values:
            if not isinstance(value, ast.Constant) or type(value.value) not in _LITERAL_SCALARS:
                msg = (
                    'collection literals hold `int`, `float`, `str`, or `bool` constants; '
                    + 'compute other values in a task instead'
                )
                _reject(state, node=value, reason=msg)
        kinds = {type(value.value) for value in node.values if isinstance(value, ast.Constant)}
        if len(kinds) != 1:
            msg = (
                'collection literals hold one scalar type; '
                + 'use one type per literal or compute the mix in a task instead'
            )
            _reject(state, node=node, reason=msg)
        kind = next(iter(kinds))
        mapping = {
            key.value: value.value
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
        }
        try:
            return literal(mapping), 'dict', LeafShape(types=(kind,))
        except GraphTypeCheckError:
            msg = (
                'literals are saved with the graph, which only holds finite values; '
                + 'inline numbers must be finite; compute non-finite values in tasks instead'
            )
            _reject(state, node=node, reason=msg)
    return None


def _lower_list_index(
    state: _LoweringState,
    node: ast.Subscript,
    captures: dict[str, _Reference],
) -> tuple[Index, type[int] | type[float] | type[str] | type[bool]]:
    """Lower one integer subscript over a typed list to an `Index` expression."""
    if isinstance(node.value, (ast.List, ast.Dict)):
        found = _collection_literal(state, node.value)
        assert found is not None
        target_literal, container, element = found
        if container != 'list':
            msg = 'indexing a list reads `list` collections, not `dict`.'
            _reject(state, node=node.value, reason=msg)
        target_expr: Expression = target_literal
    else:
        target_ref = _lower_value(state, node.value)
        assert isinstance(target_ref, _Reference)
        element = _list_element_shape(state, node.value, target_ref.shape)
        target_expr = ref(_capture_wire(captures, target_ref))
    index_node = node.slice
    if isinstance(index_node, ast.Constant) and type(index_node.value) is int:
        index_expr: Expression = literal(index_node.value)
    elif isinstance(index_node, ast.UnaryOp) and isinstance(index_node.op, (ast.UAdd, ast.USub)):
        try:
            position = ast.literal_eval(index_node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            msg = 'indexing a list needs an `int` index.'
            _reject(state, node=index_node, reason=msg)
        if type(position) is not int:
            msg = 'indexing a list needs an `int` index.'
            _reject(state, node=index_node, reason=msg)
        index_expr = literal(position)
    elif isinstance(index_node, (ast.Name, ast.Attribute, ast.Subscript)):
        index_ref = _lower_value(state, index_node)
        assert isinstance(index_ref, _Reference)
        _index_position_kind(state, index_node, index_ref.shape)
        index_expr = ref(_capture_wire(captures, index_ref))
    else:
        inline, kind = _lower_inline_expression(state, index_node, None, captures)
        if kind is not int:
            msg = 'indexing a list needs an `int` index.'
            _reject(state, node=index_node, reason=msg)
        index_expr = inline
    element_types = element.types or ()
    from aiida.orm import Bool as _Bool
    from aiida.orm import Float as _Float
    from aiida.orm import Int as _Int
    from aiida.orm import Str as _Str

    kinds: set[type[int] | type[float] | type[str] | type[bool]] = set()
    for option in element_types:
        if option is bool or option is _Bool:
            kinds.add(bool)
        elif option is int or (inspect.isclass(option) and issubclass(option, _Int)):
            kinds.add(int)
        elif option is float or (inspect.isclass(option) and issubclass(option, _Float)):
            kinds.add(float)
        elif option is str or (inspect.isclass(option) and issubclass(option, _Str)):
            kinds.add(str)
        else:
            name = getattr(option, '__name__', repr(option))
            msg = f'inline list elements are `int`, `float`, `str`, or `bool`, not `{name}`.'
            _reject(state, node=node.value, reason=msg)
    if len(kinds) != 1:
        msg = 'indexing needs one known member type; annotate a single `list[T]` instead.'
        _reject(state, node=node.value, reason=msg)
    return Index(target=target_expr, index=index_expr), next(iter(kinds))


def _lower_dict_index(
    state: _LoweringState,
    node: ast.Subscript,
    captures: dict[str, _Reference],
) -> tuple[Index, type[int] | type[float] | type[str] | type[bool]]:
    """Lower one string-key subscript over a typed mapping to an `Index` expression."""
    if isinstance(node.value, (ast.List, ast.Dict)):
        found = _collection_literal(state, node.value)
        assert found is not None
        target_literal, container, element = found
        if container != 'dict':
            msg = 'indexing a dict reads `dict` collections, not `list`.'
            _reject(state, node=node.value, reason=msg)
        target_expr: Expression = target_literal
    else:
        target_ref = _lower_value(state, node.value)
        assert isinstance(target_ref, _Reference)
        element = _dict_element_shape(state, node.value, target_ref.shape)
        target_expr = ref(_capture_wire(captures, target_ref))
    index_node = node.slice
    if isinstance(index_node, ast.Constant) and type(index_node.value) is str:
        index_expr: Expression = literal(index_node.value)
    elif isinstance(index_node, (ast.Name, ast.Attribute, ast.Subscript)):
        index_ref = _lower_value(state, index_node)
        assert isinstance(index_ref, _Reference)
        _index_key_kind(state, index_node, index_ref.shape)
        index_expr = ref(_capture_wire(captures, index_ref))
    else:
        index_expr = _lower_str_operand(state, index_node, None, captures)
    element_types = element.types or ()
    from aiida.orm import Bool as _Bool
    from aiida.orm import Float as _Float
    from aiida.orm import Int as _Int
    from aiida.orm import Str as _Str

    kinds: set[type[int] | type[float] | type[str] | type[bool]] = set()
    for option in element_types:
        if option is bool or option is _Bool:
            kinds.add(bool)
        elif option is int or (inspect.isclass(option) and issubclass(option, _Int)):
            kinds.add(int)
        elif option is float or (inspect.isclass(option) and issubclass(option, _Float)):
            kinds.add(float)
        elif option is str or (inspect.isclass(option) and issubclass(option, _Str)):
            kinds.add(str)
        else:
            name = getattr(option, '__name__', repr(option))
            msg = f'inline mapping values are `int`, `float`, `str`, or `bool`, not `{name}`.'
            _reject(state, node=node.value, reason=msg)
    if len(kinds) != 1:
        msg = 'indexing needs one known value type; annotate a single `dict[str, T]` instead.'
        _reject(state, node=node.value, reason=msg)
    return Index(target=target_expr, index=index_expr), next(iter(kinds))


def _materialize_dict_index(state: _LoweringState, node: ast.Subscript) -> _Reference:
    """Evaluate one string-key subscript over a typed mapping inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, kind = _lower_dict_index(state, node, captures)
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _materialize_collection_index(state: _LoweringState, node: ast.Subscript) -> _Reference:
    """Evaluate one wire-keyed subscript, solving list versus dict from the target contract."""
    if isinstance(node.value, ast.List):
        return _materialize_list_index(state, node)
    if isinstance(node.value, ast.Dict):
        return _materialize_dict_index(state, node)
    target_ref = _lower_value(state, node.value)
    assert isinstance(target_ref, _Reference)
    shape = target_ref.shape
    kinds = {kind for kind in (shape.types or ()) if kind is not type(None)} if isinstance(shape, LeafShape) else set()
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.container import DataList as _DataList
    from aiida.orm.nodes.data.dict import Dict as _Dict
    from aiida.orm.nodes.data.list import List as _List

    is_mapping = any(kind is dict or (inspect.isclass(kind) and issubclass(kind, (_Dict, _DataDict))) for kind in kinds)
    is_sequence = any(
        kind is list or (inspect.isclass(kind) and issubclass(kind, (_List, _DataList))) for kind in kinds
    )
    if is_mapping and not is_sequence:
        return _materialize_dict_index(state, node)
    return _materialize_list_index(state, node)


def _materialize_list_index(state: _LoweringState, node: ast.Subscript) -> _Reference:
    """Evaluate one integer subscript over a typed list inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, kind = _lower_list_index(state, node, captures)
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _lower_comprehension_filters(
    state: _LoweringState,
    conditions: list[ast.expr],
    item: _InlineItem,
    captures: dict[str, _Reference],
) -> tuple[Expression, ...]:
    """Lower comprehension `if` guards to bool expressions over the bound element."""
    lowered: list[Expression] = []
    for condition in conditions:
        if not isinstance(condition, ast.Compare):
            msg = 'comprehension filters compare the bound element; compare values instead.'
            _reject(state, node=condition, reason=msg)
        for child in ast.walk(condition):
            if isinstance(child, ast.Call):
                msg = (
                    'calls run once per line, but this call needs one run per element; '
                    + 'write out one call per value instead'
                )
                _reject(state, node=child, reason=msg)
            if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                msg = 'maps do not nest inline; put the inner map on its own line first.'
                _reject(state, node=child, reason=msg)
        expression, _ = _lower_ordering(state, condition, item, captures)
        lowered.append(expression)
    return tuple(lowered)


def _materialize_comprehension(state: _LoweringState, node: ast.ListComp) -> _Reference:
    """Evaluate one `[element for item in values]` map inline as an expression step."""
    if len(node.generators) != 1:
        msg = 'only one `for` clause runs inline; nest maps across lines or put the loop in a task instead.'
        _reject(state, node=node, reason=msg)
    (generator,) = node.generators
    if generator.is_async:
        msg = 'tasks run to completion without waiting, so only synchronous `for` runs inline.'
        _reject(state, node=node, reason=msg)
    if not isinstance(generator.target, ast.Name):
        msg = 'only a simple name takes each element; unpack or match elements in a task instead.'
        _reject(state, node=node, reason=msg)
    if not isinstance(generator.iter, (ast.Name, ast.List)):
        if isinstance(generator.iter, ast.Call):
            msg = 'calls hide a call site; put the collection on its own line before mapping over it.'
        else:
            msg = 'mapping needs a `list` input or an earlier comprehension; pass the collection by name instead.'
        _reject(state, node=generator.iter, reason=msg)
    target = generator.target.id
    for child in ast.walk(node.elt):
        if isinstance(child, ast.Call):
            msg = (
                'calls run once per line, but this call needs one run per element; '
                + 'write out one call per value instead'
            )
            _reject(state, node=child, reason=msg)
        if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            msg = 'maps do not nest inline; put the inner map on its own line first.'
            _reject(state, node=child, reason=msg)
    source_expr: Expression
    captures: dict[str, _Reference] = {}
    if isinstance(generator.iter, ast.List):
        found = _collection_literal(state, generator.iter)
        assert found is not None
        source_literal, _, literal_element = found
        literal_kinds = set(literal_element.types or ())
        if literal_kinds != {int} and literal_kinds != {float}:
            msg = 'comprehensions map numbers, not `str`; put string maps in a task instead.'
            _reject(state, node=generator.iter, reason=msg)
        source_kind = t.cast('type[int] | type[float]', next(iter(literal_kinds)))
        source_expr = source_literal
    else:
        source = _lower_value(state, generator.iter)
        if not isinstance(source, _Reference):
            msg = 'mapping needs a `list` input or an earlier comprehension; pass the collection by name instead.'
            _reject(state, node=generator.iter, reason=msg)
        assert isinstance(source, _Reference)
        source_kind = _comprehension_source_kind(state, generator.iter, source)
        source_expr = ref(_capture_wire(captures, source))
    item_binding: _InlineItem = (target, _COMPREHENSION_ITEM, source_kind)
    filters = _lower_comprehension_filters(state, list(generator.ifs), item_binding, captures)
    element, element_kind = _lower_inline_expression(state, node.elt, item=item_binding, captures=captures)
    if element_kind is str:
        msg = 'comprehensions map numbers, not `str`; put string maps in a task instead.'
        _reject(state, node=node.elt, reason=msg)
    # `is` does not narrow `type[...]` unions; the rejection above settled the `str` case.
    expression = ListComprehension(
        element=element,
        source=source_expr,
        item=_COMPREHENSION_ITEM,
        kind=t.cast('type[int] | type[float]', element_kind),
        source_kind=source_kind,
        filters=filters,
    )
    # The member contract travels on the result shape, so later indexing and
    # `for` loops read the same element type without re-solving the expression.
    return _place_expression(
        state, expression=expression, captures=captures, kind=list, element=LeafShape(types=(element_kind,))
    )


def _dictcomp_source_kind(state: _LoweringState, node: ast.expr, reference: _Reference) -> type[int] | type[float]:
    """Return the value kind of a dict comprehension source: a `dict[str, T]` graph input."""
    if reference.task is not None:
        msg = (
            'dict comprehensions rebuild a `dict` graph input inline; '
            + 'pass any other collection through a task instead'
        )
        _reject(state, node=node, reason=msg)
    if isinstance(reference.shape, LeafShape) and (_kind := _scalar_element_kind(reference.shape)) is not None:
        return _kind
    annotation = state.definition.hints.get(reference.port)
    if t.get_origin(annotation) is dict:
        args = t.get_args(annotation)
        if args == (str, int):
            return int
        if args == (str, float):
            return float
    msg = 'dict comprehensions need a statically typed `dict[str, T]` source; annotate it as `dict[str, int]`.'
    _reject(state, node=node, reason=msg)


def _materialize_dictcomp(state: _LoweringState, node: ast.DictComp) -> _Reference:
    """Evaluate one `{key: value for key, item in mapping.items()}` rebuild inline."""
    if len(node.generators) != 1:
        msg = 'only one `for` clause runs inline; nest maps across lines or put the loop in a task instead.'
        _reject(state, node=node, reason=msg)
    (generator,) = node.generators
    if generator.is_async:
        msg = 'tasks run to completion without waiting, so only synchronous `for` runs inline.'
        _reject(state, node=node, reason=msg)
    if not isinstance(generator.target, (ast.Tuple, ast.List)) or len(generator.target.elts) != 2:
        msg = 'only `for key, value in mapping.items()` iterates mappings; name both parts instead.'
        _reject(state, node=generator.target, reason=msg)
    key_target, value_target = generator.target.elts
    if not isinstance(key_target, ast.Name) or not isinstance(value_target, ast.Name):
        msg = 'only `for key, value in mapping.items()` iterates mappings; name both parts instead.'
        _reject(state, node=generator.target, reason=msg)
    if key_target.id == value_target.id:
        msg = 'comprehension targets bind distinct names.'
        _reject(state, node=generator.target, reason=msg)
    call = generator.iter
    if not (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == 'items'
        and not call.args
        and not call.keywords
    ):
        msg = 'dict comprehensions iterate `mapping.items()`; pass the mapping with `.items()` instead.'
        _reject(state, node=generator.iter, reason=msg)
    for child in (*ast.walk(node.key), *ast.walk(node.value)):
        if isinstance(child, ast.Call):
            msg = (
                'calls run once per line, but this call needs one run per element; '
                + 'write out one call per value instead'
            )
            _reject(state, node=child, reason=msg)
        if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            msg = 'maps do not nest inline; put the inner map on its own line first.'
            _reject(state, node=child, reason=msg)
    if not isinstance(node.key, ast.Name) or node.key.id != key_target.id:
        msg = 'dict comprehension keys stay under their bound name; key on the bound key instead.'
        _reject(state, node=node.key, reason=msg)
    source_expr: Expression
    captures: dict[str, _Reference] = {}
    if isinstance(call.func.value, ast.Dict):
        dict_found = _collection_literal(state, call.func.value)
        assert dict_found is not None
        dict_literal, _, dict_element = dict_found
        dict_kinds = set(dict_element.types or ())
        if dict_kinds != {int} and dict_kinds != {float}:
            msg = 'dict comprehensions map numbers, not `str`; put string maps in a task instead.'
            _reject(state, node=generator.iter, reason=msg)
        source_kind = t.cast('type[int] | type[float]', next(iter(dict_kinds)))
        source_expr = dict_literal
    else:
        source = _lower_value(state, call.func.value)
        if not isinstance(source, _Reference):
            msg = 'dict comprehensions rebuild a `dict` input; pass the mapping by name instead.'
            _reject(state, node=generator.iter, reason=msg)
        assert isinstance(source, _Reference)
        source_kind = _dictcomp_source_kind(state, generator.iter, source)
        source_expr = ref(_capture_wire(captures, source))
    value_binding: _InlineItem = (value_target.id, _COMPREHENSION_ITEM, source_kind)
    filters = _lower_comprehension_filters(state, list(generator.ifs), value_binding, captures)
    value_expr, value_kind = _lower_inline_expression(state, node.value, item=value_binding, captures=captures)
    if value_kind is str:
        msg = 'dict comprehensions map numbers, not `str`; put string maps in a task instead.'
        _reject(state, node=node.value, reason=msg)
    expression = DictComprehension(
        key=ref(_COMPREHENSION_KEY),
        value=value_expr,
        source=source_expr,
        key_item=_COMPREHENSION_KEY,
        value_item=_COMPREHENSION_ITEM,
        kind=t.cast('type[int] | type[float]', value_kind),
        source_kind=source_kind,
        filters=filters,
    )
    # The key placeholder never wires as an input; evaluation binds it per entry.
    _ = key_target.id
    return _place_expression(state, expression=expression, captures=captures, kind=dict)


def _is_slice(node: ast.expr) -> bool:
    """Return whether a subscript spells a `lower:upper:step` slice."""
    return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)


def _slice_target_shape(state: _LoweringState, node: ast.AST, shape: Shape) -> tuple[type[list] | type[str], LeafShape | None]:
    """Return the result container and preserved member of a slice target."""
    from aiida.orm import Str as _Str
    from aiida.orm.nodes.data.container import DataList as _DataList
    from aiida.orm.nodes.data.list import List as _List

    if not isinstance(shape, LeafShape):
        msg = 'slicing needs a `list[T]` or `str` collection; pick a sliceable wire instead.'
        _reject(state, node=node, reason=msg)
    kinds = {kind for kind in shape.types or () if kind is not type(None)}
    is_sequence = any(
        kind is list or (inspect.isclass(kind) and issubclass(kind, (_List, _DataList))) for kind in kinds
    )
    is_text = any(kind is str or (inspect.isclass(kind) and issubclass(kind, _Str)) for kind in kinds)
    if is_sequence and not is_text:
        element = shape.element
        if element is None or not isinstance(element, LeafShape):
            msg = 'slicing a list needs a declared member type; annotate it as `list[T]` instead.'
            _reject(state, node=node, reason=msg)
        return list, element
    if is_text and not is_sequence:
        return str, None
    if not kinds:
        msg = 'slicing needs a known `list[T]` or `str` type; annotate the value instead.'
        _reject(state, node=node, reason=msg)
    names = ', '.join(f'`{kind.__name__}`' for kind in kinds) if kinds else 'an unknown type'
    msg = f'slicing reads `list` and `str` collections, not {names}.'
    _reject(state, node=node, reason=msg)


def _lower_slice_bound(
    state: _LoweringState,
    node: ast.expr | None,
    captures: dict[str, _Reference],
) -> Expression:
    """Lower one optional slice bound: omitted reads as `None`, otherwise a present `int`."""
    if node is None:
        return literal(None)
    if isinstance(node, ast.Constant) and node.value is None:
        return literal(None)
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return literal(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        try:
            position = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            msg = 'slicing needs optional `int` bounds and step.'
            _reject(state, node=node, reason=msg)
        if type(position) is not int:
            msg = 'slicing needs optional `int` bounds and step.'
            _reject(state, node=node, reason=msg)
        return literal(position)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        bound_ref = _lower_value(state, node)
        assert isinstance(bound_ref, _Reference)
        from aiida.orm import Int as _BoundInt

        shape = bound_ref.shape
        if not isinstance(shape, LeafShape) or not shape.required or type(None) in (shape.types or ()):
            msg = 'slicing needs optional `int` bounds and step.'
            _reject(state, node=node, reason=msg)
        assert shape.types is not None
        for kind in shape.types:
            if kind is not int and not (inspect.isclass(kind) and issubclass(kind, _BoundInt)):
                msg = 'slicing needs optional `int` bounds and step.'
                _reject(state, node=node, reason=msg)
        return ref(_capture_wire(captures, bound_ref))
    inline, kind = _lower_inline_expression(state, node, None, captures)
    if kind is not int:
        msg = 'slicing needs optional `int` bounds and step.'
        _reject(state, node=node, reason=msg)
    return inline


def _lower_slice(
    state: _LoweringState,
    node: ast.Subscript,
    captures: dict[str, _Reference],
) -> tuple[Slice, type[list] | type[str], LeafShape | None]:
    """Lower one slice over a typed list (keeping `T`) or a `str`."""
    assert isinstance(node.slice, ast.Slice)
    kind: type[list] | type[str]
    element: LeafShape | None
    if isinstance(node.value, (ast.List, ast.Dict)):
        found = _collection_literal(state, node.value)
        assert found is not None
        target_literal, container, literal_element = found
        if container != 'list':
            msg = 'slicing reads `list` and `str` collections, not `dict`.'
            _reject(state, node=node.value, reason=msg)
        target_expr: Expression = target_literal
        kind, element = list, literal_element
    else:
        target_ref = _lower_value(state, node.value)
        assert isinstance(target_ref, _Reference)
        kind, element = _slice_target_shape(state, node.value, target_ref.shape)
        target_expr = ref(_capture_wire(captures, target_ref))
    lower = _lower_slice_bound(state, node.slice.lower, captures)
    upper = _lower_slice_bound(state, node.slice.upper, captures)
    step = _lower_slice_bound(state, node.slice.step, captures)
    return Slice(target=target_expr, lower=lower, upper=upper, step=step), kind, element


def _materialize_slice(state: _LoweringState, node: ast.Subscript) -> _Reference:
    """Evaluate one slice over a typed list or string inline as an expression step."""
    captures: dict[str, _Reference] = {}
    expression, kind, element = _lower_slice(state, node, captures)
    return _place_expression(state, expression=expression, captures=captures, kind=kind, element=element)


def _place_expression(
    state: _LoweringState,
    *,
    expression: Expression,
    captures: Mapping[str, _Reference],
    kind: type,
    element: Shape | None = None,
) -> _Reference:
    """Place a completed expression tree and wire its captured graph values."""
    instance = _claim_name(state, 'expression')
    input_shape = NamespaceShape(fields=tuple((name, origin.shape) for name, origin in captures.items()))
    result_shape = LeafShape(types=(kind,), element=element)
    task = ExpressionTask(name=instance, expression=expression, input_shape=input_shape, result_shape=result_shape)
    for name, origin in captures.items():
        _wire(state, instance=instance, port=name, value=origin, given=task.inputs)
    state.tasks.append(task)
    return _Reference(instance, port='result', shape=result_shape)


def _capture_wire(captures: dict[str, _Reference], reference: _Reference) -> str:
    """Collect one typed wire under its placeholder input name, returning the placeholder."""
    for placeholder, existing in captures.items():
        if existing.task == reference.task and existing.port == reference.port:
            return placeholder
    placeholder = f'arg{len(captures)}'
    captures[placeholder] = reference
    return placeholder


def _walrus_target(node: ast.NamedExpr) -> str:
    """Return the plain name an assignment expression binds."""
    assert isinstance(node.target, ast.Name)
    return node.target.id


def _contains_walrus(node: ast.AST) -> bool:
    """Return whether `node` holds an assignment expression."""
    return any(isinstance(child, ast.NamedExpr) for child in ast.walk(node))


def _reject_conditional_walrus(state: _LoweringState, node: ast.expr, *, where: str) -> None:
    """Reject an assignment expression that may never run, naming where it sits.

    Skipped boolean sides, conditional arms, and per-item comprehension code bind
    only when that path runs, so no later statement may read the name. Failing here
    keeps the wire from leaking as possibly unbound.
    """
    for child in ast.walk(node):
        if isinstance(child, ast.NamedExpr):
            msg = (
                f'`:=` {where} only binds when that path runs, so later lines cannot read it; '
                + 'bind the value on its own line before this statement instead'
            )
            _reject(state, node=child, reason=msg)


def _collect_walrus(state: _LoweringState, node: ast.expr, collected: list[tuple[str, ast.expr]]) -> ast.expr:
    """Rewrite unconditional `:=` bindings out of `node`, collecting them in evaluation order.

    Each collected entry pairs the target name with its already rewritten value, so
    placing the entries in order evaluates exactly what the enclosing statement would.
    Conditional positions never bind: they fail above instead of leaking a possibly
    unbound wire.
    """
    if isinstance(node, ast.NamedExpr):
        node.value = _collect_walrus(state, node.value, collected)
        target = _walrus_target(node)
        if target == '_':
            msg = (
                '`_` discards a value instead of binding it, so it cannot carry an assignment expression; '
                + 'bind the value to a name instead'
            )
            _reject(state, node=node, reason=msg)
        collected.append((target, node.value))
        replacement = ast.Name(id=target, ctx=ast.Load())
        ast.copy_location(replacement, node)
        return replacement
    if isinstance(node, ast.BoolOp):
        node.values[0] = _collect_walrus(state, node.values[0], collected)
        for skipped in node.values[1:]:
            _reject_conditional_walrus(state, skipped, where='on the skipped side of `and`/`or`')
        return node
    if isinstance(node, ast.IfExp):
        node.test = _collect_walrus(state, node.test, collected)
        _reject_conditional_walrus(state, node.body, where='in a conditional arm')
        _reject_conditional_walrus(state, node.orelse, where='in a conditional arm')
        return node
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        for generator in node.generators:
            generator.iter = _collect_walrus(state, generator.iter, collected)
            for condition in generator.ifs:
                _reject_conditional_walrus(state, condition, where='in a comprehension filter')
        _reject_conditional_walrus(state, node.elt, where='in a comprehension element')
        return node
    if isinstance(node, ast.DictComp):
        for generator in node.generators:
            generator.iter = _collect_walrus(state, generator.iter, collected)
            for condition in generator.ifs:
                _reject_conditional_walrus(state, condition, where='in a comprehension filter')
        _reject_conditional_walrus(state, node.key, where='in a comprehension element')
        _reject_conditional_walrus(state, node.value, where='in a comprehension element')
        return node
    if isinstance(node, ast.Call):
        node.func = _collect_walrus(state, node.func, collected)
        node.args = [_collect_walrus(state, arg, collected) for arg in node.args]
        for keyword in node.keywords:
            keyword.value = _collect_walrus(state, keyword.value, collected)
        return node
    if isinstance(node, ast.Compare):
        node.left = _collect_walrus(state, node.left, collected)
        node.comparators = [_collect_walrus(state, comparator, collected) for comparator in node.comparators]
        return node
    if isinstance(node, ast.BinOp):
        node.left = _collect_walrus(state, node.left, collected)
        node.right = _collect_walrus(state, node.right, collected)
        return node
    if isinstance(node, ast.UnaryOp):
        node.operand = _collect_walrus(state, node.operand, collected)
        return node
    if isinstance(node, ast.Attribute):
        node.value = _collect_walrus(state, node.value, collected)
        return node
    if isinstance(node, ast.Subscript):
        node.value = _collect_walrus(state, node.value, collected)
        node.slice = _collect_walrus(state, node.slice, collected)
        return node
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        node.elts = [_collect_walrus(state, elt, collected) for elt in node.elts]
        return node
    if isinstance(node, ast.Starred):
        node.value = _collect_walrus(state, node.value, collected)
        return node
    if isinstance(node, ast.Dict):
        node.keys = [_collect_walrus(state, key, collected) if key is not None else None for key in node.keys]
        node.values = [_collect_walrus(state, value, collected) for value in node.values]
        return node
    if isinstance(node, ast.JoinedStr):
        node.values = [_collect_walrus(state, value, collected) for value in node.values]
        return node
    if isinstance(node, ast.FormattedValue):
        node.value = _collect_walrus(state, node.value, collected)
        if node.format_spec is not None:
            walked = _collect_walrus(state, node.format_spec, collected)
            assert isinstance(walked, ast.JoinedStr)
            node.format_spec = walked
        return node
    return node


def _place_walrus_binds(state: _LoweringState, collected: list[tuple[str, ast.expr]]) -> None:
    """Lower collected `:=` bindings in evaluation order, like assignments on their own lines."""
    for name, value in collected:
        binding = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=value)
        ast.copy_location(binding, value)
        ast.copy_location(binding.targets[0], value)
        ast.fix_missing_locations(binding)
        _lower_assignment(state, binding)


def _hoist_walrus(state: _LoweringState, expression: ast.expr) -> ast.expr:
    """Bind unconditionally evaluated `:=` targets, returning the rewritten expression.

    Each binding places exactly as an assignment on its own line just before the
    enclosing statement, so later statements read the name as an ordinary wire.
    A binding always introduces a fresh name in its scope: rebinding stays spelled
    with plain `=`. Names bound on paths that may not run never surface here;
    those fail with their own diagnostic instead of leaking a possibly unbound wire.
    """
    collected: list[tuple[str, ast.expr]] = []
    rewritten = _collect_walrus(state, expression, collected)
    _place_walrus_binds(state, collected)
    return rewritten


def _lower_named_expr(state: _LoweringState, node: ast.NamedExpr) -> _Reference:
    """Bind one `:=` target where it runs and return its wire.

    The value first sheds its own nested bindings, so every name places in
    evaluation order; the target itself always binds fresh, like a first assignment.
    """
    target = _walrus_target(node)
    if target == '_':
        msg = (
            '`_` discards a value instead of binding it, so it cannot carry an assignment expression; '
            + 'bind the value to a name instead'
        )
        _reject(state, node=node, reason=msg)
    value = _hoist_walrus(state, node.value)
    binding = ast.Assign(targets=[ast.Name(id=target, ctx=ast.Store())], value=value)
    ast.copy_location(binding, node)
    ast.copy_location(binding.targets[0], node.target)
    ast.fix_missing_locations(binding)
    _lower_assignment(state, binding)
    return state.names[target]


def _hoist_loop_test(state: _LoweringState, test: ast.expr) -> tuple[ast.expr, list[ast.stmt]]:
    """Bind `while`-test `:=` targets once, returning the rewritten test and per-pass refreshes.

    The test re-evaluates every pass, so each binding refreshes alongside the loop's
    own condition update, unguarded by jump flags. The refreshes are plain assignments,
    so they rebind the carried loop state like a hand-written update.
    """
    collected: list[tuple[str, ast.expr]] = []
    rewritten = _collect_walrus(state, test, collected)
    copies = [(name, copy.deepcopy(value)) for name, value in collected]
    _place_walrus_binds(state, collected)
    refreshes: list[ast.stmt] = []
    for name, value in copies:
        refresh = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=value)
        ast.copy_location(refresh, test)
        ast.copy_location(refresh.targets[0], test)
        ast.fix_missing_locations(refresh)
        refreshes.append(refresh)
    return rewritten, refreshes


def _lower_assignment(state: _LoweringState, statement: ast.stmt, *, rebind: bool = False) -> str:
    """Bind a call result or an existing reference to assignment targets."""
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
        if name == 'partial':
            msg = (
                '`partial` is reserved for binding fixed inputs without an import, '
                + 'so it cannot name a placement or binding; pick another name instead'
            )
            _reject(state, node=statement, reason=msg)
        if name == 'dataflow':
            msg = (
                '`dataflow` is reserved for explicit parallel regions, '
                + 'so it cannot name a placement or binding; pick another name instead'
            )
            _reject(state, node=statement, reason=msg)
        if name in state.partials:
            msg = (
                'a `partial` binding is fixed where it is declared, so it cannot be rebound; '
                + f'{name!r} already binds a `partial`; assign each result a new name instead of reusing one'
            )
            _reject(state, node=statement, reason=msg)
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
    value = _hoist_walrus(state, statement.value)
    if isinstance(value, ast.Call) and _is_partial_call(state, value):
        if len(names) != 1:
            msg = (
                'a `partial` binds fixed inputs without running anything, so it takes one name; '
                + 'bind it to one name instead'
            )
            _reject(state, node=statement, reason=msg)
        _bind_partial(state, name=names[0], node=value)
        return names[0]
    if _is_lower_call(value):
        assert isinstance(value, ast.Call)
        ref = _materialize_builtin(state, value, kind=str)
    elif _is_startswith_call(value):
        assert isinstance(value, ast.Call)
        ref = _materialize_builtin(state, value, kind=bool)
    elif _is_len_call(value):
        assert isinstance(value, ast.Call)
        ref = _materialize_builtin(state, value, kind=int)
    elif _is_abs_call(value):
        assert isinstance(value, ast.Call)
        ref = _materialize_builtin(state, value, kind=int)
    elif _is_sum_call(value):
        assert isinstance(value, ast.Call)
        captures_sum: dict[str, _Reference] = {}
        expression_sum, kind_sum = _lower_sum_call(state, value, None, captures_sum)
        ref = _place_expression(state, expression=expression_sum, captures=captures_sum, kind=kind_sum)
    elif _is_bytes_call(value):
        assert isinstance(value, ast.Call)
        captures_bytes: dict[str, _Reference] = {}
        expression_bytes, _ = _lower_bytes_call(state, value, None, captures_bytes)
        ref = _place_expression(state, expression=expression_bytes, captures=captures_bytes, kind=bytes)
    elif isinstance(value, ast.Call):
        ref = _lower_call(state, expression=value)
    elif _is_arithmetic(value):
        ref = _materialize_inline_expression(state, value)
    elif _is_bool_expr(value):
        ref = _materialize_bool_expr(state, value)
    elif _is_ifexp(value):
        assert isinstance(value, ast.IfExp)
        ref = _lower_ifexp(state, value)
    elif _is_dictcomp(value):
        assert isinstance(value, ast.DictComp)
        ref = _materialize_dictcomp(state, value)
    elif _is_comprehension(value):
        assert isinstance(value, ast.ListComp)
        ref = _materialize_comprehension(state, value)
    elif _is_fstring(value):
        assert isinstance(value, ast.JoinedStr)
        ref = _materialize_fstring(state, value)
    else:
        found, scalar = _scalar_literal_value(value)
        if found:
            ref = _place_scalar_literal(state, value, scalar)
        else:
            ref = _lower_alias(state, value)
    for name in names:
        state.names[name] = ref
    return names[0]


_AUGASSIGN_OPS: dict[type[ast.operator], str] = {
    ast.Add: 'add',
    ast.Sub: 'sub',
    ast.Mult: 'mul',
    ast.FloorDiv: 'floordiv',
    ast.Mod: 'mod',
    ast.Div: 'truediv',
}


def _lower_augassign(state: _LoweringState, statement: ast.AugAssign, *, rebind: bool = False) -> str:
    """Rebind an existing wire through one supported inline operator.

    Augmented assignment never mutates a collection in place: only a plain name
    rebinds, through the same inline arithmetic (or string `+`) the plain
    assignment form would use. A task call on the right-hand side stays on its
    own line, as with plain inline arithmetic.
    """
    if not isinstance(statement.target, ast.Name):
        msg = (
            'augmented assignment rebinds a whole wire instead of mutating it; '
            + 'assign the collection member through a task or rebind a plain name instead'
        )
        _reject(state, node=statement, reason=msg)
    assert isinstance(statement.target, ast.Name)
    name = statement.target.id
    if name not in state.names:
        msg = (
            'names only exist after a call or an input introduces them; '
            + f'{name!r} is not known here; assign it on an earlier line instead'
        )
        _reject(state, node=statement, reason=msg)
    if type(statement.op) not in _AUGASSIGN_OPS:
        if isinstance(statement.op, ast.Pow):
            msg = 'powers `**` are not supported inline; put this calculation in a task instead.'
        else:
            msg = 'only `+=`, `-=`, `*=`, `//=`, `%=`, and `/=` run inline; put this calculation in a task instead.'
        _reject(state, node=statement, reason=msg)
    if not rebind:
        if name in state.input_shapes:
            msg = (
                'graph inputs are recorded once at launch and cannot be reassigned; '
                + 'bind the result to a new name instead'
            )
            _reject(state, node=statement, reason=msg)
        msg = (
            'a name cannot be reassigned at the graph level; ' + 'assign each result a new name instead of reusing one'
        )
        _reject(state, node=statement, reason=msg)
    combined = ast.BinOp(
        left=ast.Name(id=name, ctx=ast.Load()), op=statement.op, right=_hoist_walrus(state, statement.value)
    )
    ast.copy_location(combined, statement)
    ast.copy_location(combined.left, statement.target)
    ast.fix_missing_locations(combined)
    synthetic = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=combined)
    ast.copy_location(synthetic, statement)
    ast.copy_location(synthetic.targets[0], statement.target)
    ast.fix_missing_locations(synthetic)
    return _lower_assignment(state, synthetic, rebind=True)


def _scalar_literal_value(node: ast.expr) -> tuple[bool, t.Any]:
    """Return `(True, value)` for a finite scalar literal, or `(False, None)` otherwise.

    A string literal binds like any other scalar, and `None` is a literal: both lower
    to an inline literal step, so the value stays visible to scheduling. Only exact
    `None`, `bool`, `int`, `float`, and `str` constants count; collections and other
    objects still belong in tasks. Signed numbers parse as `UnaryOp`, so `-1` folds
    here the same way call arguments already fold it.
    """
    if isinstance(node, ast.Constant) and (node.value is None or type(node.value) in (bool, int, float, str)):
        return True, node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        try:
            value = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return False, None
        if value is None or type(value) in (bool, int, float, str):
            return True, value
    return False, None


def _place_scalar_literal(state: _LoweringState, node: ast.expr, value: t.Any) -> _Reference:
    """Place one finite scalar literal as an inline literal step."""
    try:
        expression = literal(value)
    except GraphTypeCheckError:
        msg = (
            'literals are saved with the graph, which only holds finite values; '
            + 'inline numbers must be finite; compute non-finite values in tasks instead'
        )
        _reject(state, node=node, reason=msg)
    kind = type(None) if value is None else type(value)
    return _place_expression(state, expression=expression, captures={}, kind=kind)


def _lower_alias(state: _LoweringState, value: ast.expr) -> _Reference:
    """Lower a non-call assignment value to its wire, rejecting plain values."""
    reference = _lower_value(state, value)
    if not isinstance(reference, _Reference):
        msg = (
            'only calls are recorded as work; plain values would run without leaving a trace; '
            + 'each line must call a task or graph instead'
        )
        _reject(state, node=value, reason=msg)
    return reference


def _lower_literal_arm(child: _LoweringState, statement: ast.stmt) -> tuple[str, _Reference] | None:
    """Bind one scalar literal branch arm to an inline literal step, or return `None`.

    Branch arms take finite scalar literals (including `None`): the taken side still
    runs an expression step, so the value stays visible to scheduling and provenance.
    """
    if (
        not isinstance(statement, ast.Assign)
        or len(statement.targets) != 1
        or not isinstance(statement.targets[0], ast.Name)
    ):
        return None
    found, value = _scalar_literal_value(statement.value)
    if not found:
        return None
    name = statement.targets[0].id
    if name in child.partials:
        msg = (
            'a branch arm exposes one wire, so a binding alone is not an arm; '
            + 'declare the `partial` before the branch and use it in the arm instead'
        )
        _reject(state=child, node=statement, reason=msg)
    placed = _place_scalar_literal(child, statement.value, value)
    child.names[name] = placed
    return name, placed


def _lower_unpack(state: _LoweringState, statement: ast.Assign, *, rebind: bool = False) -> None:
    """Bind each tuple element to one output of a multi-output call."""
    target: ast.expr = statement.targets[0]
    assert isinstance(target, ast.Tuple)
    names: list[str] = [elt.id for elt in target.elts if isinstance(elt, ast.Name)]
    if (
        not names
        or len(names) != len(target.elts)
        or (not rebind and any(name in state.names or name in state.partials for name in names))
        or any(name in ('partial', 'dataflow') for name in names)
    ):
        msg = (
            'unpacking maps positions to declared output ports, so every element needs a fresh name; '
            + 'give each unpacked output a new name instead'
        )
        _reject(state, node=statement, reason=msg)
    if _contains_walrus(statement.value):
        msg = '`:=` binds one wire, but unpacking names every output of the call; ' + 'unpack the call directly instead'
        _reject(state, node=statement.value, reason=msg)
    if not isinstance(statement.value, ast.Call):
        msg = (
            'only calls are recorded as work; plain values would run without leaving a trace; '
            + 'each line must call a task or graph instead'
        )
        _reject(state, node=statement.value, reason=msg)
    if _is_partial_call(state, statement.value):
        assert isinstance(statement.value, ast.Call)
        msg = (
            'a `partial` binds fixed inputs without running anything, so it takes one name; '
            + 'bind it to one name instead'
        )
        _reject(state, node=statement.value, reason=msg)
    ref: _Reference = _lower_call(state, expression=statement.value, unpack=True)
    assert isinstance(statement.value, ast.Call)
    _, _, catch = _peel_modifiers(state, statement.value)
    if catch:
        _check_catch_target(state, statement.value)
        if len(names) != 2 or names[0] == names[1]:
            msg = '`.catch()` captures the value and the failure, so it unpacks into exactly two names'
            _reject(state, node=target, reason=msg)
    if not isinstance(ref.shape, NamespaceShape):
        if len(names) == 1:
            state.names[names[0]] = ref
            return
        msg = (
            'a single stored value has no fields to select; '
            + 'this task has one output; assign it to one name instead'
        )
        _reject(state, node=statement.value, reason=msg)
    fields: tuple[tuple[str, Shape], ...] = ref.shape.fields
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
    if isinstance(statement, ast.With):
        msg = (
            'a branch arm holds one statement, so a `dataflow` block is not an arm; '
            + 'use the block in straight-line code instead'
        )
        _reject(state, node=statement, reason=msg)
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, ast.Name)
    ):
        name = statement.targets[0].id
        outer = state.names[statement.value.id]  # _collect_region_inputs rejects unknown reads above
        if isinstance(outer.shape, NamespaceShape):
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
        if isinstance(field.shape, NamespaceShape):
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
    elif isinstance(statement, (ast.For, ast.AsyncFor)):
        _lower_for(child, statement=statement)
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
        if isinstance(reference.shape, NamespaceShape):
            return _namespace_arm(child, name=name, value=reference, alias=False)
        # A nested branch only forwards its exposed wire, so the enclosing
        # branch may rekey it like an alias arm when the other arm calls.
        return _Arm(name, child=child, body=_lower_region_body(child, {reference.port: reference}), alias=True)
    elif isinstance(statement, ast.AugAssign):
        _lower_augassign(child, statement, rebind=True)
        assert isinstance(statement.target, ast.Name)
        name = statement.target.id
        reference = child.names[name]
    else:
        armed = _lower_literal_arm(child, statement)
        if armed is not None:
            name, reference = armed
        else:
            name = _lower_assignment(child, statement=statement, rebind=True)
            if name in child.partials:
                msg = (
                    'a branch arm exposes one wire, so a binding alone is not an arm; '
                    + 'declare the `partial` before the branch and use it in the arm instead'
                )
                _reject(state, node=statement, reason=msg)
            reference = child.names[name]
    if isinstance(reference.shape, NamespaceShape):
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
    return isinstance(arm.child.names[arm.name].shape, NamespaceShape)


def _single_assign_target(statement: ast.stmt) -> str | None:
    """Return the assigned plain name, or `None` for other statements."""
    if isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name):
        return statement.target.id
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
        return statement.targets[0].id
    return None


def _passthrough_arm(state: _LoweringState, *, name: str, port: str, shape: Shape) -> _Arm:
    """Lower a missing `else` arm to a region passing the prior binding through."""
    child = _LoweringState(state.definition, stack=state.stack)
    child.inputs[name] = []
    child.input_shapes[name] = shape
    child.names[name] = _Reference(None, port=name, shape=shape)
    if isinstance(shape, NamespaceShape):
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


def _dataflow_context_error(state: _LoweringState, statement: ast.With) -> str | None:
    """Return why a `with` statement is not the intrinsic parallel region, if it is not."""
    if len(statement.items) != 1:
        return 'only `with dataflow():` marks an explicit parallel region; write out one call per line instead'
    item = statement.items[0]
    context = item.context_expr
    if not isinstance(context, ast.Call) or not isinstance(context.func, ast.Name) or context.func.id != 'dataflow':
        return 'only `with dataflow():` marks an explicit parallel region; write out one call per line instead'
    if item.optional_vars is not None:
        return '`with dataflow():` binds nothing, so it takes no `as` target; drop the `as` name instead'
    if context.args or context.keywords:
        return '`with dataflow():` takes no arguments; drop them instead'
    if 'dataflow' in state.names or 'dataflow' in state.partials or 'dataflow' in state.input_shapes:
        return '`dataflow` is reserved for parallel regions, so it cannot name a wire; pick another name instead'
    target = state.definition.function.__globals__.get('dataflow')
    if target is None:
        return '`dataflow` is the intrinsic parallel region; import it with `from aiida.engine import dataflow` instead'
    if target is not dataflow:
        return '`dataflow` names the intrinsic parallel region, so it cannot be rebound; import it instead'
    return None


def _lower_dataflow(state: _LoweringState, statement: ast.With, *, rebind: bool = False) -> None:
    """Lower one explicit parallel region inline, without changing scheduling.

    Placements in the block lower into the surrounding template in source order,
    so names bound before stay visible after and the engine still runs each step
    when its inputs are ready. The block only scopes the declaration: only this
    exact form lowers, and results stay outside it.
    """
    if (reason := _dataflow_context_error(state, statement)) is not None:
        _reject(state, node=statement, reason=reason)
    for node in ast.walk(statement):
        if isinstance(node, ast.Return):
            msg = 'a `dataflow` block declares steps, not results; ' + 'move the return outside the block instead'
            _reject(state, node=node, reason=msg)
    for node in statement.body:
        if isinstance(node, ast.If):
            _lower_branch(state, statement=node)
        elif isinstance(node, ast.While):
            _lower_loop(state, statement=node)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _lower_for(state, statement=node)
        elif isinstance(node, ast.With):
            _lower_dataflow(state, node, rebind=rebind)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            msg = (
                'the body declares a template and never executes, so imports there would do nothing; '
                + 'imports are not supported in graph bodies; import inside task bodies instead'
            )
            _reject(state, node=node, reason=msg)
        elif isinstance(node, ast.ClassDef):
            msg = (
                'body-local classes have no importable source for the daemon to re-import; '
                + 'define process classes at module scope and reference them with `@task` instead'
            )
            _reject(state, node=node, reason=msg)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            _lower_unpack(state, statement=node, rebind=rebind)
        elif isinstance(node, ast.AugAssign):
            _lower_augassign(state, node, rebind=rebind)
        else:
            _lower_assignment(state, node, rebind=rebind)


def _lower_branch(state: _LoweringState, statement: ast.If) -> str:
    """Lower an if statement to a branch control task, returning the exposed wire."""
    _check_branch_shape(state, statement=statement)
    test: ast.expr = statement.test
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
    elif _is_computed_bool(test):
        test = _bind_bool_condition(state, test=test)
    elif _is_ifexp(test):
        assert isinstance(test, ast.IfExp)
        cond = _fresh_wire(state, 'condition')
        state.names[cond] = _lower_ifexp(state, test)
        try:
            _bool_kind(state, test, state.names[cond].shape)
        except GraphLanguageError:
            msg = 'loop tests decide between two sides, so they must be true or false.'
            _reject(state, node=test, reason=msg)
        test = ast.Name(id=cond, ctx=ast.Load())
    # Bind `:=` names before the arms lower, so either side may read them; the test
    # itself always runs, so every binding here is unconditional.
    test = _hoist_walrus(state, test)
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
        second = _passthrough_arm(state, name=first.name, port=selected.port, shape=selected.shape)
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
    """Split `wire is None` into its wire and test kind, or return `None`."""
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
    """Lower `wire is Enum.MEMBER` to a member test, or reject an unknown member.

    The first side resolving to an enum member wins; the other side is the
    wire, checked as usual when it is lowered. A wire tested against an
    unknown name reports the missing member instead of a generic rejection.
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
    """Reject a wire compared against a name that is no declared enum member."""
    for value, other in ((left, right), (right, left)):
        reason = _unknown_member(state, other) if _compares_wire_to_name(state, value, other) else None
        if reason is not None:
            msg = (
                'conditions test declared error members, so the compared name must be one; '
                + f'{ast.unparse(other)!r} {reason}; check the spelling instead'
            )
            _reject(state, node=other, reason=msg)


def _compares_wire_to_name(state: _LoweringState, value: ast.expr, other: ast.expr) -> bool:
    """Return whether one side is a known wire and the other a plain or dotted name."""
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
    """Return whether a name or dotted path starts from a known wire or module."""
    base, _ = _attribute_path(node)
    if not isinstance(base, ast.Name):
        return True
    return base.id in state.names or base.id in state.definition.function.__globals__


def _resolve_enum_member(state: _LoweringState, node: ast.expr) -> tuple[str, str] | None:
    """Return the enum identifier and member name behind a reference, or `None`."""
    base, parts = _attribute_path(node)
    # A base shadowing an enclosing wire stays a wire, as with dotted calls.
    if not isinstance(base, ast.Name) or base.id in state.names:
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
    if _CONDITION_PORT in first.body.inputs or _CONDITION_PORT in second.body.inputs:
        msg = (
            'the condition travels on a reserved port, so a body input with that name would collide; '
            + 'condition conflicts with a branch input; rename one of them'
        )
        _reject(state, node=statement, reason=msg)


def _wire_branch_inputs(
    state: _LoweringState, instance: str, first: _Arm, second: _Arm, test: ast.expr
) -> dict[str, _CapturedValue]:
    """Wire the condition and the region inputs into a branch step."""
    given: dict[str, _CapturedValue] = {}
    _wire(state, instance=instance, port=_CONDITION_PORT, value=_lower_value(state, test), given=given)
    for side in (first, second):
        for name in side.child.inputs:
            if name in side.child.synthetic_fixed:
                _wire_fixed_value(state, instance, name, side.child.synthetic_fixed[name], given)
    read = {path.split('.')[0] for side in (first, second) for path in side.child.inputs}
    for name in sorted(read):
        if any(name in side.child.synthetic_fixed for side in (first, second)):
            continue
        _wire(state, instance=instance, port=name, value=state.names[name], given=given)
    return given


def _body_state_names(body: list[ast.stmt]) -> set[str]:
    """Return the state names a loop body assigns, at any nesting depth."""
    assigned: set[str] = set()
    for node in body:
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            assigned.add(node.target.id)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            assigned.add(node.targets[0].id)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Tuple):
            # A `_` element discards its arm, so it never carries across iterations.
            assigned.update(elt.id for elt in node.targets[0].elts if isinstance(elt, ast.Name) and elt.id != '_')
        elif isinstance(node, ast.If):
            assigned.update(_body_state_names([*node.body, *node.orelse]))
        elif isinstance(node, ast.While):
            assigned.update(_body_state_names(node.body))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            assigned.update(_body_state_names(node.body))
        elif isinstance(node, ast.With):
            assigned.update(_body_state_names(node.body))
    return assigned


def _peek_shape(state: _LoweringState, node: ast.expr) -> Shape | None:
    """Return the contract of a wire read without lowering anything.

    Field selections walk their namespace contract; anything else resolves only
    from a plain name. Unknown names and leaf selections read as `None`, so the
    lowering itself still reports them with its precise diagnostics.
    """
    if isinstance(node, ast.Name):
        reference = state.names.get(node.id)
        return reference.shape if isinstance(reference, _Reference) else None
    if isinstance(node, ast.Attribute) and node.attr != 'value':
        base = _peek_shape(state, node.value)
        if isinstance(base, NamespaceShape):
            try:
                return base.select(node.attr)
            except KeyError:
                return None
        return None
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        base = _peek_shape(state, node.value)
        if isinstance(base, NamespaceShape):
            try:
                return base.select(node.slice.value)
            except KeyError:
                return None
        return None
    return None


def _is_inline_binding(state: _LoweringState, value: ast.expr) -> bool:
    """Return whether a loop-fresh name binds a value computed inline.

    Inline expressions evaluate inside the iteration's child process and surface
    as stored nodes on its nested outputs, so a fresh temporary never dangles as
    an orphan scalar. Task calls and plain aliases instead need an enclosing
    binding: calls record new work against existing state, and aliases only
    re-key a wire the region must receive as an input. Index, slice, and `.value`
    selections compute inline only off scalar collections, so a namespace target
    still counts as an alias here.
    """
    if isinstance(value, ast.Call):
        return (
            _is_lower_call(value)
            or _is_startswith_call(value)
            or _is_len_call(value)
            or _is_abs_call(value)
            or _is_sum_call(value)
            or _is_bytes_call(value)
        )
    if isinstance(value, ast.Attribute):
        if value.attr != 'value':
            return False
        return not isinstance(_peek_shape(state, value.value), NamespaceShape)
    if isinstance(value, ast.Subscript):
        return not isinstance(_peek_shape(state, value.value), NamespaceShape)
    found, _ = _scalar_literal_value(value)
    return (
        found
        or _is_arithmetic(value)
        or _is_bool_expr(value)
        or _is_ifexp(value)
        or _is_dictcomp(value)
        or _is_comprehension(value)
        or _is_fstring(value)
    )


def _scope_bindings(body: list[ast.stmt]) -> dict[str, list[ast.expr]]:
    """Map each name a loop scope binds to its bound values, without entering nested loops.

    Branch arms share their loop's scope, so they join it; nested loop bodies vet
    their own fresh names when they lower, so they stay out of the outer scope.
    """
    bindings: dict[str, list[ast.expr]] = {}

    def visit(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
                continue
            if isinstance(node, ast.With):
                visit(node.body)
            elif isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                bindings.setdefault(node.target.id, []).append(node.value)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bindings.setdefault(target.id, []).append(node.value)
                    elif isinstance(target, ast.Tuple):
                        for elt in target.elts:
                            if isinstance(elt, ast.Name):
                                bindings.setdefault(elt.id, []).append(node.value)

    visit(body)
    return bindings


def _lower_loop(
    state: _LoweringState, statement: ast.While, *, jump_flags: tuple[str | None, str | None] | None = None
) -> None:
    """Lower a while statement to a resumable loop control task."""
    body: list[ast.stmt] = list(statement.body)
    test: ast.expr = statement.test
    # Bind `:=` names once up front and refresh them every pass: the test always
    # runs, so every binding here is unconditional.
    test, walrus_refresh = _hoist_loop_test(state, test)
    if _find_loop_return(body, into_loops=False) is not None:
        found = _find_loop_return(body, into_loops=False)
        assert found is not None
        msg = (
            '`return` from a loop needs the loop at the top level to lead directly to one final `return` of a name; '
            + 'bind a result and return after the loop instead'
        )
        _reject(state, node=found, reason=msg)
    brk: str | None
    cont: str | None
    if jump_flags is None:
        body, brk, cont = _rewrite_loop_jumps(state, body)
    else:
        brk, cont = jump_flags
    if brk is not None:
        assert cont is not None
        # The `continue` flag resets at the end of every pass, after all guarded code;
        # the test wrapper below re-checks `break` before re-testing the condition, so a
        # break exits without re-running a task-call test either.
        body.append(_store_flag(cont, False, statement))
        not_brk = ast.UnaryOp(op=ast.Not(), operand=ast.Name(id=brk, ctx=ast.Load()))
        test = ast.BoolOp(op=ast.And(), values=[not_brk, test])
        ast.copy_location(test, statement)
        ast.fix_missing_locations(test)
    # The per-iteration update re-tests the wrapped condition, so a break keeps
    # clearing the check on every pass; without jumps this is the original test.
    # Walrus refreshes run first so the re-test reads the new values.
    body.extend(walrus_refresh)
    test_source = test
    if isinstance(test, ast.Call):
        test = _bind_call_condition(state, test=test)
        update = ast.Assign(targets=[ast.Name(id=test.id, ctx=ast.Store())], value=copy.deepcopy(test_source))
        ast.copy_location(update, statement.test)
        ast.copy_location(update.targets[0], statement.test)
        body.append(update)
    elif _is_computed_bool(test):
        test = _bind_bool_condition(state, test=test)
        update = ast.Assign(targets=[ast.Name(id=test.id, ctx=ast.Store())], value=copy.deepcopy(test_source))
        ast.copy_location(update, statement.test)
        ast.copy_location(update.targets[0], statement.test)
        body.append(update)
    elif _is_ifexp(test):
        assert isinstance(test, ast.IfExp)
        cond = _fresh_wire(state, 'condition')
        state.names[cond] = _lower_ifexp(state, test)
        try:
            _bool_kind(state, test, state.names[cond].shape)
        except GraphLanguageError:
            msg = 'loop tests decide between two sides, so they must be true or false.'
            _reject(state, node=test, reason=msg)
        test = ast.Name(id=cond, ctx=ast.Load())
        update = ast.Assign(targets=[ast.Name(id=test.id, ctx=ast.Store())], value=copy.deepcopy(test_source))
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
    # their own state, so both join it; every name still starts from an enclosing binding,
    # except a fresh temporary computed inline: it evaluates inside the iteration's child
    # process and surfaces as a stored node on its nested outputs, so the first iteration
    # already binds it before any read, in textual order.
    assigned = _body_state_names(body)
    bindings = _scope_bindings(body)
    for name in assigned:
        if name in state.names:
            child.inputs.setdefault(name, [])
            child.input_shapes[name] = state.names[name].shape
            child.names[name] = _Reference(None, port=name, shape=state.names[name].shape)
            continue
        if bindings.get(name) and all(_is_inline_binding(state, value) for value in bindings[name]):
            continue
        if name not in bindings:
            # Bound only inside a nested loop, which vets its own fresh names when it lowers.
            continue
        msg = (
            'loop state comes from enclosing names, so unknown names have nothing to start from; '
            + f'set {name!r} before the loop instead'
        )
        _reject(state, node=statement, reason=msg)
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
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _lower_for(child, node)
            continue
        if isinstance(node, ast.With):
            _lower_dataflow(child, node, rebind=True)
            continue
        if isinstance(node, ast.AugAssign):
            _lower_augassign(child, node, rebind=True)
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


def _is_range_call(node: ast.expr) -> bool:
    """Return whether a value node calls the `range()` builtin; arity is checked when lowering."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'range'


def _for_element_shape(state: _LoweringState, node: ast.AST, reference: _Reference) -> LeafShape:
    """Return the member contract of a for-loop source: a `list` graph input or an earlier map."""
    if reference.task is not None:
        for task in state.tasks:
            if (
                isinstance(task, ExpressionTask)
                and task.name == reference.task
                and isinstance(task.expression, ListComprehension)
            ):
                return LeafShape(types=(task.expression.kind,))
        msg = (
            'for loops iterate a `list` graph input or an earlier comprehension; '
            + 'pass any other collection through a task instead'
        )
        _reject(state, node=node, reason=msg)
    assert isinstance(reference, _Reference)
    return _list_element_shape(state, node, reference.shape)


def _for_condition(*, index: str, condition: str, source: ast.expr, location: ast.AST) -> ast.Assign:
    """Build one `condition = index < len(source)` rebinding for a for-loop condition."""
    length = ast.Call(func=ast.Name(id='len', ctx=ast.Load()), args=[copy.deepcopy(source)], keywords=[])
    test = ast.Compare(left=ast.Name(id=index, ctx=ast.Load()), ops=[ast.Lt()], comparators=[length])
    binding = ast.Assign(targets=[ast.Name(id=condition, ctx=ast.Store())], value=test)
    ast.copy_location(length, location)
    ast.copy_location(test, location)
    ast.copy_location(binding, location)
    ast.fix_missing_locations(binding)
    return binding


def _lower_for(state: _LoweringState, statement: ast.For | ast.AsyncFor) -> None:
    """Lower a for statement to a resumable index loop over a typed list.

    The loop carries an integer position and re-tests `index < len(values)` every
    pass, so the length is known only at runtime, just like the iteration count of
    `while`. The position, the condition, and the carried state checkpoint through
    the loop control task; no eager copy of the collection ever materializes. An
    empty collection fails the first test, so the body never runs and the carried
    state keeps its values from before the loop, as in Python.
    """
    if isinstance(statement, ast.AsyncFor):
        msg = (
            'tasks run to completion without waiting, so only synchronous `for` runs inline; '
            + 'write out one call per value instead'
        )
        _reject(state, node=statement, reason=msg)
    assert isinstance(statement, ast.For)
    if statement.orelse:
        msg = 'a `for` runs its body once per item with no other exit; ' + 'for loops take no else'
        _reject(state, node=statement, reason=msg)
    if not isinstance(statement.target, ast.Name):
        msg = (
            'each pass binds the item to one name, so unpacking would hide which is which; '
            + 'for loops bind one item name; unpack or match elements in a task instead'
        )
        _reject(state, node=statement, reason=msg)
    target: str = statement.target.id
    # The collection evaluates once up front, so `:=` there binds unconditionally.
    statement.iter = _hoist_walrus(state, statement.iter)
    if _is_range_call(statement.iter):
        _lower_for_range(state, statement)
        return
    if isinstance(statement.iter, ast.Call):
        msg = (
            'calls hide a call site, so the loop cannot see the collection it would run over; '
            + 'for loops iterate a `list` wire by name or `range(...)`; pass the collection by name instead'
        )
        _reject(state, node=statement.iter, reason=msg)
    source = _lower_value(state, statement.iter)
    if not isinstance(source, _Reference):
        msg = 'for loops iterate a `list` wire by name or `range(...)`; pass the collection by name instead'
        _reject(state, node=statement.iter, reason=msg)
    assert isinstance(source, _Reference)
    _for_element_shape(state, statement.iter, source)
    base = _names_base(statement.iter)
    if base is not None and target == base:
        msg = (
            'the item needs its own name, or the first pass would overwrite the collection it reads; '
            + 'bind the item to a new name instead'
        )
        _reject(state, node=statement.target, reason=msg)
    if base is not None and base in _body_state_names(statement.body):
        msg = (
            'the loop reads its collection every pass, so rebinding it would change the run; '
            + 'the iterated collection stays fixed while the loop runs; rebind a copy instead'
        )
        _reject(state, node=statement, reason=msg)
    index = _fresh_wire(state, 'for_index')
    condition = _fresh_wire(state, 'for_condition')
    state.names[index] = _place_expression(state, expression=literal(0), captures={}, kind=int)
    user_body, brk, cont = _rewrite_loop_jumps(state, list(statement.body))
    first = _for_condition(index=index, condition=condition, source=statement.iter, location=statement)
    _lower_assignment(state, first)
    selected = ast.Subscript(
        value=copy.deepcopy(statement.iter), slice=ast.Name(id=index, ctx=ast.Load()), ctx=ast.Load()
    )
    item_binding = ast.Assign(targets=[ast.Name(id=target, ctx=ast.Store())], value=selected)
    advance = ast.Assign(
        targets=[ast.Name(id=index, ctx=ast.Store())],
        value=ast.BinOp(left=ast.Name(id=index, ctx=ast.Load()), op=ast.Add(), right=ast.Constant(value=1)),
    )
    refresh = _for_condition(index=index, condition=condition, source=statement.iter, location=statement)
    loop = ast.While(
        test=ast.Name(id=condition, ctx=ast.Load()),
        body=[item_binding, *user_body, advance, refresh],
        orelse=[],
    )
    ast.copy_location(loop, statement)
    ast.copy_location(loop.test, statement)
    ast.fix_missing_locations(loop)
    _lower_loop(state, loop, jump_flags=(brk, cont))


def _range_int_kind(state: _LoweringState, node: ast.AST, shape: Shape) -> None:
    """Require a present `int` contract for a `range()` bound, with a bound-specific diagnostic."""
    if not isinstance(shape, LeafShape):
        msg = 'range() bounds are integers; pass integer literals or `int` wires instead.'
        _reject(state, node=node, reason=msg)
    types = shape.types
    if not types or not shape.required or type(None) in types:
        msg = 'range() bounds are present integers; pass integer literals or `int` wires instead.'
        _reject(state, node=node, reason=msg)
    assert types is not None
    from aiida.orm import Int as _RangeInt

    for kind in types:
        if kind is not int and not (inspect.isclass(kind) and issubclass(kind, _RangeInt)):
            name = getattr(kind, '__name__', repr(kind))
            msg = f'range() bounds are integers, not `{name}`; pass integer literals or `int` wires instead.'
            _reject(state, node=node, reason=msg)


def _range_bound_ref(state: _LoweringState, node: ast.expr, *, role: str) -> _Reference:
    """Bind one `range()` bound to an `int` wire evaluated once before the loop."""
    if isinstance(node, ast.Constant):
        if type(node.value) is not int:
            name = type(node.value).__name__
            msg = f'range() {role} is an integer, not `{name}`; pass integer literals or `int` wires instead.'
            _reject(state, node=node, reason=msg)
        return _place_expression(state, expression=literal(node.value), captures={}, kind=int)
    if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
        reference = _lower_value(state, node)
        if not isinstance(reference, _Reference):
            msg = f'range() {role} is an integer; pass integer literals or `int` wires instead.'
            _reject(state, node=node, reason=msg)
        assert isinstance(reference, _Reference)
        _range_int_kind(state, node, reference.shape)
        return reference
    captures: dict[str, _Reference] = {}
    expression, kind = _lower_inline_expression(state, node, None, captures)
    if kind is not int:
        msg = f'range() {role} is an integer; pass integer literals or `int` wires instead.'
        _reject(state, node=node, reason=msg)
    return _place_expression(state, expression=expression, captures=captures, kind=int)


def _range_condition(*, index: str, condition: str, stop: str, step: str, location: ast.AST) -> ast.Assign:
    """Build one range condition rebinding, failing fast on a zero step.

    The position advances while `(step > 0 and index < stop) or (step < 0 and index > stop)`.
    A zero step satisfies neither arm, so the trailing `1 // step == 2` guard runs and
    fails the graph with a division-by-zero error, like `range()` raising `ValueError`.
    The guard can never hold for a nonzero integer step, so it never ends the loop itself.
    """

    def load(name: str) -> ast.Name:
        node = ast.Name(id=name, ctx=ast.Load())
        ast.copy_location(node, location)
        return node

    def number(value: int) -> ast.Constant:
        node = ast.Constant(value=value)
        ast.copy_location(node, location)
        return node

    rising = ast.BoolOp(
        op=ast.And(),
        values=[
            ast.Compare(left=load(step), ops=[ast.Gt()], comparators=[number(0)]),
            ast.Compare(left=load(index), ops=[ast.Lt()], comparators=[load(stop)]),
        ],
    )
    falling = ast.BoolOp(
        op=ast.And(),
        values=[
            ast.Compare(left=load(step), ops=[ast.Lt()], comparators=[number(0)]),
            ast.Compare(left=load(index), ops=[ast.Gt()], comparators=[load(stop)]),
        ],
    )
    guard = ast.Compare(
        left=ast.BinOp(left=number(1), op=ast.FloorDiv(), right=load(step)),
        ops=[ast.Eq()],
        comparators=[number(2)],
    )
    test = ast.BoolOp(op=ast.Or(), values=[rising, falling, guard])
    binding = ast.Assign(targets=[ast.Name(id=condition, ctx=ast.Store())], value=test)
    ast.copy_location(binding, location)
    ast.fix_missing_locations(binding)
    return binding


def _range_advance(*, index: str, step: str, location: ast.AST) -> ast.Assign:
    """Build one `index = index + step` rebinding for a range loop."""
    left = ast.Name(id=index, ctx=ast.Load())
    right = ast.Name(id=step, ctx=ast.Load())
    target = ast.Name(id=index, ctx=ast.Store())
    binding = ast.Assign(targets=[target], value=ast.BinOp(left=left, op=ast.Add(), right=right))
    ast.copy_location(binding, location)
    ast.fix_missing_locations(binding)
    return binding


def _lower_for_range(state: _LoweringState, statement: ast.For) -> None:
    """Lower a `for` over `range(...)` to a resumable integer loop without materializing items.

    The bounds are integer literals, `int` wires, or inline integer expressions, evaluated
    once before the loop; the position, the step, and the carried state checkpoint through
    the loop control task. A `range` object never becomes a graph port: only its integer
    bounds travel as loop state. Negative bounds and steps follow Python semantics, and a
    zero step fails the graph instead of looping forever.
    """
    call = statement.iter
    assert isinstance(call, ast.Call)
    if call.keywords or len(call.args) not in (1, 2, 3):
        msg = (
            'range() takes one to three positional integer bounds, like `range(stop)`, '
            + '`range(start, stop)`, or `range(start, stop, step); pass the bounds by position instead'
        )
        _reject(state, node=call, reason=msg)
    assert isinstance(statement.target, ast.Name)
    target = statement.target.id
    if target in state.names:
        msg = (
            'the range position counts from the start bound, so it would overwrite the wire it shadows; '
            + 'bind the range position to a new name instead'
        )
        _reject(state, node=statement.target, reason=msg)
    start_node: ast.expr
    stop_node: ast.expr
    step_node: ast.expr
    if len(call.args) == 1:
        start_node, stop_node, step_node = ast.Constant(value=0), call.args[0], ast.Constant(value=1)
    elif len(call.args) == 2:
        start_node, stop_node, step_node = call.args[0], call.args[1], ast.Constant(value=1)
    else:
        start_node, stop_node, step_node = call.args
    try:
        literal_step = ast.literal_eval(step_node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        literal_step = None
    if type(literal_step) is int and literal_step == 0:
        msg = 'range() step must not be zero; pass a nonzero step instead.'
        _reject(state, node=step_node, reason=msg)
    start = _range_bound_ref(state, start_node, role='start')
    stop = _range_bound_ref(state, stop_node, role='stop')
    step = _range_bound_ref(state, step_node, role='step')
    stop_name = _fresh_wire(state, 'range_stop')
    step_name = _fresh_wire(state, 'range_step')
    state.names[stop_name] = stop
    state.names[step_name] = step
    for role, bound in (('start', start_node), ('stop', stop_node), ('step', step_node)):
        base = _names_base(bound)
        if base is not None and base in _body_state_names(statement.body):
            msg = (
                'the loop reads its range bounds every pass, so rebinding one would change the run; '
                + f'range() {role} stays fixed while the loop runs; rebind a copy instead'
            )
            _reject(state, node=statement, reason=msg)
    if target in _scope_bindings(statement.body):
        msg = (
            'the range position advances itself each pass, so the body must not rebind it; '
            + 'bind progress to a new name instead'
        )
        _reject(state, node=statement.target, reason=msg)
    index = target
    condition = _fresh_wire(state, 'range_condition')
    state.names[index] = start
    user_body, brk, cont = _rewrite_loop_jumps(state, list(statement.body))
    first = _range_condition(index=index, condition=condition, stop=stop_name, step=step_name, location=statement)
    _lower_assignment(state, first)
    advance = _range_advance(index=index, step=step_name, location=statement)
    refresh = _range_condition(index=index, condition=condition, stop=stop_name, step=step_name, location=statement)
    loop = ast.While(
        test=ast.Name(id=condition, ctx=ast.Load()),
        body=[*user_body, advance, refresh],
        orelse=[],
    )
    ast.copy_location(loop, statement)
    ast.copy_location(loop.test, statement)
    ast.fix_missing_locations(loop)
    _lower_loop(state, loop, jump_flags=(brk, cont))


def _store_flag(name: str, value: bool, location: ast.AST) -> ast.Assign:
    """Build one loop-flag rebinding for a rewritten jump."""
    binding = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=ast.Constant(value=value))
    ast.copy_location(binding, location)
    ast.fix_missing_locations(binding)
    return binding


def _guard_stmt(
    statement: ast.stmt, *, brk: str, cont: str, armed_brk: bool, armed_cont: bool, location: ast.AST
) -> ast.If:
    """Guard one statement after a jump, skipping it once the flag is set."""

    def load(name: str) -> ast.expr:
        flag = ast.Name(id=name, ctx=ast.Load())
        return ast.UnaryOp(op=ast.Not(), operand=flag)

    parts = [load(brk)] if armed_brk else []
    parts += [load(cont)] if armed_cont else []
    assert parts
    test: ast.expr = parts[0] if len(parts) == 1 else ast.BoolOp(op=ast.And(), values=parts)
    guard = ast.If(test=test, body=[statement], orelse=[])
    ast.copy_location(guard, location)
    ast.fix_missing_locations(guard)
    return guard


def _block_may_jump(body: list[ast.stmt]) -> bool:
    """Return whether a loop-level block holds a jump to its nearest loop.

    Nested loops vet their own jumps when they lower, so they stay out of this scope;
    branch arms share it, so they join the walk.
    """
    for node in body:
        if isinstance(node, (ast.Break, ast.Continue)):
            return True
        if isinstance(node, ast.With) and _block_may_jump(node.body):
            return True
        if isinstance(node, ast.If) and (_block_may_jump(node.body) or _block_may_jump(node.orelse)):
            return True
    return False


def _is_flag_set(statements: list[ast.stmt], brk: str, cont: str) -> str | None:
    """Return the loop flag a rewritten arm sets alone, or `None` for other shapes."""
    if len(statements) != 1:
        return None
    (only,) = statements
    if (
        isinstance(only, ast.Assign)
        and len(only.targets) == 1
        and isinstance(only.targets[0], ast.Name)
        and only.targets[0].id in (brk, cont)
        and isinstance(only.value, ast.Constant)
        and only.value.value is True
    ):
        return only.targets[0].id
    return None


def _xform_block(
    state: _LoweringState, statements: list[ast.stmt], *, brk: str, cont: str
) -> tuple[list[ast.stmt], bool, bool]:
    """Rewrite one loop-level block, replacing jumps with flag sets.

    Statements after a jump run only when the flag is still clear; a jump inside a
    branch arm arms the flag for the statements after the whole `if`. Returns the
    rewritten block and whether it may set each flag.
    """
    out: list[ast.stmt] = []
    armed_brk = armed_cont = False
    may_brk = may_cont = False
    for statement in statements:
        if isinstance(statement, (ast.Break, ast.Continue)):
            flag = brk if isinstance(statement, ast.Break) else cont
            out.append(_store_flag(flag, True, statement))
            if flag == brk:
                armed_brk = may_brk = True
            else:
                armed_cont = may_cont = True
            continue
        produced: list[ast.stmt] = [statement]
        stmt_brk = stmt_cont = False
        if isinstance(statement, ast.If):
            produced, stmt_brk, stmt_cont = _xform_if(state, statement, brk=brk, cont=cont)
            if armed_brk or armed_cont:
                produced = [
                    _guard_stmt(item, brk=brk, cont=cont, armed_brk=armed_brk, armed_cont=armed_cont, location=item)
                    for item in produced
                ]
        elif isinstance(statement, ast.With):
            rewritten_body, stmt_brk, stmt_cont = _xform_block(state, statement.body, brk=brk, cont=cont)
            rebuilt = ast.With(items=statement.items, body=rewritten_body)
            ast.copy_location(rebuilt, statement)
            ast.fix_missing_locations(rebuilt)
            produced = [rebuilt]
            if armed_brk or armed_cont:
                produced = [
                    _guard_stmt(item, brk=brk, cont=cont, armed_brk=armed_brk, armed_cont=armed_cont, location=item)
                    for item in produced
                ]
        elif armed_brk or armed_cont:
            produced = [
                _guard_stmt(
                    statement, brk=brk, cont=cont, armed_brk=armed_brk, armed_cont=armed_cont, location=statement
                )
            ]
        out.extend(produced)
        if stmt_brk:
            armed_brk = may_brk = True
        if stmt_cont:
            armed_cont = may_cont = True
    return out, may_brk, may_cont


def _xform_if(state: _LoweringState, statement: ast.If, *, brk: str, cont: str) -> tuple[list[ast.stmt], bool, bool]:
    """Rewrite one loop-level branch, hoisting a lone jump arm out as guarded siblings.

    `if done: break` with work in the `else` becomes the flag set plus the work
    guarded by the still-clear flag; a lone jump in the `else` instead asks the
    author to test the exit first. Returns the replacement statements and whether
    they may set each flag.
    """
    body, body_brk, body_cont = _xform_block(state, statement.body, brk=brk, cont=cont)
    orelse, else_brk, else_cont = _xform_block(state, statement.orelse, brk=brk, cont=cont)
    taken = _is_flag_set(body, brk, cont)
    skipped = _is_flag_set(orelse, brk, cont)
    if taken is not None and skipped is not None:
        if taken != skipped:
            msg = (
                'an `if` cannot break on one side and continue on the other, so the loop keeps one exit test; '
                + 'collect the exits before the `if` instead'
            )
            _reject(state, node=statement, reason=msg)
        # Both arms set the same flag, so the branch agrees like any other.
    elif taken is not None and statement.orelse:
        head = ast.If(test=statement.test, body=body, orelse=[])
        ast.copy_location(head, statement)
        ast.fix_missing_locations(head)
        guarded = [
            _guard_stmt(item, brk=brk, cont=cont, armed_brk=taken == brk, armed_cont=taken == cont, location=item)
            for item in orelse
        ]
        return [head, *guarded], True, body_cont or else_cont
    elif skipped is not None:
        msg = (
            'only the taken arm of an `if` can break or continue, so the loop keeps one exit test; '
            + 'test the exit first instead, like `if done: break`, with the work after the `if`'
        )
        _reject(state, node=statement, reason=msg)
    kept = ast.If(test=statement.test, body=body, orelse=orelse)
    ast.copy_location(kept, statement)
    ast.fix_missing_locations(kept)
    return [kept], body_brk or else_brk, body_cont or else_cont


def _rewrite_loop_jumps(state: _LoweringState, body: list[ast.stmt]) -> tuple[list[ast.stmt], str | None, str | None]:
    """Rewrite `break`/`continue` at one loop level to flag sets with guarded siblings.

    The flags start clear before the loop and checkpoint as ordinary boolean loop
    state; the caller wraps the loop test with `not break` and resets `continue`
    at the end of each pass. Returns the rewritten body and the flag names, or the
    body unchanged with no flags when it holds no jump to this loop.
    """
    if not _block_may_jump(body):
        return body, None, None
    brk = _fresh_wire(state, 'loop_break')
    cont = _fresh_wire(state, 'loop_continue')
    state.names[brk] = _place_expression(state, expression=literal(False), captures={}, kind=bool)
    state.names[cont] = _place_expression(state, expression=literal(False), captures={}, kind=bool)
    rewritten, _, _ = _xform_block(state, body, brk=brk, cont=cont)
    return rewritten, brk, cont


def _holds_branch_return(arm: list[ast.stmt]) -> bool:
    """Return whether a branch arm holds a `return` outside any nested loop."""
    for node in arm:
        if isinstance(node, ast.Return):
            return True
        if isinstance(node, ast.If) and (_holds_branch_return(node.body) or _holds_branch_return(node.orelse)):
            return True
    return False


def _find_loop_return(statements: list[ast.stmt], *, into_loops: bool = True) -> ast.Return | None:
    """Return the first `return` nested in a loop body, or `None`.

    Nested function bodies keep their own returns. Without `into_loops`, nested loops
    stay out too, since each reports its own location when it lowers.
    """
    for statement in statements:
        if isinstance(statement, ast.Return):
            return statement
        if isinstance(statement, ast.If):
            found = _find_loop_return(statement.body, into_loops=into_loops) or _find_loop_return(
                statement.orelse, into_loops=into_loops
            )
            if found is not None:
                return found
        elif into_loops and isinstance(statement, (ast.While, ast.For, ast.AsyncFor)):
            found = _find_loop_return(statement.body, into_loops=into_loops)
            if found is not None:
                return found
    return None


def _arm_exit(arm: list[ast.stmt]) -> t.Literal['return', 'flow', 'unsupported']:
    """Classify how a branch arm ends: by returning, by flowing on, or neither cleanly.

    Loops stay opaque here: a return inside one reports the loop gap when the loop
    lowers, instead of shaping the arm around it.
    """
    if not arm:
        return 'flow'
    if len(arm) == 1 and isinstance(arm[0], ast.Return):
        return 'return'
    if len(arm) == 1 and isinstance(arm[0], ast.If):
        taken = _arm_exit(arm[0].body)
        skipped = _arm_exit(arm[0].orelse)
        if taken == 'unsupported' or skipped == 'unsupported':
            return 'unsupported'
        if taken == 'return' and skipped == 'return':
            return 'return'
        if taken == 'flow' and skipped == 'flow':
            return 'flow'
        return 'unsupported'
    for node in arm:
        if isinstance(node, ast.Return):
            return 'unsupported'
        if isinstance(node, ast.If) and (_holds_branch_return(node.body) or _holds_branch_return(node.orelse)):
            return 'unsupported'
    return 'flow'


def _bind_arm_returns(state: _LoweringState, arm: list[ast.stmt], ret: str) -> list[ast.stmt]:
    """Rewrite an exiting arm to bind the shared return wire instead."""
    assert len(arm) == 1
    (only,) = arm
    if isinstance(only, ast.Return):
        if only.value is None:
            msg = (
                'graphs only pass along existing nodes, so a bare return with no value names nothing; '
                + 'return must use task outputs, graph inputs, or mappings of them'
            )
            _reject(state, node=only, reason=msg)
        assert only.value is not None
        if isinstance(only.value, ast.Dict):
            msg = (
                'an early `return` names one value per arm, so a mapping would hide which is which; '
                + 'bind the fields first and return the mapping once at the end instead'
            )
            _reject(state, node=only.value, reason=msg)
        binding = ast.Assign(targets=[ast.Name(id=ret, ctx=ast.Store())], value=only.value)
        ast.copy_location(binding, only)
        ast.fix_missing_locations(binding)
        return [binding]
    assert isinstance(only, ast.If)
    taken = _bind_arm_returns(state, only.body, ret)
    orelse = _bind_arm_returns(state, only.orelse, ret)
    nested = ast.If(test=only.test, body=taken, orelse=orelse)
    ast.copy_location(nested, only)
    ast.fix_missing_locations(nested)
    return [nested]


def _loop_return_value(state: _LoweringState, node: ast.Return) -> ast.expr:
    """Return one loop-`return` value, rejecting bare and mapping returns like branch arms."""
    if node.value is None:
        msg = (
            'graphs only pass along existing nodes, so a bare return with no value names nothing; '
            + 'return must use task outputs, graph inputs, or mappings of them'
        )
        _reject(state, node=node, reason=msg)
    assert node.value is not None
    if isinstance(node.value, ast.Dict):
        msg = (
            'a loop `return` names one value per exit, so a mapping would hide which is which; '
            + 'bind the fields first and return the mapping once at the end instead'
        )
        _reject(state, node=node.value, reason=msg)
    return node.value


def _loop_needs_test_bind(test: ast.expr) -> bool:
    """Return whether a loop-return test would place work each time it lowers."""
    return isinstance(test, ast.Call) or _is_computed_bool(test) or _is_ifexp(test)


def _loop_return_bind(ret: str, value: ast.expr) -> ast.Assign:
    """Build one `ret = value` binding for a loop-return exit."""
    binding = ast.Assign(targets=[ast.Name(id=ret, ctx=ast.Store())], value=value)
    ast.copy_location(binding, value)
    ast.copy_location(binding.targets[0], value)
    ast.fix_missing_locations(binding)
    return binding


def _loop_return_probe(test: ast.expr, testbind: str) -> tuple[ast.expr, ast.Assign | None]:
    """Return a repeatable probe for a loop-return test, plus its one-time binding if needed.

    Plain wires and branch-kind tests lower without placing work, so every guard
    may read them directly. Anything else binds once up front, and the guards
    share the bound wire instead of running the test three times.
    """
    if not _loop_needs_test_bind(test):
        return test, None
    binding = _loop_return_bind(testbind, test)
    probe = ast.Name(id=testbind, ctx=ast.Load())
    ast.copy_location(probe, test)
    return probe, binding


def _loop_return_exit(
    state: _LoweringState, anchor: ast.AST, value: ast.expr, ret: str, returned: str, test: ast.expr | None
) -> list[ast.stmt]:
    """Build the statements exiting a loop with `value`: bind it, flag it, and break.

    A direct `return` exits unconditionally; an `if` arm exits under copies of its
    test, leaving later siblings to the break flag like any other jump.
    """
    bind = _loop_return_bind(ret, value)
    flag = _loop_return_bind(returned, ast.Constant(value=True))
    done = ast.Break()
    for node in (bind, flag, done):
        ast.copy_location(node, anchor)
        ast.fix_missing_locations(node)
    if test is None:
        return [bind, flag, done]
    exits: list[ast.stmt] = []
    for template in (bind, flag, done):
        guarded = ast.If(test=copy.deepcopy(test), body=[template], orelse=[])
        ast.copy_location(guarded, anchor)
        ast.copy_location(guarded.test, test)
        ast.fix_missing_locations(guarded)
        exits.append(guarded)
    return exits


def _desugar_loop_body_returns(
    state: _LoweringState, body: list[ast.stmt], ret: str, returned: str, testbind: str
) -> list[ast.stmt]:
    """Rewrite `return` sites in one loop body to bindings plus a break.

    A direct `return X` binds the return wire, sets the flag, and breaks. An `if`
    whose taken arm returns does the same under copies of its test, keeping any
    `else` work on the non-return path; an `if` returning on both sides binds each
    side before flagging and breaking unconditionally. A return in the `else` arm
    alone asks the author to test the exit first, and anything nested deeper keeps
    the loop-return rejection, mirroring the branch-arm rules. Tests that would
    place work bind once through `testbind` instead of running per guard.
    """
    out: list[ast.stmt] = []
    for statement in body:
        if isinstance(statement, ast.Return):
            value = _loop_return_value(state, statement)
            out.extend(_loop_return_exit(state, statement, value, ret, returned, test=None))
            continue
        if not isinstance(statement, ast.If):
            out.append(statement)
            continue
        taken = statement.body
        skipped = statement.orelse
        takes = len(taken) == 1 and isinstance(taken[0], ast.Return)
        skips = len(skipped) == 1 and isinstance(skipped[0], ast.Return)
        if skips and not takes:
            msg = (
                'only the taken arm of an `if` can return from a loop; '
                + 'test the exit first instead, like `if done: return ...`'
            )
            _reject(state, node=statement, reason=msg)
        if (_holds_branch_return(taken) and not takes) or (_holds_branch_return(skipped) and not skips):
            msg = (
                'a `return` in a loop must sit directly in the body or in one `if` arm of the body; '
                + 'flatten the test to the loop body instead'
            )
            _reject(state, node=statement, reason=msg)
        if not takes:
            out.append(statement)
            continue
        assert isinstance(taken[0], ast.Return)
        first = _loop_return_value(state, taken[0])
        if skips:
            assert isinstance(skipped[0], ast.Return)
            second = _loop_return_value(state, skipped[0])
            pick = ast.If(
                test=statement.test,
                body=[_loop_return_bind(ret, first)],
                orelse=[_loop_return_bind(ret, second)],
            )
            ast.copy_location(pick, statement)
            ast.fix_missing_locations(pick)
            out.append(pick)
            flag = _loop_return_bind(returned, ast.Constant(value=True))
            done = ast.Break()
            for node in (flag, done):
                ast.copy_location(node, statement)
                ast.fix_missing_locations(node)
            out.extend([flag, done])
            continue
        probe, binding = _loop_return_probe(statement.test, testbind)
        if binding is not None:
            out.append(binding)
        guard = _loop_return_exit(state, statement, first, ret, returned, test=probe)
        if skipped:
            guard[0] = ast.If(test=probe, body=[_loop_return_bind(ret, first)], orelse=skipped)
            ast.copy_location(guard[0], statement)
            ast.fix_missing_locations(guard[0])
        out.extend(guard)
    return out


def _desugar_loop_return(state: _LoweringState, statements: list[ast.stmt], index: int) -> list[ast.stmt] | None:
    """Rewrite a top-level loop-with-returns plus its fallback return, or return `None`.

    `while`/`for` bodies holding `return` sites, followed by exactly one final
    `return` of a plain name, become a pre-bound return wire and flag, the loop
    with its exits rewritten to bindings plus `break`, and a post-loop branch
    selecting the early value or the fallback. Anything else around the loop —
    an `else`, trailing work, or a fallback that is not a plain name — keeps the
    loop-return rejection.
    """
    loop = statements[index]
    assert isinstance(loop, (ast.While, ast.For, ast.AsyncFor))
    if loop.orelse:
        return None
    trailer = statements[index + 1 :]
    if len(trailer) != 1 or not isinstance(trailer[0], ast.Return):
        return None
    fallback = trailer[0].value
    if not isinstance(fallback, ast.Name):
        msg = (
            'a `return` from a loop falls back to one wire, so the final `return` must be a plain name; '
            + 'bind the fallback to a name instead'
        )
        _reject(state, node=trailer[0], reason=msg)
    assert isinstance(fallback, ast.Name)
    taken = _assigned_names(statements)

    def fresh(base: str) -> str:
        name = base
        count = 2
        while name in taken:
            name = f'{base}_{count}'
            count += 1
        taken.add(name)
        return name

    ret = fresh('loop_return')
    returned = fresh('loop_returned')
    result = fresh('loop_result')
    testbind = fresh('loop_test')
    body = _desugar_loop_body_returns(state, list(loop.body), ret, returned, testbind)
    loop.body = body
    select = ast.If(
        test=ast.Name(id=returned, ctx=ast.Load()),
        body=[_loop_return_bind(result, ast.Name(id=ret, ctx=ast.Load()))],
        orelse=[_loop_return_bind(result, copy.deepcopy(fallback))],
    )
    ast.copy_location(select, loop)
    ast.copy_location(select.test, loop)
    ast.fix_missing_locations(select)
    pre_return = _loop_return_bind(ret, fallback)
    pre_flag = _loop_return_bind(returned, ast.Constant(value=False))
    ast.copy_location(pre_flag, loop)
    ast.fix_missing_locations(pre_flag)
    final = ast.Return(value=ast.Name(id=result, ctx=ast.Load()))
    ast.copy_location(final, trailer[0])
    ast.fix_missing_locations(final)
    return [pre_return, pre_flag, loop, select, final]


def _desugar_early_returns(state: _LoweringState, statements: list[ast.stmt], ret: str) -> list[ast.stmt]:
    """Rewrite top-level early returns to bindings, in branches and loops.

    An `if` whose taken arm returns (or every arm returns) binds the shared wire
    instead, and a single following `return` joins it as the other side; the caller
    appends the final `return` of the wire. A top-level `while` or `for` holding
    `return` sites, leading directly to one final `return` of a name, binds a
    return wire and flag, exits through `break`, and selects the early value or
    the fallback afterwards. Anything else around a return — code after it,
    longer trails, returns nested any deeper, or loops that do not lead straight
    to the final return — keeps its rejection, since branch arms hold one
    statement and loops exit through their condition.
    """
    out: list[ast.stmt] = []
    index = 0
    while index < len(statements):
        statement = statements[index]
        if isinstance(statement, ast.Return):
            if index != len(statements) - 1:
                msg = 'code after `return` never runs; end the graph there instead'
                _reject(state, node=statements[index + 1], reason=msg)
            out.append(statement)
            return out
        if not isinstance(statement, ast.If):
            if (
                isinstance(statement, (ast.While, ast.For, ast.AsyncFor))
                and _find_loop_return(statement.body, into_loops=False) is not None
            ):
                desugared = _desugar_loop_return(state, statements, index)
                if desugared is None:
                    found = _find_loop_return(statement.body, into_loops=False)
                    assert found is not None
                    msg = (
                        '`return` from a loop needs the loop to lead directly to one final `return` of a name; '
                        + 'bind a result and return after the loop instead'
                    )
                    _reject(state, node=found, reason=msg)
                out.extend(desugared)
                return out
            out.append(statement)
            index += 1
            continue
        taken_exit = _arm_exit(statement.body)
        skipped_exit = _arm_exit(statement.orelse)
        if taken_exit == 'flow' and skipped_exit == 'flow':
            out.append(statement)
            index += 1
            continue
        if 'unsupported' in (taken_exit, skipped_exit):
            msg = (
                'an early `return` must end its branch arm directly, with at most one `return` '
                + 'following the `if` for the other side; restructure the arms instead'
            )
            _reject(state, node=statement, reason=msg)
        trailer = statements[index + 1 :]
        if taken_exit == 'return' and skipped_exit == 'return':
            if trailer:
                msg = 'both sides return, so the code after the `if` never runs; end the graph there instead'
                _reject(state, node=trailer[0], reason=msg)
            out.append(
                ast.If(
                    test=statement.test,
                    body=_bind_arm_returns(state, statement.body, ret),
                    orelse=_bind_arm_returns(state, statement.orelse, ret),
                )
            )
            ast.copy_location(out[-1], statement)
            ast.fix_missing_locations(out[-1])
            final = ast.Return(value=ast.Name(id=ret, ctx=ast.Load()))
            ast.copy_location(final, statement)
            out.append(final)
            return out
        if taken_exit == 'flow':
            msg = (
                'only the taken arm of an `if` can return early; '
                + 'test the exit first instead, like `if done: return ...`, with one `return` after the `if`'
            )
            _reject(state, node=statement, reason=msg)
        if statement.orelse:
            msg = (
                'an early `return` leaves one following `return` for the other side; '
                + 'move the rest into an `else` arm that returns too'
            )
            _reject(state, node=statement, reason=msg)
        if not trailer:
            msg = 'an early `return` still needs the other side to return; end the graph with a return instead'
            _reject(state, node=statement, reason=msg)
        if len(trailer) != 1 or not isinstance(trailer[0], ast.Return):
            msg = (
                'an early `return` leaves one following `return` for the other side; '
                + 'move the rest into an `else` arm that returns too'
            )
            _reject(state, node=trailer[0] if trailer else statement, reason=msg)
        assert isinstance(trailer[0], ast.Return)
        (following,) = trailer
        assert isinstance(following, ast.Return)
        if following.value is None or isinstance(following.value, ast.Dict):
            msg = (
                'graphs only pass along existing nodes, so a bare return with no value names nothing; '
                + 'return must use task outputs, graph inputs, or mappings of them'
            )
            _reject(state, node=following, reason=msg)
        assert not isinstance(following.value, ast.Dict)
        other = ast.Assign(targets=[ast.Name(id=ret, ctx=ast.Store())], value=following.value)
        ast.copy_location(other, following)
        ast.fix_missing_locations(other)
        branch = ast.If(test=statement.test, body=_bind_arm_returns(state, statement.body, ret), orelse=[other])
        ast.copy_location(branch, statement)
        ast.fix_missing_locations(branch)
        out.append(branch)
        final = ast.Return(value=ast.Name(id=ret, ctx=ast.Load()))
        ast.copy_location(final, statement)
        out.append(final)
        return out
    return out


def _walk_region(statements: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield every node of each region statement, in order."""
    for stmt in statements:
        yield from ast.walk(stmt)


def _assigned_names(statements: list[ast.stmt]) -> set[str]:
    """Return the plain names a region body binds, at any nesting depth."""
    return {
        node.id for node in _walk_region(statements) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }


def _is_par_map_call(state: _LoweringState, node: ast.Call) -> bool:
    """Return whether a region call targets the `par_map` authoring operation, without rejecting."""
    from aiida.engine.processes.graphs.par_map import par_map as _par_map

    try:
        if isinstance(node.func, ast.Attribute):
            if _split_dotted(node) is None:
                return False
            target, _ = _resolve_dotted(state, expression=node)
            return target is _par_map
        if isinstance(node.func, ast.Name):
            return state.definition.function.__globals__.get(node.func.id) is _par_map
    except GraphLanguageError:
        return False
    return False


def _par_map_callable_expr(node: ast.Call) -> ast.expr | None:
    """Return the mapped callable expression of a `par_map` call, without validating the collection."""
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg == 'func':
            return keyword.value
    return None


def _callee_ids(state: _LoweringState, statements: list[ast.stmt], enclosing: Mapping[str, _Reference]) -> set[int]:
    """Return the identities of called expressions, unshadowed module bases, and mapped callables."""
    callees: set[int] = set()
    for node in _walk_region(statements):
        if not isinstance(node, ast.Call):
            continue
        callees.add(id(node.func))
        if _is_par_map_call(state, node):
            callable_expr = _par_map_callable_expr(node)
            if isinstance(callable_expr, ast.Name):
                callees.add(id(callable_expr))
            elif isinstance(callable_expr, ast.Attribute):
                for inner in ast.walk(callable_expr):
                    if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load) and inner.id not in enclosing:
                        callees.add(id(inner))
        if _is_partial_call(state, node):
            # Only the bound target resolves as a declaration; fixed values are
            # ordinary wires and stay readable as region inputs.
            _add_partial_target_callees(state, node, enclosing, callees)
        else:
            core, _, _ = _peel_modifiers(state, node)
            if core is not node and isinstance(core.func, ast.Call) and _is_partial_call(state, core.func):
                _add_partial_target_callees(state, core.func, enclosing, callees)
        # Dotted calls read through a module, not a wire; a base shadowing an
        # enclosing wire stays a read so the call rejects the ambiguity.
        func: ast.expr = node.func
        while isinstance(func, ast.Attribute):
            func = func.value
        if isinstance(func, ast.Name) and func.id not in enclosing:
            callees.add(id(func))
    return callees


def _add_partial_target_callees(
    state: _LoweringState, binding_call: ast.Call, enclosing: Mapping[str, _Reference], callees: set[int]
) -> None:
    """Mark only the declaration names behind a partial binding as callees.

    Fixed values stay readable as region inputs, so only the ultimate target
    chain counts; nested partial targets recurse without their fixed keywords.
    """
    target = _partial_target_expr(binding_call)
    if target is None:
        return
    if isinstance(target, ast.Call) and _is_partial_call(state, target):
        _add_partial_target_callees(state, target, enclosing, callees)
        return
    for inner in ast.walk(target):
        if (
            isinstance(inner, ast.Name)
            and isinstance(inner.ctx, ast.Load)
            and inner.id not in enclosing
            and inner.id != 'partial'
        ):
            callees.add(id(inner))


def _member_test_skips(state: _LoweringState, statements: list[ast.stmt]) -> set[int]:
    """Return the identities of names in a member-test position.

    A compared enum member resolves when the graph is built and never
    travels as a region input, so collection skips it; the wire side
    still collects as usual. An unknown compared name skips too, so the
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
    for node in _walk_region(statements):
        if isinstance(node, (ast.ListComp, ast.DictComp)):
            msg = (
                'comprehensions run in straight-line code; '
                + 'define the map before the branch or loop and use its name inside instead'
            )
            _reject(state, node=node, reason=msg)
    assigned = _assigned_names(statements)
    callees = _callee_ids(state, statements, state.names)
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
        child.inputs[name] = []
        shape = state.names[name].shape
        child.input_shapes[name] = shape
        child.names[name] = _Reference(None, port=name, shape=shape)
    for name in sorted(assigned):
        if name in state.names:
            child.inputs.setdefault(name, [])
            child.input_shapes[name] = state.names[name].shape
            child.names[name] = _Reference(None, port=name, shape=state.names[name].shape)
    for partial_name, binding in state.partials.items():
        if partial_name not in assigned:
            child.partials[partial_name] = _PartialBinding(
                target=binding.target,
                call_name=binding.call_name,
                fixed={
                    port: _rebase_fixed_value(state, child, f'partial_{partial_name}_{port}', captured)
                    for port, captured in binding.fixed.items()
                },
            )
    return child


def _route_region(
    state: _LoweringState, child: _LoweringState, instance: str, given: dict[str, _CapturedValue]
) -> None:
    """Route the enclosing values a nested region reads."""
    for name in child.inputs:
        if name in child.synthetic_fixed:
            _wire_fixed_value(state, instance, name, child.synthetic_fixed[name], given)
            continue
        base, _, sub = name.partition('.')
        if base not in state.names:
            continue
        value = state.names[base]
        if sub:
            value = _select_subpath(value, sub)
        _wire(state, instance=instance, port=name, value=value, given=given)


def _select_subpath(value: _Reference, sub: str) -> _Reference:
    """Carry a dotted read into a region, selecting each segment."""
    port = f'{value.port}.{sub}' if value.port else sub
    shape = value.shape
    for segment in sub.split('.'):
        # Dotted region inputs arrive through `_select_field`, so the base shape is a namespace.
        assert isinstance(shape, NamespaceShape)
        shape = shape.select(segment)
    return _Reference(value.task, port=port, shape=shape)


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
        tasks=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        inputs={name: tuple(targets) for name, targets in state.inputs.items()},
        outputs=endpoints,
        input_shape=NamespaceShape(fields=tuple(state.input_shapes.items())),
    )


def _invocation_receiver(node: ast.Call, method: str) -> ast.Call | None:
    """Return the invocation a postfix modifier applies to, or `None`.

    Only an attribute call directly on another call counts: module-qualified
    targets such as `tasks.add(...)` read through a name, not a call.
    """
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == method and isinstance(func.value, ast.Call):
        return func.value
    return None


def _alias_name(state: _LoweringState, alias_call: ast.Call) -> str:
    """Read a literal alias and validate it as a provenance link label."""
    candidate: ast.expr | None = alias_call.args[0] if len(alias_call.args) == 1 else None
    if (
        candidate is None
        or not isinstance(candidate, ast.Constant)
        or not isinstance(candidate.value, str)
        or not candidate.value
        or alias_call.keywords
    ):
        msg = "`.alias()` names the placement, so it takes one non-empty string; pass `.alias('name')` instead"
        _reject(state, node=alias_call, reason=msg)
    try:
        validate_link_label(candidate.value)
    except ValueError:
        msg = (
            'placement names become link labels, so they use alphanumerics and underscores; '
            + 'use alphanumerics and underscores without leading or trailing underscores instead'
        )
        _reject(state, node=alias_call, reason=msg)
    return candidate.value


def _peel_modifiers(state: _LoweringState, expression: ast.Call) -> tuple[ast.Call, str | None, bool]:
    """Split postfix `.alias()`/`.catch()` off an invocation, rejecting repeats."""
    explicit: str | None = None
    catch = False
    while True:
        aliased = _invocation_receiver(expression, 'alias')
        if aliased is not None:
            if explicit is not None:
                msg = 'one placement takes one name; ' + 'name it once instead'
                _reject(state, node=expression, reason=msg)
            explicit = _alias_name(state, expression)
            expression = aliased
            continue
        captured = _invocation_receiver(expression, 'catch')
        if captured is not None:
            if catch:
                msg = 'declared failures are captured once; ' + 'capture them once instead'
                _reject(state, node=expression, reason=msg)
            catch = True
            expression = captured
            continue
        return expression, explicit, catch


def _check_catch_target(state: _LoweringState, expression: ast.Call) -> None:
    """Require a `.catch()` use to capture a `Result` task with declared failures."""
    core, _, _ = _peel_modifiers(state, expression)
    binding = _partial_use_binding(state, core)
    if binding is not None:
        target = binding.target
    else:
        name = _call_target_name(state, expression=core)
        target = _registered_target(state, expression=core, name=name)
    if isinstance(target, GraphHandle):
        try:
            _, graph_codes = _result_contract(target._definition.hints.get('return'))
        except GraphTypeCheckError:
            graph_codes = {}
        if not graph_codes:
            msg = (
                'graphs handle their own failures, so `.catch()` takes a `Result` task; '
                + 'handle failures inside the graph instead'
            )
            _reject(state, node=expression, reason=msg)
    elif not target._task_spec.exit_codes:
        msg = 'only tasks declaring failures capture them; unpack without `.catch()` instead'
        _reject(state, node=expression, reason=msg)


def _captured_shape(value_shape: Shape) -> NamespaceShape:
    """Return the `value` and `error` arms capturing a declared subgraph failure."""
    from aiida.orm import EnumData

    return NamespaceShape(
        fields=(
            ('value', value_shape),
            ('error', LeafShape(types=(EnumData,), required=False)),
        )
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
        split = _split_dotted(expression)
        if split is not None and split[0] in state.partials:
            msg = (
                f'{split[0]!r} binds a `partial`, not a task output; '
                + 'call it with its remaining inputs and modify that call instead'
            )
            _reject(state, node=expression, reason=msg)
        return _dotted_name(state, expression=expression)
    if isinstance(expression.func, ast.Call):
        inner = expression.func
        for method in ('alias', 'catch'):
            receiver = _invocation_receiver(inner, method)
            fellow = inner.func.value if isinstance(inner.func, ast.Attribute) else None
            if receiver is not None or (
                isinstance(inner.func, ast.Attribute)
                and inner.func.attr == method
                and isinstance(inner.func.value, (ast.Name, ast.Attribute))
            ):
                if isinstance(fellow, ast.Name) and fellow.id in state.partials:
                    msg = (
                        f'{fellow.id!r} binds a `partial`, not a task output; '
                        + 'call it with its remaining inputs and modify that call instead'
                    )
                else:
                    msg = (
                        f'`.{method}()` follows the call, not the declaration; '
                        + "write `task(...).alias('name')` or `task(...).catch()` instead"
                    )
                _reject(state, node=expression, reason=msg)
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
    if isinstance(target, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle)) and parts[0] in (
        'alias',
        'catch',
    ):
        msg = (
            f'`.{parts[0]}()` follows the call, not the declaration; '
            + f'call it as `{base}(...).{parts[0]}(...)` instead'
        )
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


def _is_partial_call(state: _LoweringState, node: ast.Call) -> bool:
    """Return whether a call is the intrinsic bare ``partial(...)`` binding."""
    if not isinstance(node.func, ast.Name) or node.func.id != 'partial':
        return False
    return 'partial' not in state.names and 'partial' not in state.partials and 'partial' not in state.input_shapes


def _partial_target_expr(node: ast.Call) -> ast.expr | None:
    """Return the bound target of a ``partial(...)`` call, or ``None`` when absent."""
    if node.args:
        return node.args[0]
    return None


def _partial_target_shape(
    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle,
    state: _LoweringState,
) -> NamespaceShape:
    """Return the input contract a partial target binds against."""
    if isinstance(target, GraphHandle):
        return _lower_graph(target, stack=state.stack).input_shape
    return target._task_spec.input_shape


def _resolve_partial_target(
    state: _LoweringState, expression: ast.expr
) -> tuple[
    FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle,
    str,
    dict[str, _CapturedValue],
]:
    """Resolve a partial target to its ultimate declaration, carrying composed bindings."""
    if isinstance(expression, ast.Call) and _is_partial_call(state, expression):
        nested = _build_partial_binding(state, expression)
        return nested.target, nested.call_name, dict(nested.fixed)
    if isinstance(expression, ast.Name) and expression.id in state.partials:
        binding = state.partials[expression.id]
        return binding.target, binding.call_name, dict(binding.fixed)
    target, label = _resolve_partial_base(state, expression)
    if not isinstance(target, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle)):
        namespace = state.definition.function.__globals__
        if target is None and label in vars(builtins):
            msg = f'only registered declarations carry provenance; built-in {label!r}: wrap it in a task instead'
        elif target is None and label not in namespace:
            msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
        else:
            msg = (
                'only registered declarations carry port contracts; '
                + f'unregistered call {label!r}; add `@task` or `@graph`'
            )
        _reject(state, node=expression, reason=msg)
    return target, label.rsplit('.', 1)[-1], {}


def _resolve_partial_base(state: _LoweringState, expression: ast.expr) -> tuple[t.Any, str]:
    """Resolve a partial target written as a plain or module-qualified name."""
    namespace = state.definition.function.__globals__
    if isinstance(expression, ast.Name):
        if expression.id in state.names:
            msg = (
                'a name cannot be both a wire and a declaration; '
                + f'{expression.id!r} is also used as a result name; rename one of them instead'
            )
            _reject(state, node=expression, reason=msg)
        return namespace.get(expression.id), expression.id
    if isinstance(expression, ast.Attribute):
        node: ast.expr = expression
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            msg = (
                'calls resolve by module-level name to importable declarations; '
                + 'bind tasks and graphs by their plain or module-qualified names instead'
            )
            _reject(state, node=expression, reason=msg)
        if node.id in state.names:
            msg = (
                'a name cannot be both a wire and a declaration; '
                + f'{node.id!r} is also used as a result name; rename one of them instead'
            )
            _reject(state, node=expression, reason=msg)
        dotted = '.'.join([node.id, *reversed(parts)])
        target = namespace.get(node.id)
        if target is None:
            msg = 'calls must name an importable declaration; ' + f'unknown name {dotted!r}; check the spelling instead'
            _reject(state, node=expression, reason=msg)
        if not inspect.ismodule(target):
            msg = (
                'calls resolve through modules to registered declarations; '
                + f'{node.id!r} is not a module; import the module instead'
            )
            _reject(state, node=expression, reason=msg)
        for attr in reversed(parts):
            target = getattr(target, attr, None)
            if target is None:
                msg = (
                    'calls must name an importable declaration; '
                    + f'unknown name {dotted!r}; check the spelling instead'
                )
                _reject(state, node=expression, reason=msg)
        return target, dotted
    msg = 'a `partial` binds one task or graph with its fixed inputs; bind a task or graph by name instead'
    _reject(state, node=expression, reason=msg)


def _capture_fixed_value(state: _LoweringState, shape: Shape, expression: ast.expr) -> _CapturedValue:
    """Lower one fixed input value, capturing declaration-time references."""
    if isinstance(expression, ast.Call):
        msg = (
            'a `partial` fixes inputs without running anything, so fixed values cannot call; '
            + 'pass a wire or literal instead'
        )
        _reject(state, node=expression, reason=msg)
    if isinstance(expression, ast.Dict) and isinstance(shape, NamespaceShape):
        seen: set[str] = set()
        nested: dict[str, _CapturedValue] = {}
        for key, value in zip(expression.keys, expression.values, strict=True):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                msg = (
                    'dictionary syntax for fixed namespaces must be known before anything runs; '
                    + 'namespace keys must be string literals without unpacking; compute dynamic keys in tasks'
                )
                _reject(state, node=expression, reason=msg)
            name = key.value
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
            nested[name] = _capture_fixed_value(state, child, value)
        return nested
    if isinstance(expression, ast.Dict):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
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
        return t.cast('_CapturedValue', checked)
    if isinstance(expression, ast.Constant) and expression.value is None and _drops_none_value(shape):
        return {}
    if (
        _is_arithmetic(expression)
        or _is_comparison(expression)
        or _is_not(expression)
        or _is_presence(expression)
        or _is_member(expression)
        or _is_boolop(expression)
        or _is_ifexp(expression)
        or _is_comprehension(expression)
        or _is_dictcomp(expression)
        or _is_fstring(expression)
        or _is_lower_call(expression)
        or _is_startswith_call(expression)
        or _is_len_call(expression)
        or _is_abs_call(expression)
        or _is_sum_call(expression)
        or _is_bytes_call(expression)
        or _is_list_index(expression)
        or _is_dict_index(expression)
        or _is_collection_index(expression)
        or _is_slice(expression)
        or _is_computed_value_read(state, expression)
    ):
        msg = (
            'a `partial` fixes inputs without running anything, so fixed values are wires or literals; '
            + 'compute this in a task or pass it at the call instead'
        )
        _reject(state, node=expression, reason=msg)
    return _lower_value(state, expression)


def _is_computed_value_read(state: _LoweringState, expression: ast.expr) -> bool:
    """Return whether a fixed value reads `.value` off a scalar, which evaluates inline."""
    return (
        isinstance(expression, ast.Attribute)
        and _is_value_read(expression)
        and not isinstance(_peek_shape(state, expression.value), NamespaceShape)
    )


def _build_partial_binding(state: _LoweringState, node: ast.Call) -> _PartialBinding:
    """Build an unnamed partial binding from a ``partial(...)`` call without storing it."""
    if len(node.args) != 1:
        msg = (
            '`partial` binds one callable with its fixed inputs; '
            + 'pass the target positionally and the rest by keyword instead'
        )
        _reject(state, node=node, reason=msg)
    for keyword in node.keywords:
        if keyword.arg is None:
            msg = 'a `partial` fixes named inputs, so it takes no unpacking; wire its ports one by one instead'
            _reject(state, node=node, reason=msg)
    target_expr = node.args[0]
    target, call_name, fixed = _resolve_partial_target(state, target_expr)
    shape = _partial_target_shape(target, state)
    for keyword in node.keywords:
        assert keyword.arg is not None
        if keyword.arg == 'after':
            msg = (
                '`after` waits for an earlier call without passing a value, so it fixes nothing; '
                + 'pass it at the call instead'
            )
            _reject(state, node=keyword, reason=msg)
        if keyword.arg in fixed:
            msg = f'`{keyword.arg}` is fixed twice; ' + 'pass it once instead'
            _reject(state, node=keyword, reason=msg)
        try:
            child = shape.select(keyword.arg)
        except KeyError:
            msg = (
                'calls wire against declared contracts; '
                + f'{keyword.arg!r} is not an input of {call_name!r}; check the spelling instead'
            )
            _reject(state, node=keyword, reason=msg)
        fixed[keyword.arg] = _capture_fixed_value(state, child, keyword.value)
    return _PartialBinding(target=target, call_name=call_name, fixed=fixed)


def _bind_partial(state: _LoweringState, name: str, node: ast.Call) -> None:
    """Store a named `partial` binding built from its declaration call."""
    state.partials[name] = _build_partial_binding(state, node)


def _partial_use_binding(state: _LoweringState, expression: ast.Call) -> _PartialBinding | None:
    """Return the binding behind a call through a `partial` name or inline binding."""
    func = expression.func
    if isinstance(func, ast.Name) and func.id in state.partials:
        binding = state.partials[func.id]
        return _PartialBinding(target=binding.target, call_name=binding.call_name, fixed=dict(binding.fixed))
    if isinstance(func, ast.Call) and _is_partial_call(state, func):
        return _build_partial_binding(state, func)
    return None


def _fixed_leaf_paths(captured: Mapping[str, _CapturedValue], prefix: str = '') -> set[str]:
    """Return the dotted leaf paths of fixed inputs; absent markers contribute none."""
    paths: set[str] = set()
    for name, value in captured.items():
        path = f'{prefix}.{name}' if prefix else name
        if isinstance(value, dict):
            paths.update(_fixed_leaf_paths(value, prefix=path))
        else:
            paths.add(path)
    return paths


def _paths_overlap(first: str, second: str) -> bool:
    """Return whether two dotted input paths name the same leaf or nest it."""
    return first == second or first.startswith(f'{second}.') or second.startswith(f'{first}.')


def _wire_fixed_value(
    state: _LoweringState, instance: str, port: str, captured: _CapturedValue, given: dict[str, t.Any]
) -> None:
    """Wire one captured fixed value into a placement, mirroring call wiring."""
    if isinstance(captured, dict):
        for name, value in captured.items():
            _wire_fixed_value(state, instance, f'{port}.{name}', value, given)
    elif isinstance(captured, _Reference):
        _wire(state, instance=instance, port=port, value=captured, given=given)
    else:
        _place(given, port, captured)


def _rebase_fixed_value(
    state: _LoweringState, child: _LoweringState, prefix: str, captured: _CapturedValue
) -> _CapturedValue:
    """Rebase one captured fixed value onto synthetic region inputs."""
    if isinstance(captured, dict):
        rebased: dict[str, _CapturedValue] = {}
        for name, value in captured.items():
            rebased[name] = _rebase_fixed_value(state, child, f'{prefix}_{name}', value)
        return rebased
    if isinstance(captured, _Reference):
        name = prefix
        count = 2
        while name in child.inputs or name in child.names or name in child.partials:
            name = f'{prefix}_{count}'
            count += 1
        child.inputs[name] = []
        child.input_shapes[name] = captured.shape
        child.names[name] = _Reference(None, port=name, shape=captured.shape)
        child.synthetic_fixed[name] = captured
        return _Reference(None, port=name, shape=captured.shape)
    return captured


def _lower_merged_keywords(
    state: _LoweringState,
    instance: str,
    name: str,
    inputs: NamespaceShape,
    keywords: list[ast.keyword],
    fixed: Mapping[str, _CapturedValue],
) -> dict[str, _CapturedValue]:
    """Wire one call's arguments together with the fixed inputs of a `partial` use."""
    open_fixed = {port: value for port, value in fixed.items() if value != {}}
    site_given = _lower_keywords(state, instance, name, inputs, keywords, blocked=_fixed_leaf_paths(open_fixed))
    if not fixed:
        return site_given
    given: dict[str, _CapturedValue] = {}
    for port, captured in open_fixed.items():
        _wire_fixed_value(state, instance, port, captured, given)
    for port, value in site_given.items():
        _merge_given(given, port, value)
    return given


def _merge_given(given: dict[str, t.Any], port: str, value: t.Any) -> None:
    """Merge one use-site subtree into merged placement inputs without clobbering fixed fields."""
    existing = given.get(port)
    if isinstance(existing, dict) and isinstance(value, dict):
        for name, item in value.items():
            _merge_given(existing, name, item)
    else:
        _place(given, port, value)


def _claim_name(state: _LoweringState, name: str, node: ast.AST | None = None) -> str:
    """Return a step name unused in this graph body."""
    if name in state.explicit_names:
        msg = (
            'each placement needs its own name, so a bare call cannot reuse an explicit one; '
            + f'{name!r} already names a placement; name this call explicitly too instead'
        )
        _reject(state, node=node if node is not None else ast.Name(id=name), reason=msg)
    state.used[name] += 1
    count = state.used[name]
    taken: set[str] = {step.name for step in state.tasks}
    instance = name if count == 1 else f'{name}_{count}'
    while instance in taken:
        count += 1
        instance = f'{name}_{count}'
    state.used[name] = count
    return instance


def _wired_type(value: t.Any) -> type | None:
    """Return the ORM type a wired value carries, or `None` without evidence."""
    if isinstance(value, _Reference):
        shape = value.shape
        if not isinstance(shape, LeafShape) or not shape.types:
            return None
        mapped = [_node_type(kind) for kind in shape.types]
        mapped = [kind for kind in mapped if kind is not None and kind is not type(None)]
        return mapped[0] if len(mapped) == 1 else None
    if value is None:
        return None
    return _node_type(type(value))


def _solved_spec(
    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle,
    keywords: list[ast.keyword],
    state: _LoweringState,
    *,
    spec: TaskIR,
    result_port: str,
) -> TaskIR:
    """Copy a generic task spec with solved output types, or return it unchanged.

    Solving reads the argument expressions because wiring routes references
    outside the inputs wired at the call site, so those inputs alone cannot resolve the type variable.
    """
    typevars, output_var = _typevar_solution(target)
    if output_var is None or not result_port:
        return spec
    kinds: list[type] = []
    tainted = False
    for name in typevars.get(output_var, []):
        keyword = next((keyword for keyword in keywords if keyword.arg == name), None)
        if keyword is None:
            continue
        if _is_arithmetic(keyword.value):
            _, arithmetic_kind = _lower_inline_expression(state, keyword.value)
            kind = _node_type(arithmetic_kind)
        elif _is_lower_call(keyword.value):
            kind = _node_type(str)
        elif _is_fstring(keyword.value):
            kind = _node_type(str)
        elif _is_startswith_call(keyword.value):
            kind = _node_type(bool)
        elif _is_len_call(keyword.value):
            kind = _node_type(int)
        elif _is_abs_call(keyword.value):
            kind = _node_type(int)
        elif _is_sum_call(keyword.value):
            assert isinstance(keyword.value, ast.Call)
            try:
                _, sum_kind = _lower_sum_call(state, keyword.value, None, {})
            except GraphLanguageError:
                tainted = True
                continue
            kind = _node_type(sum_kind)
        elif _is_bytes_call(keyword.value):
            tainted = True
            continue
        elif _is_bool_expr(keyword.value):
            kind = _node_type(bool)
        elif _is_ifexp(keyword.value):
            # Selections create branches as a side effect; keep the generic contract instead.
            tainted = True
            continue
        elif _is_dictcomp(keyword.value):
            kind = _node_type(dict)
        elif _is_comprehension(keyword.value):
            kind = _node_type(list)
        elif (
            _is_list_index(keyword.value)
            or _is_dict_index(keyword.value)
            or _is_collection_index(keyword.value)
            or _is_slice(keyword.value)
            or _is_value_read(keyword.value)
        ):
            # Indexing, slicing, and `.value` place expression steps; keep the generic contract instead.
            tainted = True
            continue
        else:
            kind = _wired_type(_lower_value(state, keyword.value))
        if kind is None:
            tainted = True
        else:
            kinds.append(kind)
    if tainted or not kinds or any(kind != kinds[0] for kind in kinds):
        return spec
    merged = dict(spec.declared_outputs.fields)
    merged[result_port] = LeafShape(types=(kinds[0],))
    narrowed = NamespaceShape(fields=tuple(merged.items()))
    return replace(spec, declared_outputs=narrowed)


def _resolves_to_par_map(state: _LoweringState, expression: ast.Call, name: str) -> bool:
    """Return whether a call targets the `par_map` authoring operation."""
    from aiida.engine.processes.graphs.par_map import par_map as _par_map

    if isinstance(expression.func, ast.Attribute):
        target, _ = _resolve_dotted(state, expression=expression)
        return target is _par_map
    return state.definition.function.__globals__.get(name) is _par_map


def _lower_par_map(state: _LoweringState, expression: ast.Call) -> _Reference:
    """Place a fan-out map over an owned container."""
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.container import DataList as _DataList

    func_expr, collection_expr, after_keyword = _bind_par_map_arguments(state, expression=expression)
    target = _resolve_par_map_callable(state, expression=func_expr)
    if isinstance(func_expr, ast.Attribute):
        call_name = func_expr.attr
    else:
        assert isinstance(func_expr, ast.Name)
        call_name = func_expr.id
    if isinstance(target, CalcJobTaskHandle):
        msg = (
            'maps dispatch one child per element with shared inputs, so per-item launch metadata has no placement '
            f'to key by; `CalcJob` task `{call_name}` cannot run under `par_map`; map a task function, '
            'a `WorkChain`, or a nested graph instead'
        )
        _reject(state, node=func_expr, reason=msg)
    if isinstance(target, GraphHandle):
        mapped_body: GraphIR | None = _lower_graph(target, stack=state.stack)
        mapped_spec: TaskIR | None = None
    else:
        mapped_body = None
        mapped_spec = target._task_spec
    _check_par_map_callable(state, node=func_expr, label=call_name, spec=mapped_spec, body=mapped_body)
    collection = _lower_value(state, collection_expr)
    container = _check_par_map_collection(state, node=collection_expr, value=collection)
    instance = _claim_name(state, f'map_{call_name}')
    given: dict[str, _CapturedValue] = {}
    _wire(state, instance=instance, port='collection', value=collection, given=given)
    state.tasks.append(MapControl(name=instance, inputs=given, spec=mapped_spec, body=mapped_body, container=container))
    if after_keyword is not None:
        _wire_after(state, instance=instance, keyword=after_keyword)
    collected = _DataList if container == 'list' else _DataDict
    return _Reference(instance, port='result', shape=LeafShape(types=(collected,)))


def _bind_par_map_arguments(
    state: _LoweringState, expression: ast.Call
) -> tuple[ast.expr, ast.expr, ast.keyword | None]:
    """Bind `par_map(func, values)` positionally or by keyword, separating `after` ordering."""
    after: ast.keyword | None = None
    positional: list[ast.expr] = list(expression.args)
    named: dict[str, ast.expr] = {}
    for keyword in expression.keywords:
        if keyword.arg is None:
            msg = 'inputs wire by name, so spreading hides which is which; pass `func` and `values` explicitly instead.'
            _reject(state, node=keyword, reason=msg)
        if keyword.arg == 'after':
            if after is not None:
                msg = 'one port takes one value; duplicate input `after`; pass it once.'
                _reject(state, node=keyword, reason=msg)
            after = keyword
            continue
        named[keyword.arg] = keyword.value
    for key in ('func', 'values'):
        if key in named and positional:
            msg = f'`{key}` is given twice, positionally and by keyword; pass it once instead.'
            _reject(state, node=expression, reason=msg)
    if positional and named:
        msg = 'pass the callable and the collection positionally as `par_map(func, values)`, or by keyword instead.'
        _reject(state, node=expression, reason=msg)
    if len(positional) == 2:
        return positional[0], positional[1], after
    if len(positional) == 1 or len(positional) > 2 or set(named) != {'func', 'values'}:
        msg = 'maps apply one callable to one collection; call `par_map(func, values)` with both instead.'
        _reject(state, node=expression, reason=msg)
    return named['func'], named['values'], after


def _resolve_par_map_callable(
    state: _LoweringState, expression: ast.expr
) -> FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | GraphHandle:
    """Resolve the mapped callable to its task handle or graph, rejecting anything else."""
    if isinstance(expression, ast.Name):
        name = expression.id
        if name in state.names:
            msg = (
                'a name cannot be both a wire and a declaration; '
                f'{name!r} is also used as a result name; pass the task or graph by its declared name instead'
            )
            _reject(state, node=expression, reason=msg)
        target = state.definition.function.__globals__.get(name)
        label: str = name
    elif isinstance(expression, ast.Attribute):
        as_call = ast.Call(func=expression, args=[], keywords=[])
        ast.copy_location(as_call, expression)
        target, label = _resolve_dotted(state, expression=as_call)
    else:
        msg = 'maps apply a registered declaration per element; pass a `@task` or `@graph` by name instead.'
        _reject(state, node=expression, reason=msg)
    if isinstance(target, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle)):
        return target
    if target is None and label not in vars(builtins):
        msg = 'calls must name an importable declaration; ' + f'unknown name {label!r}; check the spelling instead'
        _reject(state, node=expression, reason=msg)
    msg = (
        'only registered declarations carry input and output contracts; '
        + f'unregistered call {label!r}; add `@task` or `@graph` above it instead'
    )
    _reject(state, node=expression, reason=msg)


def _check_par_map_callable(
    state: _LoweringState, node: ast.AST, label: str, spec: TaskIR | None, body: GraphIR | None
) -> None:
    """Reject mapped callables that are not unary with exactly one leaf output."""
    shape = spec.input_shape if spec is not None else body.input_shape  # type: ignore[union-attr]
    assert isinstance(shape, NamespaceShape)
    if len(shape.fields) != 1:
        msg = (
            'maps wire one element into one input, so the callable takes exactly one input; '
            + f'`{label}` declares {len(shape.fields)} inputs; map a unary task or graph instead'
        )
        _reject(state, node=node, reason=msg)
    result_port = spec.result_port if spec is not None else body.result_port  # type: ignore[union-attr]
    result_shape = spec.result_shape if spec is not None else body.result_shape  # type: ignore[union-attr]
    if not result_port or not isinstance(result_shape, LeafShape):
        msg = (
            'maps collect one output per element into the result container, so the callable returns exactly one value; '
            + f'`{label}` must declare a single output; map a unary task or graph with one output instead'
        )
        _reject(state, node=node, reason=msg)


def _check_par_map_collection(
    state: _LoweringState,
    node: ast.AST,
    value: _Reference | int | float | str | bool | dict[str, _CapturedValue] | None,
) -> t.Literal['list', 'dict']:
    """Reject collections that are not a `DataList`/`DataDict` wire, returning the container kind."""
    from aiida.orm.nodes.data.container import DataDict as _DataDict
    from aiida.orm.nodes.data.container import DataList as _DataList

    if not isinstance(value, _Reference) or not isinstance(value.shape, LeafShape):
        msg = (
            'maps iterate a stored collection, so literals and namespaces cannot drive them; '
            + 'pass a `DataList` or `DataDict` input or task output instead'
        )
        _reject(state, node=node, reason=msg)
    kinds = value.shape.types
    if kinds is not None and len(kinds) == 1 and issubclass(kinds[0], _DataList):
        return 'list'
    if kinds is not None and len(kinds) == 1 and issubclass(kinds[0], _DataDict):
        return 'dict'
    msg = (
        'maps iterate owned containers element by element, so the collection contract must name its kind; '
        + 'annotate the collection as `DataList` or `DataDict` instead'
    )
    _reject(state, node=node, reason=msg)


def _lower_call(state: _LoweringState, expression: ast.expr, *, unpack: bool = False) -> _Reference:
    """Place a task or graph call with wired graph inputs."""
    assert isinstance(expression, ast.Call)
    if _is_partial_call(state, expression):
        msg = (
            'a `partial` binds fixed inputs without running anything, so it cannot run on its own; '
            + 'bind it to one name, then call the binding with its remaining inputs instead'
        )
        _reject(state, node=expression, reason=msg)
    core, explicit, catch = _peel_modifiers(state, expression)
    if catch and not unpack:
        msg = '`.catch()` captures the failure arm, so it unpacks into exactly two names; unpack both arms instead'
        _reject(state, node=expression, reason=msg)
    if explicit is not None or catch:
        pass
    else:
        try:
            probe = _call_target_name(state, expression=core)
        except GraphLanguageError:
            probe = ''
        else:
            if _resolves_to_par_map(state, core, probe):
                if unpack:
                    msg = 'maps return one container, so they assign to one name; unpack a task with `.catch()` instead'
                    _reject(state, node=expression, reason=msg)
                return _lower_par_map(state, core)
    binding = _partial_use_binding(state, core)
    if binding is not None:
        target = binding.target
        name = explicit or binding.call_name
        call = core
        fixed: Mapping[str, _CapturedValue] = binding.fixed
    else:
        name = _call_target_name(state, expression=core)
        target = _registered_target(state, expression=core, name=name)
        call = core
        fixed = {}
        name = explicit or name
    if explicit is not None:
        taken: set[str] = {step.name for step in state.tasks}
        if explicit in taken or explicit in state.explicit_names:
            msg = (
                'each placement needs its own name, so explicit names cannot repeat; '
                + f'{explicit!r} already names a placement; pick another name instead'
            )
            _reject(state, node=expression, reason=msg)
        instance = explicit
        state.explicit_names.add(explicit)
    else:
        instance = _claim_name(state, name=name, node=expression)
    if isinstance(target, GraphHandle):
        body: GraphIR = _lower_graph(target, stack=state.stack)
        task: ProcessTask | SubgraphTask = SubgraphTask(name=instance, inputs={}, body=body, capture_error=catch)
        inputs: NamespaceShape = body.input_shape
        result_port: str
        result_shape: Shape
        if catch:
            value_shape = body.result_shape
            if isinstance(value_shape, LeafShape):
                value_shape = replace(value_shape, required=False)
            result_port = ''
            result_shape = _captured_shape(value_shape)
        else:
            result_port = body.result_port
            result_shape = body.result_shape
    else:
        spec = target._task_spec
        if isinstance(target, CalcJobTaskHandle):
            names = [field for field, _ in spec.input_shape.fields]
            assert 'metadata' not in names, 'CalcJob metadata must stay out of the graph contract'
        task = ProcessTask(name=instance, inputs={}, spec=spec)
        inputs = spec.input_shape
        result_port = spec.result_port
        result_shape = spec.result_shape
    keywords: list[ast.keyword] = _bind_positional(
        state,
        expression=call,
        name=name,
        inputs=inputs,
        skip={port for port, value in fixed.items() if value != {}},
    )
    if isinstance(target, GraphHandle):
        given = _lower_merged_keywords(state, instance, name, inputs, keywords, fixed)
        task = replace(task, inputs=given)
    else:
        spec = target._task_spec
        narrowed = _solved_spec(target, keywords, state, spec=spec, result_port=result_port)
        given = _lower_merged_keywords(state, instance, name, inputs, keywords, fixed)
        task = ProcessTask(name=instance, inputs=given, spec=narrowed)
        if narrowed is not spec:
            result_shape = narrowed.result_shape
    missing: list[str] = _missing_required_inputs(state, instance=instance, shape=inputs, given=task.inputs)
    if missing:
        msg = (
            'required inputs must be wired before the graph is stored; '
            + f'task {name!r} is missing required inputs: {missing}; pass them as call arguments'
        )
        _reject(state, node=expression, reason=msg)
    state.tasks.append(task)
    return _Reference(instance, port=result_port, shape=result_shape)


def _bind_positional(
    state: _LoweringState,
    expression: ast.Call,
    name: str,
    inputs: NamespaceShape,
    skip: t.AbstractSet[str] = frozenset(),
) -> list[ast.keyword]:
    """Bind positional arguments through the declared input order, skipping fixed inputs.

    A `partial` use binds positionally through the declaration order of the
    inputs the binding leaves open, so fixed inputs never take a position.
    """
    if not expression.args:
        keywords = list(expression.keywords)
    else:
        order: list[str] = [field for field, _ in inputs.fields if field not in skip]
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
    state: _LoweringState, *, expression: ast.Call, name: str, inputs: NamespaceShape, keywords: list[ast.keyword]
) -> list[ast.keyword]:
    """Expand `**bundle` against the target contract; every wire must resolve exactly once."""
    explicit = {keyword.arg for keyword in keywords if keyword.arg is not None}
    spread_at: dict[str, str] = {}
    expanded: list[ast.keyword] = []
    for keyword in keywords:
        if keyword.arg is not None:
            expanded.append(keyword)
            continue
        label = keyword.value.id if isinstance(keyword.value, ast.Name) else '<value>'
        reference = _lower_value(state, keyword.value)
        if not isinstance(reference, _Reference) or not isinstance(reference.shape, NamespaceShape):
            msg = (
                'spreading copies a whole namespace wire by wire, so only a namespace-typed name spreads; '
                + f'`{label}` is not a namespace; wire its ports one by one instead'
            )
            _reject(state, node=keyword, reason=msg)
        for field_name, _ in reference.shape.fields:
            if not any(field_name == target for target, _ in inputs.fields):
                msg = (
                    f'`**{label}` field `{field_name}` matches no input of `{name}`; '
                    + 'spread a namespace matching the task inputs instead'
                )
                _reject(state, node=keyword, reason=msg)
        provides = {field_name for field_name, _ in reference.shape.fields}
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


def _wire_after(state: _LoweringState, instance: str, keyword: ast.keyword) -> None:
    """Wire ordering edges from an `after` argument."""
    ordered: list[ast.expr] = (
        keyword.value.elts if isinstance(keyword.value, (ast.Tuple, ast.List)) else [keyword.value]
    )
    for predecessor in ordered:
        reference = _lower_value(state, expression=predecessor)
        if not isinstance(reference, _Reference) or reference.task is None:
            msg = 'ordering edges connect graph steps, not values; ' + 'after needs a task from an earlier line instead'
            _reject(state, node=predecessor, reason=msg)
        state.dependencies.append(Dependency(reference.task, target=instance))


def _lower_keywords(
    state: _LoweringState,
    instance: str,
    name: str,
    inputs: NamespaceShape,
    keywords: list[ast.keyword],
    blocked: t.AbstractSet[str] = frozenset(),
) -> dict[str, _CapturedValue]:
    """Wire one call's arguments to literals, references, and ordering edges."""
    given: dict[str, _CapturedValue] = {}
    seen: set[str] = set()
    for keyword in keywords:
        port = keyword.arg
        assert port is not None
        if port in seen:
            msg = 'one port takes one value; ' + f'duplicate input {port!r}; pass it once'
            _reject(state, node=keyword, reason=msg)
        seen.add(port)
        if port == 'after':
            _wire_after(state, instance=instance, keyword=keyword)
            continue
        try:
            shape = inputs.select(port)
        except KeyError:
            msg = (
                'calls wire against declared contracts; '
                + f'{port!r} is not an input of {name!r}; check the spelling instead'
            )
            _reject(state, node=keyword, reason=msg)
        _lower_input(
            state,
            instance=instance,
            path=port,
            expression=keyword.value,
            shape=shape,
            given=given,
            blocked=blocked,
        )
    return given


def _missing_required_inputs(
    state: _LoweringState, instance: str, shape: NamespaceShape, given: t.Any, prefix: str = ''
) -> list[str]:
    """Return the required task inputs that are neither wired nor routed from graph inputs."""
    missing: list[str] = []
    mapping = given if isinstance(given, Mapping) else {}
    for field_name, child in shape.fields:
        path = f'{prefix}.{field_name}' if prefix else field_name
        if isinstance(child, NamespaceShape):
            missing.extend(
                _missing_required_inputs(
                    state, instance=instance, shape=child, given=mapping.get(field_name), prefix=path
                )
            )
        elif child.required and field_name not in mapping and not _is_routed(state, instance=instance, path=path):
            missing.append(path)
    return missing


def _is_routed(state: _LoweringState, instance: str, path: str) -> bool:
    """Return whether a wired value reaches a task input."""
    routed = [entry for targets in state.inputs.values() for target, entry in targets if target == instance]
    if any(path == entry or path.startswith(f'{entry}.') for entry in routed):
        return True
    return any(
        edge.target == instance
        and edge.target_port is not None
        and (edge.target_port == path or path.startswith(f'{edge.target_port}.'))
        for edge in state.dependencies
    )


def _wire(
    state: _LoweringState,
    instance: str,
    port: str,
    value: _Reference | int | float | str | bool | None,
    given: dict[str, t.Any],
) -> None:
    """Route a literal, input, or task output into a graph step."""
    if not isinstance(value, _Reference):
        _place(given, port, value)
    elif value.task is None:
        state.inputs.setdefault(value.port, []).append(Route(instance, port=port))
    else:
        state.dependencies.append(Dependency(value.task, target=instance, source_port=value.port, target_port=port))


def _lower_input(
    state: _LoweringState,
    instance: str,
    path: str,
    expression: ast.expr,
    shape: Shape,
    given: dict[str, _CapturedValue],
    blocked: t.AbstractSet[str] = frozenset(),
) -> None:
    """Expand dictionary syntax only for declared fixed input namespaces.

    An explicit `None` means absent unless the contract accepts it, so dropped
    `None` literals read as not provided. Blocked paths are already fixed by a
    `partial` binding, so wiring them again fails; namespace mappings still
    recurse, so disjoint fields merge and only repeated leaves fail.
    """
    if isinstance(expression, ast.Constant) and expression.value is None and _drops_none_value(shape):
        return
    if isinstance(expression, ast.Dict) and isinstance(shape, NamespaceShape):
        _place(given, path, {})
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
            _lower_input(
                state,
                instance=instance,
                path=f'{path}.{name}',
                expression=value,
                shape=child,
                given=given,
                blocked=blocked,
            )
        return
    for fixed_path in blocked:
        if _paths_overlap(path, fixed_path):
            msg = (
                'one port takes one value; '
                + f'`{path}` is fixed by the `partial` and passed at the call; pass it once instead'
            )
            _reject(state, node=expression, reason=msg)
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
        _place(given, path, checked)
        return
    if _is_arithmetic(expression):
        computed = _materialize_inline_expression(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_lower_call(expression):
        assert isinstance(expression, ast.Call)
        computed = _materialize_builtin(state, expression, kind=str)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_bool_expr(expression):
        computed = _materialize_bool_expr(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_ifexp(expression):
        assert isinstance(expression, ast.IfExp)
        computed = _lower_ifexp(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_len_call(expression):
        assert isinstance(expression, ast.Call)
        computed = _materialize_builtin(state, expression, kind=int)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_abs_call(expression):
        assert isinstance(expression, ast.Call)
        computed = _materialize_builtin(state, expression, kind=int)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_sum_call(expression):
        assert isinstance(expression, ast.Call)
        captures_sum_arg: dict[str, _Reference] = {}
        expression_sum_arg, kind_sum_arg = _lower_sum_call(state, expression, None, captures_sum_arg)
        computed = _place_expression(state, expression=expression_sum_arg, captures=captures_sum_arg, kind=kind_sum_arg)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_bytes_call(expression):
        assert isinstance(expression, ast.Call)
        captures_bytes_arg: dict[str, _Reference] = {}
        expression_bytes_arg, _ = _lower_bytes_call(state, expression, None, captures_bytes_arg)
        computed = _place_expression(state, expression=expression_bytes_arg, captures=captures_bytes_arg, kind=bytes)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_dictcomp(expression):
        assert isinstance(expression, ast.DictComp)
        computed = _materialize_dictcomp(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_comprehension(expression):
        assert isinstance(expression, ast.ListComp)
        computed = _materialize_comprehension(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    if _is_fstring(expression):
        assert isinstance(expression, ast.JoinedStr)
        computed = _materialize_fstring(state, expression)
        _wire(state, instance=instance, port=path, value=computed, given=given)
        return
    _wire(state, instance=instance, port=path, value=_lower_value(state, expression), given=given)


def _materialize_value_read(state: _LoweringState, node: ast.Attribute) -> _Reference:
    """Evaluate one `.value` unwrap of a scalar wire or indexed member inline."""
    assert node.attr == 'value'
    target_ref = _lower_value(state, node.value)
    assert isinstance(target_ref, _Reference)
    kind = _primitive_of_scalar(target_ref.shape)
    if kind is None:
        types = target_ref.shape.types if isinstance(target_ref.shape, LeafShape) else None
        names = ', '.join(f'`{t.__name__}`' for t in types) if types else 'an unknown type'
        msg = f'`.value` reads scalar nodes, not {names}; check the spelling instead.'
        _reject(state, node=node, reason=msg)
    captures: dict[str, _Reference] = {}
    expression = Attribute(target=ref(_capture_wire(captures, target_ref)), attr='value')
    return _place_expression(state, expression=expression, captures=captures, kind=kind)


def _lower_value(
    state: _LoweringState, expression: ast.expr, *, allow_call: bool = False
) -> _Reference | int | float | str | bool | None:
    """Lower a value expression to a reference or literal."""
    if isinstance(expression, ast.NamedExpr):
        return _lower_named_expr(state, expression)
    if allow_call and isinstance(expression, ast.Call):
        return _lower_call(state, expression=expression)
    if isinstance(expression, ast.Name):
        if expression.id in state.partials:
            msg = (
                f'{expression.id!r} binds a `partial`, not a task output; '
                + 'call it with its remaining inputs instead'
            )
            _reject(state, node=expression, reason=msg)
        if expression.id not in state.names:
            msg = (
                'names only exist after a call or an input introduces them; '
                + f'{expression.id!r} is not known here; assign it on an earlier line instead'
            )
            _reject(state, node=expression, reason=msg)
        return state.names[expression.id]
    if isinstance(expression, ast.Attribute):
        if (
            expression.attr in ('alias', 'catch')
            and isinstance(expression.value, ast.Name)
            and (expression.value.id in state.names or expression.value.id in state.partials)
        ):
            if expression.value.id in state.partials:
                msg = (
                    f'{expression.value.id!r} binds a `partial`, not a task output; '
                    + 'call it with its remaining inputs and modify that call instead'
                )
            else:
                msg = (
                    f'`.{expression.attr}()` applies to a call, not a wire; '
                    + 'call the task first and modify that call instead'
                )
            _reject(state, node=expression, reason=msg)
        if expression.attr == 'value' and not allow_call:
            parent = _lower_value(state, expression.value, allow_call=allow_call)
            assert isinstance(parent, _Reference)
            if isinstance(parent.shape, NamespaceShape):
                return _select_field(state, expression.value, expression.attr, expression, allow_call=allow_call)
            kind = _primitive_of_scalar(parent.shape)
            if kind is None:
                types = parent.shape.types
                names = ', '.join(f'`{t.__name__}`' for t in types) if types else 'an unknown type'
                msg = f'`.value` reads scalar nodes, not {names}; check the spelling instead.'
                _reject(state, node=expression, reason=msg)
            captures: dict[str, _Reference] = {}
            value_expression = Attribute(target=ref(_capture_wire(captures, parent)), attr='value')
            return _place_expression(state, expression=value_expression, captures=captures, kind=kind)
        return _select_field(state, expression.value, expression.attr, expression, allow_call=allow_call)
    if (
        isinstance(expression, ast.Subscript)
        and isinstance(expression.slice, ast.Constant)
        and isinstance(expression.slice.value, str)
    ):
        if isinstance(expression.value, (ast.List, ast.Dict)):
            return _materialize_dict_index(state, expression)
        parent = _lower_value(state, expression.value, allow_call=allow_call)
        assert isinstance(parent, _Reference)
        if isinstance(parent.shape, NamespaceShape):
            return _select_field(state, expression.value, expression.slice.value, expression, allow_call=allow_call)
        return _materialize_dict_index(state, expression)
    if isinstance(expression, (ast.Constant, ast.UnaryOp)):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
            _reject(state, node=expression, reason=_unsupported_reason(expression))
        if value is None or isinstance(value, (int, float, str, bool)):
            try:
                # Validate finiteness; valid values pass through unchanged below.
                json_default(value)
            except GraphTypeCheckError:
                msg = (
                    'literals are saved with the graph, which only holds finite values; '
                    + 'inline numbers must be finite; compute non-finite values in tasks instead'
                )
                _reject(state, node=expression, reason=msg)
            return value
    if isinstance(expression, ast.Subscript) and _is_list_index(expression):
        return _materialize_list_index(state, expression)
    if isinstance(expression, ast.Subscript) and _is_dict_index(expression):
        return _materialize_dict_index(state, expression)
    if isinstance(expression, ast.Subscript) and _is_collection_index(expression):
        return _materialize_collection_index(state, expression)
    if isinstance(expression, ast.Subscript) and _is_slice(expression):
        return _materialize_slice(state, expression)
    _reject(state, node=expression, reason=_unsupported_reason(expression))


def _unsupported_reason(expression: ast.expr) -> str:
    """Explain one unsupported expression with its working alternative."""
    for kinds, guidance in _VALUE_REJECTIONS.items():
        if isinstance(expression, kinds):
            return guidance
    return 'put this calculation in a task instead'


def _select_field(
    state: _LoweringState, parent: ast.expr, attr: str, node: ast.AST, *, allow_call: bool = False
) -> _Reference:
    """Resolve a named field on a task output or a declared namespace."""
    reference = _lower_value(state, parent, allow_call=allow_call)
    if not isinstance(reference, _Reference):
        msg = (
            'field selection starts from a wire with declared fields; ' + 'pick a task output or an input group instead'
        )
        _reject(state, node=node, reason=msg)
    if not isinstance(reference.shape, NamespaceShape):
        if reference.task is not None and reference.port == attr:
            return reference
        msg = 'a single stored value has no fields to select; use the value directly instead'
        _reject(state, node=node, reason=msg)
    path = f'{reference.port}.{attr}' if reference.port else attr
    try:
        shape = reference.shape.select(attr)
    except KeyError:
        msg = (
            'selection follows the declared inputs and outputs; '
            + f'{path!r} is not a declared field; check the spelling instead'
        )
        _reject(state, node=node, reason=msg)
    return _Reference(reference.task, port=path, shape=shape)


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
    return _lower_function(_LoweringState(definition, stack=(*stack, key)))
