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
    PythonExpression,
    Reference,
    Scalar,
    UnaryOperation,
    UnaryOperator,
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
from aiida.engine.processes.graphs.inline_operations import (
    builtin_operation,
    iteration_types,
    method_operation,
    operation_spec,
    projection_operation,
)
from aiida.engine.processes.graphs.inputs import _drops_none_value, _place
from aiida.engine.processes.graphs.ir import (
    _CONDITION_PORT,
    BranchControl,
    Dependency,
    Endpoint,
    GraphCall,
    GraphIR,
    GraphStep,
    InlineExpression,
    LoopControl,
    OutputTree,
    Route,
    TaskCall,
    TaskIR,
)
from aiida.engine.processes.graphs.process import GraphProcess
from aiida.engine.processes.graphs.shapes import (
    Forward,
    LeafShape,
    LeafType,
    NamespaceShape,
    NamespaceType,
    Shape,
    ValueType,
    input_field,
    input_guarantees_value,
    json_default,
    namespace_shape_for,
    required_shape,
    shape_for_annotation,
    value_type_of,
)
from aiida.engine.processes.graphs.source_ir import (
    After,
    Assignment,
    BindingReference,
    BoundApplication,
    BoundComprehension,
    Expression,
    FieldSelection,
    InputBinding,
    LocalBinding,
    ProcessCallExpression,
    PythonBoolean,
    PythonComparison,
    PythonComparisonChain,
    PythonConditional,
    PythonNot,
    PythonOperation,
    PythonUnaryOperation,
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
    shape: Shape | LeafType

    @property
    def value_type(self) -> ValueType:
        """Ignore boundary policies when typing a read of this value."""
        return self.shape if isinstance(self.shape, LeafType) else value_type_of(self.shape)

    @property
    def boundary_shape(self) -> Shape:
        """Declare the reference as an input of a dispatched child region."""
        return required_shape(self.shape) if isinstance(self.shape, LeafType) else self.shape


_Value: t.TypeAlias = _Reference | Scalar
_CapturedValue: t.TypeAlias = '_Value | dict[str, _CapturedValue]'
_ReferenceTree: t.TypeAlias = '_Reference | dict[str, _ReferenceTree]'


@dataclass
class _LoweringState:
    """The steps, wiring, and references collected while lowering one graph body."""

    definition: _SourceDefinition
    stack: tuple[str, ...]
    tasks: list[GraphStep] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)
    inputs: dict[str, list[Route]] = field(default_factory=dict)
    input_shapes: dict[str, Shape] = field(default_factory=dict)
    names: dict[str, _Reference] = field(default_factory=dict)
    used: Counter[str] = field(default_factory=Counter)
    locals: Mapping[str, LocalBinding] = field(default_factory=dict)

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
        if not inspect.isclass(target):
            _function_identifier(target)
        return _build_task(target, inputs=inputs, outputs=outputs, errors=errors)

    if function is not None:
        return decorate(function)

    return decorate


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
    return GraphIR(
        tasks=tuple(state.tasks),
        dependencies=tuple(state.dependencies),
        inputs={name: tuple(targets) for name, targets in state.inputs.items()},
        outputs=outputs,
        identifier=state.key,
        output_typehints=output_typehints,
        input_shape=boundary,
    )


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


def _lower_return(state: _LoweringState, expression: ast.expr) -> dict[str, _ReferenceTree]:
    """Return a leaf reference, a namespace reference, or a nested mapping of those."""
    if isinstance(expression, ast.Dict):
        lowered = _lower_return_value(state, expression)
        assert isinstance(lowered, dict)
        return lowered
    reference = _lower_value(state, expression, allow_call=True)
    if not isinstance(reference, _Reference) or (
        not reference.port and not isinstance(reference.shape, NamespaceShape)
    ):
        msg = 'graphs return existing nodes rather than creating data; ' + 'return a task output or graph input instead'
        _reject(state, node=expression, reason=msg)
    assert isinstance(reference, _Reference)
    if isinstance(reference.shape, NamespaceShape):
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


def _bind_assignment(state: _LoweringState, statement: ast.stmt, *, rebind: bool) -> Assignment:
    """Resolve the targets and entire RHS before placing any execution steps."""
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
    value = _bind_expression(state, statement.value, allow_call=isinstance(statement.value, ast.Call))
    return Assignment(targets=tuple(names), value=value)


def _lower_assignment(state: _LoweringState, statement: ast.stmt, *, rebind: bool = False) -> str:
    """Place an assignment's computation and bind its result in the current block."""
    assignment = _bind_assignment(state, statement, rebind=rebind)
    value = assignment.value
    reference = _place_python_expression(state, value) if isinstance(value, Literal) else _emit_expression(state, value)
    assert isinstance(reference, _Reference)
    for name in assignment.targets:
        state.names[name] = reference
    return assignment.targets[0]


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
    elif isinstance(statement, ast.If):
        name = _lower_branch(child, statement=statement)
        reference = child.names[name]
        if isinstance(reference.shape, NamespaceShape):
            return _namespace_arm(child, name=name, value=reference, alias=False)
        # A nested branch only forwards its exposed wire, so the enclosing
        # branch may rekey it like an alias arm when the other arm calls.
        return _Arm(name, child=child, body=_lower_region_body(child, {reference.port: reference}), alias=True)
    else:
        name = _lower_assignment(child, statement=statement, rebind=True)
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


def _lower_branch(state: _LoweringState, statement: ast.If) -> str:
    """Lower an if statement to a branch control task, returning the exposed wire."""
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
    read = {path.split('.')[0] for side in (first, second) for path in side.child.inputs}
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
        child.inputs.setdefault(name, [])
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
        child.inputs[name] = []
        shape = state.names[name].boundary_shape
        child.input_shapes[name] = shape
        child.names[name] = _Reference(None, port=name, shape=shape)
    for name in sorted(assigned):
        if name in state.names:
            child.inputs.setdefault(name, [])
            shape = state.names[name].boundary_shape
            child.input_shapes[name] = shape
            child.names[name] = _Reference(None, port=name, shape=shape)
    return child


def _route_region(
    state: _LoweringState, child: _LoweringState, instance: str, given: dict[str, _CapturedValue]
) -> None:
    """Route the enclosing values a nested region reads."""
    for name in child.inputs:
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
        shape = input_field(shape, segment)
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
    return instance


def _expression_type(expression: Expression) -> ValueType:
    if isinstance(expression, Literal):
        return LeafType(types=(type(expression.value),))
    return expression.value_type


def _wired_type(binding: InputBinding) -> type | None:
    """Find the stored type of a bound argument, if it is unambiguous."""
    if binding.value is None or isinstance(binding.value, dict):
        return None
    value_type = _expression_type(binding.value)
    if not isinstance(value_type, LeafType) or not value_type.types:
        return None
    mapped = [_node_type(kind) for kind in value_type.types]
    mapped = [kind for kind in mapped if kind is not None and kind is not type(None)]
    return mapped[0] if len(mapped) == 1 else None


def _solved_spec(
    target: FunctionTaskHandle[t.Any, t.Any] | CalcJobTaskHandle | WorkChainTaskHandle,
    arguments: Mapping[str, InputBinding],
    *,
    spec: TaskIR,
    result_port: str,
) -> TaskIR:
    """Solve a generic result using bound argument types before placing the call."""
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
    merged[result_port] = LeafShape(types=(kinds[0],))
    narrowed = NamespaceShape(fields=tuple(merged.items()))
    return replace(spec, declared_outputs=narrowed)


def _bind_process_expression(state: _LoweringState, source: ast.Call) -> ProcessCallExpression:
    """Resolve a call and recursively bind its arguments without placing it."""
    name = _call_target_name(state, expression=source)
    handle = _registered_target(state, expression=source, name=name)
    target: TaskIR | GraphIR = (
        _lower_graph(handle, stack=state.stack) if isinstance(handle, GraphHandle) else handle._task_spec
    )
    inputs = target.input_shape
    if isinstance(handle, CalcJobTaskHandle):
        assert all(field != 'metadata' for field, _ in inputs.fields), 'CalcJob metadata is not a graph input'
    keywords = _bind_positional(state, expression=source, name=name, inputs=inputs)
    arguments = tuple(_bind_keywords(state, name=name, inputs=inputs, keywords=keywords))
    values = {binding.path: binding for binding in arguments if isinstance(binding, InputBinding)}
    if missing := _missing_required_inputs(inputs, values):
        msg = (
            'required inputs must be wired before the graph is stored; '
            + f'task {name!r} is missing required inputs: {missing}; pass them as call arguments'
        )
        _reject(state, node=source, reason=msg)
    if not isinstance(handle, GraphHandle):
        assert isinstance(target, TaskIR)
        target = _solved_spec(handle, values, spec=target, result_port=target.result_port)
    return ProcessCallExpression(
        name=name, target=target, arguments=arguments, value_type=value_type_of(target.result_shape)
    )


def _place_process_expression(state: _LoweringState, call: ProcessCallExpression) -> _Reference:
    """Emit a call and the dependencies on its already bound arguments."""
    instance = _claim_name(state, name=call.name)
    given: dict[str, t.Any] = {}
    for argument in call.arguments:
        if isinstance(argument, After):
            reference = _emit_expression(state, argument.predecessor)
            if not isinstance(reference, _Reference) or reference.task is None:
                msg = 'ordering edges connect graph steps, not values; after needs a task from an earlier line instead'
                _reject(state, node=argument.source, reason=msg)
            state.dependencies.append(Dependency(reference.task, target=instance))
        elif isinstance(argument.value, dict):
            _place(given, argument.path, copy.deepcopy(argument.value))
        elif argument.value is not None:
            _wire(state, instance, argument.path, _emit_expression(state, argument.value), given)
    target = call.target
    if isinstance(target, GraphIR):
        state.tasks.append(GraphCall(name=instance, inputs=given, body=target))
    else:
        state.tasks.append(TaskCall(name=instance, inputs=given, spec=target))
    return _Reference(instance, port=target.result_port, shape=target.result_shape)


def _bind_positional(
    state: _LoweringState, expression: ast.Call, name: str, inputs: NamespaceShape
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
        shape = _expression_type(_bind_expression(state, keyword.value))
        if not isinstance(shape, NamespaceType):
            msg = (
                'spreading copies a whole namespace wire by wire, so only a namespace-typed name spreads; '
                + f'`{label}` is not a namespace; wire its ports one by one instead'
            )
            _reject(state, node=keyword, reason=msg)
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


def _bind_keywords(
    state: _LoweringState, *, name: str, inputs: NamespaceShape, keywords: list[ast.keyword]
) -> Iterator[InputBinding | After]:
    """Bind value and ordering arguments in source order."""
    seen: set[str] = set()
    for keyword in keywords:
        port = keyword.arg
        assert port is not None
        if port in seen:
            msg = 'one port takes one value; ' + f'duplicate input {port!r}; pass it once'
            _reject(state, node=keyword, reason=msg)
        seen.add(port)
        if port == 'after':
            value = keyword.value
            predecessors = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
            for predecessor in predecessors:
                yield After(source=predecessor, predecessor=_bind_expression(state, predecessor))
            continue
        try:
            shape = inputs.select(port)
        except KeyError:
            msg = (
                'calls wire against declared contracts; '
                + f'{port!r} is not an input of {name!r}; check the spelling instead'
            )
            _reject(state, node=keyword, reason=msg)
        yield from _bind_input(state, path=port, expression=keyword.value, shape=shape)


def _missing_required_inputs(
    shape: NamespaceShape, arguments: Mapping[str, InputBinding], prefix: str = ''
) -> list[str]:
    """Check argument coverage without consulting any graph wiring."""
    missing: list[str] = []
    for name, child in shape.fields:
        path = f'{prefix}.{name}' if prefix else name
        binding = arguments.get(path)
        value = binding.value if binding is not None else None
        if isinstance(child, NamespaceShape):
            # A dictionary display binds fields separately, unlike an expression supplying the whole namespace.
            if value is None or isinstance(value, (dict, Literal)):
                missing.extend(_missing_required_inputs(child, arguments, prefix=path))
        elif child.required and value is None:
            missing.append(path)
    return missing


def _wire(
    state: _LoweringState,
    instance: str,
    port: str,
    value: _Value,
    given: dict[str, t.Any],
) -> None:
    """Route a literal, input, or task output into a graph step."""
    if not isinstance(value, _Reference):
        _place(given, port, value)
    elif value.task is None:
        state.inputs.setdefault(value.port, []).append(Route(instance, port=port))
    else:
        state.dependencies.append(Dependency(value.task, target=instance, source_port=value.port, target_port=port))


def _bind_input(state: _LoweringState, *, path: str, expression: ast.expr, shape: Shape) -> Iterator[InputBinding]:
    """Resolve a leaf or expand dictionary syntax for a declared input namespace.

    An explicit `None` means absent unless the contract accepts it, so dropped
    `None` literals read as not provided.
    """
    if isinstance(expression, ast.Constant) and expression.value is None and _drops_none_value(shape):
        yield InputBinding(path=path, value=None)
        return
    if isinstance(expression, ast.Dict) and isinstance(shape, NamespaceShape):
        yield InputBinding(path=path, value={})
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
            yield from _bind_input(state, path=f'{path}.{name}', expression=value, shape=child)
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
        yield InputBinding(path=path, value=checked)
        return
    yield InputBinding(path=path, value=_bind_expression(state, expression, allow_call=True))


def _emit_expression(state: _LoweringState, expression: Expression) -> _Value:
    """Emit only the scheduling boundaries the bound expression needs."""
    if isinstance(expression, Literal):
        # Byte literals use the expression codec, not the captured JSON input mapping.
        return _place_python_expression(state, expression) if isinstance(expression.value, bytes) else expression.value
    if isinstance(expression, BindingReference):
        return state.names[expression.name]
    if isinstance(expression, ProcessCallExpression):
        return _place_process_expression(state, expression)
    if isinstance(expression, FieldSelection):
        parent = _emit_expression(state, expression.parent)
        assert isinstance(parent, _Reference) and isinstance(parent.shape, NamespaceShape)
        return _Reference(parent.task, port=expression.port, shape=input_field(parent.shape, expression.field))
    assert not isinstance(expression, LocalBinding), 'a comprehension variable must stay in its expression'
    return _place_python_expression(state, expression)


def _source_boundary(state: _LoweringState, expression: Expression) -> Shape | None:
    """Find where a value can be absent, without attaching absence to its type."""
    if isinstance(expression, BindingReference):
        shape = state.names[expression.name].shape
        return None if isinstance(shape, LeafType) else shape
    if isinstance(expression, ProcessCallExpression):
        return expression.target.result_shape
    if isinstance(expression, FieldSelection):
        parent = _source_boundary(state, expression.parent)
        assert isinstance(parent, NamespaceShape)
        return input_field(parent, expression.field)
    return None


def _operand_type(state: _LoweringState, expression: Expression) -> ValueType:
    if (boundary := _source_boundary(state, expression)) is not None and not input_guarantees_value(boundary):
        msg = 'an inline operand may be absent; use a value guaranteed to be present.'
        raise GraphTypeCheckError(msg)
    return _expression_type(expression)


def _place_python_expression(
    state: _LoweringState,
    source: PythonOperation
    | PythonUnaryOperation
    | PythonComparison
    | PythonComparisonChain
    | PythonNot
    | PythonBoolean
    | PythonConditional
    | BoundApplication
    | BoundComprehension
    | FormatValue[Expression]
    | MemberAccess[Expression]
    | MemberCall[Expression]
    | Literal,
) -> _Reference:
    """Keep Python operands in the same evaluator and capture results of process calls."""
    instance = _claim_name(state, 'inline')
    inputs: dict[str, ValueType] = {}
    captures: dict[tuple[str | None, str], str] = {}

    def inline(expression: Expression) -> PythonExpression:
        if isinstance(expression, PythonOperation):
            return BinaryOperation(
                operation=expression.operator, left=inline(expression.left), right=inline(expression.right)
            )
        if isinstance(expression, PythonUnaryOperation):
            return UnaryOperation(operation=expression.operator, operand=inline(expression.operand))
        if isinstance(expression, PythonComparison):
            return Comparison(
                operation=expression.operator, left=inline(expression.left), right=inline(expression.right)
            )
        if isinstance(expression, PythonComparisonChain):
            return ComparisonChain(
                operations=expression.operations,
                operands=tuple(inline(operand) for operand in expression.operands),
            )
        if isinstance(expression, PythonNot):
            return NotOperation(operand=inline(expression.operand))
        if isinstance(expression, PythonBoolean):
            return BooleanOperation(
                operation=expression.operator, left=inline(expression.left), right=inline(expression.right)
            )
        if isinstance(expression, PythonConditional):
            return Conditional(
                condition=inline(expression.condition),
                body=inline(expression.body),
                orelse=inline(expression.orelse),
            )
        if isinstance(expression, LocalBinding):
            return Reference(path=expression.slot)
        if isinstance(expression, BoundComprehension):
            body = expression.body
            return Comprehension(
                source=inline(body.source),
                slots=body.slots,
                filters=tuple(inline(item) for item in body.filters),
                key=None if body.key is None else inline(body.key),
                value=inline(body.value),
            )
        if isinstance(expression, BoundApplication):
            return Application(name=expression.name, operands=tuple(inline(item) for item in expression.operands))
        if isinstance(expression, FormatValue):
            return FormatValue(operand=inline(expression.operand), spec=expression.spec)
        if isinstance(expression, MemberCall):
            return MemberCall(
                receiver_type=expression.receiver_type,
                member=expression.member,
                receiver=None if expression.receiver is None else inline(expression.receiver),
                arguments={name: inline(value) for name, value in expression.arguments.items()},
            )
        if isinstance(expression, MemberAccess):
            return MemberAccess(member=expression.member, receiver=inline(expression.receiver))
        if isinstance(expression, Literal):
            return expression
        value = _emit_expression(state, expression)
        assert isinstance(value, _Reference)
        key = (value.task, value.port)
        if key not in captures:
            name = f'operand_{len(inputs)}'
            captures[key] = name
            inputs[name] = value.value_type
            _wire(state, instance, name, value, {})
        return Reference(path=captures[key])

    step = InlineExpression(
        name=instance, expression=inline(source), input_type=NamespaceType(fields=tuple(inputs.items()))
    )
    state.tasks.append(step)
    result_type = step.output_type.select('result')
    assert isinstance(result_type, LeafType)
    return _Reference(instance, port='result', shape=result_type)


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
"""Source spellings of the eager comparisons, shared by single and chained binds."""


def _contains_process_call(expression: Expression) -> bool:
    """Return whether an already-bound expression would dispatch a child process."""
    if isinstance(expression, ProcessCallExpression):
        return True
    if isinstance(expression, FieldSelection):
        return _contains_process_call(expression.parent)
    if isinstance(expression, PythonOperation):
        return _contains_process_call(expression.left) or _contains_process_call(expression.right)
    if isinstance(expression, PythonUnaryOperation):
        return _contains_process_call(expression.operand)
    if isinstance(expression, PythonComparison):
        return _contains_process_call(expression.left) or _contains_process_call(expression.right)
    if isinstance(expression, PythonComparisonChain):
        return any(_contains_process_call(operand) for operand in expression.operands)
    if isinstance(expression, PythonNot):
        return _contains_process_call(expression.operand)
    if isinstance(expression, PythonBoolean):
        return _contains_process_call(expression.left) or _contains_process_call(expression.right)
    if isinstance(expression, PythonConditional):
        return (
            _contains_process_call(expression.condition)
            or _contains_process_call(expression.body)
            or _contains_process_call(expression.orelse)
        )
    if isinstance(expression, BoundComprehension):
        return _contains_process_call(expression.body.source)
    if isinstance(expression, BoundApplication):
        return any(_contains_process_call(item) for item in expression.operands)
    if isinstance(expression, FormatValue):
        return _contains_process_call(expression.operand)
    if isinstance(expression, MemberCall):
        receiver = expression.receiver is not None and _contains_process_call(expression.receiver)
        return bool(receiver) or any(_contains_process_call(value) for value in expression.arguments.values())
    if isinstance(expression, MemberAccess):
        return _contains_process_call(expression.receiver)
    return False


def _require_pure_deferred(state: _LoweringState, node: ast.AST, expression: Expression) -> None:
    """Reject a deferred arm that would speculatively dispatch a child process."""
    if _contains_process_call(expression):
        msg = (
            'deferred inline arms run only when selected, so a call inside one would '
            + 'speculatively dispatch a child process; bind the call on its own line first '
            + 'and use its wire here instead'
        )
        _reject(state, node=node, reason=msg)


def _bind_python_operator(
    state: _LoweringState, source: ast.BinOp | ast.UnaryOp | ast.Compare
) -> PythonOperation | PythonUnaryOperation | PythonComparison | PythonComparisonChain | PythonNot | BoundApplication:
    """Bind binary, unary, comparison, and chained comparison syntax through one binder."""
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
    if isinstance(source, ast.BinOp):
        if isinstance(source.op, ast.MatMult):
            msg = 'matrix multiplication has no inline contract; compute it in a task instead'
            _reject(state, node=source, reason=msg)
        if (operation := binary_operators.get(type(source.op))) is None:
            _reject(state, node=source, reason=_unsupported_reason(source))
        left = _bind_expression(state, source.left, allow_call=True)
        right = _bind_expression(state, source.right, allow_call=True)
        try:
            value_type = infer_arithmetic_type(operation, _operand_type(state, left), _operand_type(state, right))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))
        return PythonOperation(operator=operation, left=left, right=right, value_type=value_type)
    if isinstance(source, ast.UnaryOp):
        if isinstance(source.op, ast.Not):
            operand = _bind_expression(state, source.operand, allow_call=True)
            try:
                value_type = infer_not_type(_operand_type(state, operand))
            except GraphTypeCheckError as exception:
                _reject(state, node=source, reason=str(exception))
            return PythonNot(operand=operand, value_type=value_type)
        unary_operators: dict[type[ast.unaryop], UnaryOperator] = {
            ast.UAdd: UnaryOperator.POS,
            ast.USub: UnaryOperator.NEG,
        }
        if (unary := unary_operators.get(type(source.op))) is None:
            _reject(state, node=source, reason=_unsupported_reason(source))
        operand = _bind_expression(state, source.operand, allow_call=True)
        try:
            value_type = infer_unary_type(unary, _operand_type(state, operand))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))
        return PythonUnaryOperation(operator=unary, operand=operand, value_type=value_type)
    assert isinstance(source, ast.Compare)
    if len(source.ops) == 1 and len(source.comparators) == 1:
        if isinstance(source.ops[0], (ast.In, ast.NotIn)):
            value = _bind_expression(state, source.left, allow_call=True)
            collection = _bind_expression(state, source.comparators[0], allow_call=True)
            check = _bind_application(state, source, 'membership', (value, collection))
            return (
                PythonNot(operand=check, value_type=check.value_type) if isinstance(source.ops[0], ast.NotIn) else check
            )
        if isinstance(source.ops[0], (ast.Is, ast.IsNot)):
            if (member := _bind_enum_test(state, source)) is not None:
                return member
        if (comparison := _COMPARISON_SYNTAX.get(type(source.ops[0]))) is None:
            _reject(state, node=source, reason=_unsupported_reason(source))
        left = _bind_expression(state, source.left, allow_call=True)
        right = _bind_expression(state, source.comparators[0], allow_call=True)
        try:
            value_type = infer_comparison_type(comparison, _operand_type(state, left), _operand_type(state, right))
        except GraphTypeCheckError as exception:
            _reject(state, node=source, reason=str(exception))
        return PythonComparison(operator=comparison, left=left, right=right, value_type=value_type)
    return _bind_chained_comparison(state, source)


def _bind_enum_test(state: _LoweringState, source: ast.Compare) -> BoundApplication | PythonNot | None:
    if (match := _match_member_test(state, source)) is None:
        return None
    operand, operation, (identifier, member) = match
    value = _bind_expression(state, operand, allow_call=True)
    test = _bind_application(state, source, 'enum_test', (value, Literal(value=identifier), Literal(value=member)))
    return test if operation == 'is_member' else PythonNot(operand=test, value_type=test.value_type)


def _bind_chained_comparison(state: _LoweringState, source: ast.Compare) -> PythonComparisonChain:
    """Bind a chain, permitting process calls only in the first two operands."""
    operations: list[ComparisonOperator] = []
    for operation in source.ops:
        if (comparison := _COMPARISON_SYNTAX.get(type(operation))) is None or isinstance(
            operation, (ast.Is, ast.IsNot)
        ):
            msg = 'chained inline comparisons support ordering and equality only; compare two values at a time instead'
            _reject(state, node=source, reason=msg)
        operations.append(comparison)
    operands = tuple(
        _bind_expression(state, operand, allow_call=True) for operand in (source.left, *source.comparators)
    )
    for deferred in operands[2:]:
        _require_pure_deferred(state, source, deferred)
    try:
        types = tuple(_operand_type(state, operand) for operand in operands)
        for index, comparison in enumerate(operations):
            infer_comparison_type(comparison, types[index], types[index + 1])
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return PythonComparisonChain(operations=tuple(operations), operands=operands, value_type=LeafType(types=(bool,)))


def _bind_boolop(state: _LoweringState, source: ast.BoolOp) -> PythonBoolean:
    """Bind `and`/`or` left-associatively, keeping every deferred side pure."""
    operation = BooleanOperator.AND if isinstance(source.op, ast.And) else BooleanOperator.OR
    bound = [_bind_expression(state, value, allow_call=True) for value in source.values]
    try:
        for expression in bound:
            infer_not_type(_operand_type(state, expression))
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    for deferred in bound[1:]:
        _require_pure_deferred(state, source, deferred)
    combined: Expression = bound[0]
    for following in bound[1:]:
        combined = PythonBoolean(operator=operation, left=combined, right=following, value_type=LeafType(types=(bool,)))
    assert isinstance(combined, PythonBoolean)
    return combined


def _bind_ifexp(state: _LoweringState, source: ast.IfExp) -> PythonConditional:
    """Bind a ternary with a possibly impure condition and pure deferred branches."""
    condition = _bind_expression(state, source.test, allow_call=True)
    body = _bind_expression(state, source.body, allow_call=True)
    orelse = _bind_expression(state, source.orelse, allow_call=True)
    _require_pure_deferred(state, source.body, body)
    _require_pure_deferred(state, source.orelse, orelse)
    try:
        value_type = infer_conditional_type(
            _operand_type(state, condition), _operand_type(state, body), _operand_type(state, orelse)
        )
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return PythonConditional(condition=condition, body=body, orelse=orelse, value_type=value_type)


def _bind_application(
    state: _LoweringState, source: ast.expr, name: str, operands: tuple[Expression, ...]
) -> BoundApplication:
    try:
        value_type = operation_spec(name).infer(tuple(_operand_type(state, item) for item in operands))
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return BoundApplication(name=name, operands=operands, value_type=value_type)


def _bind_call_expression(
    state: _LoweringState, source: ast.Call
) -> ProcessCallExpression | MemberCall[Expression] | BoundApplication:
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
            _reject(state, node=source, reason='inline builtins require explicit positional arguments')
        operands = tuple(_bind_expression(state, item, allow_call=True) for item in source.args)
        return _bind_application(state, source, operation, operands)
    if isinstance(source.func, ast.Attribute):
        parent = source.func.value
        if (
            isinstance(parent, ast.Name)
            and parent.id == 'int'
            and parent.id not in state.names
            and parent.id not in state.locals
            and state.definition.function.__globals__.get(parent.id, int) is int
        ):
            return _bind_member_call(state, source, source.func, on_int_type=True)
        split = _split_dotted(source)
        if split is None or (
            split[0] in state.locals
            or (split[0] in state.names and not inspect.ismodule(state.definition.function.__globals__.get(split[0])))
        ):
            return _bind_member_call(state, source, source.func)
    return _bind_process_expression(state, source)


def _bind_member_call(
    state: _LoweringState, source: ast.Call, target: ast.Attribute, *, on_int_type: bool = False
) -> MemberCall[Expression] | BoundApplication:
    receiver = None if on_int_type else _bind_expression(state, target.value, allow_call=True)
    try:
        receiver_value_type = None if receiver is None else _operand_type(state, receiver)
        operation = None if receiver_value_type is None else method_operation(receiver_value_type, target.attr)
        if receiver is not None and operation is not None:
            if source.keywords or any(isinstance(item, ast.Starred) for item in source.args):
                _reject(state, node=source, reason='inline methods require explicit positional arguments')
            operands = (receiver, *(_bind_expression(state, item, allow_call=True) for item in source.args))
            return _bind_application(state, source, operation, operands)
        receiver_type = InlineType.INT if receiver_value_type is None else member_receiver_type(receiver_value_type)
    except GraphTypeCheckError as exception:
        _reject(state, node=target, reason=str(exception))

    member = target.attr
    positional = [_bind_expression(state, value, allow_call=True) for value in source.args]
    keywords: dict[str, Expression] = {}
    for keyword in source.keywords:
        if keyword.arg is None or keyword.arg in keywords:
            _reject(state, node=keyword, reason='inline members need explicit, unique keyword arguments')
        keywords[keyword.arg] = _bind_expression(state, keyword.value, allow_call=True)
    try:
        arguments = bind_member_arguments(
            receiver_type, member, positional, keywords, has_receiver=receiver is not None
        )
        check_member_argument_types(
            receiver_type, member, {name: _operand_type(state, value) for name, value in arguments.items()}
        )
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return MemberCall(receiver_type=receiver_type, member=member, receiver=receiver, arguments=arguments)


def _lower_value(state: _LoweringState, expression: ast.expr, *, allow_call: bool = False) -> _Value:
    """Bind a complete expression before lowering it to a literal or a wire."""
    return _emit_expression(state, _bind_expression(state, expression, allow_call=allow_call))


def _bind_fstring(state: _LoweringState, source: ast.JoinedStr) -> Expression:
    """Bind interpolation operands exactly as in other expression contexts."""
    parts: list[Expression] = []
    for item_node in source.values:
        if isinstance(item_node, ast.Constant) and isinstance(item_node.value, str):
            parts.append(Literal(value=item_node.value))
            continue
        assert isinstance(item_node, ast.FormattedValue)
        if item_node.conversion != -1:
            _reject(state, node=item_node, reason='inline formatting does not support conversion flags')
        spec = ''
        if item_node.format_spec is not None:
            assert isinstance(item_node.format_spec, ast.JoinedStr)
            for item in item_node.format_spec.values:
                if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                    _reject(state, node=item_node, reason='inline formatting needs a literal format spec')
                spec += item.value
        operand = _bind_expression(state, item_node.value, allow_call=True)
        try:
            check_format_type(spec, _operand_type(state, operand))
        except GraphTypeCheckError as exception:
            _reject(state, node=item_node, reason=str(exception))
        parts.append(FormatValue(operand=operand, spec=spec))
    result: Expression = parts[0] if parts else Literal(value='')
    for part in parts[1:]:
        result = PythonOperation(
            operator=BinaryOperator.ADD, left=result, right=part, value_type=LeafType(types=(str,))
        )
    return result


def _bind_expression(state: _LoweringState, expression: ast.expr, *, allow_call: bool = False) -> Expression:
    """Build a typed source expression without placing any steps in the enclosing graph."""
    if allow_call and isinstance(expression, ast.Call):
        return _bind_call_expression(state, expression)
    if isinstance(expression, (ast.BinOp, ast.Compare)):
        return _bind_python_operator(state, expression)
    if isinstance(expression, ast.BoolOp):
        return _bind_boolop(state, expression)
    if isinstance(expression, ast.IfExp):
        return _bind_ifexp(state, expression)
    if isinstance(expression, ast.JoinedStr):
        return _bind_fstring(state, expression)
    if isinstance(expression, ast.UnaryOp):
        try:
            folded: object = ast.literal_eval(expression)
        except (ValueError, TypeError, SyntaxError):
            return _bind_python_operator(state, expression)
        if folded is None or isinstance(folded, (int, float, str, bool, bytes)):
            try:
                return Literal(value=folded)
            except GraphTypeCheckError:
                msg = (
                    'literals are saved with the graph, which only holds finite values; '
                    + 'inline numbers must be finite; compute non-finite values in tasks instead'
                )
                _reject(state, node=expression, reason=msg)
        return _bind_python_operator(state, expression)
    if isinstance(expression, ast.Name):
        if expression.id in state.locals:
            return state.locals[expression.id]
        if expression.id not in state.names:
            msg = (
                'names only exist after a call or an input introduces them; '
                + f'{expression.id!r} is not known here; assign it on an earlier line instead'
            )
            _reject(state, node=expression, reason=msg)
        return BindingReference(name=expression.id, value_type=state.names[expression.id].value_type)
    if isinstance(expression, ast.Attribute):
        return _bind_field(state, expression.value, expression.attr, expression, allow_call=allow_call)
    if isinstance(expression, ast.Subscript):
        return _bind_subscript(state, expression, allow_call=allow_call)
    if isinstance(expression, (ast.List, ast.Dict)):
        return _bind_display(state, expression, allow_call=allow_call)
    if isinstance(expression, (ast.ListComp, ast.DictComp)):
        return _bind_comprehension(state, expression)
    if isinstance(expression, (ast.Constant, ast.UnaryOp)):
        try:
            value = ast.literal_eval(expression)
        except (ValueError, TypeError):
            _reject(state, node=expression, reason=_unsupported_reason(expression))
        if value is None or isinstance(value, (int, float, str, bool, bytes)):
            try:
                return Literal(value=value)
            except GraphTypeCheckError:
                msg = (
                    'literals are saved with the graph, which only holds finite values; '
                    + 'inline numbers must be finite; compute non-finite values in tasks instead'
                )
                _reject(state, node=expression, reason=msg)
    _reject(state, node=expression, reason=_unsupported_reason(expression))


def _unsupported_reason(expression: ast.expr) -> str:
    """Explain one unsupported expression with its working alternative."""
    for kinds, guidance in _VALUE_REJECTIONS.items():
        if isinstance(expression, kinds):
            return guidance
    return 'put this calculation in a task instead'


def _bind_field(state: _LoweringState, parent: ast.expr, attr: str, node: ast.AST, *, allow_call: bool) -> Expression:
    """Check a field against the source expression's contract before it is placed."""
    expression = _bind_expression(state, parent, allow_call=allow_call)
    return _select_bound_field(state, expression, attr, node)


def _bind_comprehension(state: _LoweringState, source: ast.ListComp | ast.DictComp) -> BoundComprehension:
    if len(source.generators) != 1 or source.generators[0].is_async:
        _reject(state, node=source, reason='inline comprehensions support one synchronous iteration source')
    generator = source.generators[0]
    iterable = _bind_expression(state, generator.iter, allow_call=True)
    target = generator.target
    targets = target.elts if isinstance(target, ast.Tuple) else [target]
    if not all(isinstance(item, ast.Name) for item in targets):
        _reject(state, node=target, reason='inline comprehension targets must be plain names')
    names = [item.id for item in targets if isinstance(item, ast.Name)]
    try:
        types = iteration_types(_operand_type(state, iterable))
    except GraphTypeCheckError as exception:
        _reject(state, node=generator.iter, reason=str(exception))
    if len(types) != len(names) or len(set(names)) != len(names):
        _reject(state, node=target, reason='inline comprehension targets must match the iteration member shape')
    slots = tuple(f'local_{source.lineno}_{source.col_offset}_{index}' for index in range(len(names)))
    bindings = {
        name: LocalBinding(slot=slot, value_type=kind) for name, slot, kind in zip(names, slots, types, strict=True)
    }
    local = replace(state, locals={**state.locals, **bindings})

    def pure(node: ast.expr) -> Expression:
        value = _bind_expression(local, node, allow_call=True)
        _require_pure_deferred(state, node, value)
        return value

    filters = tuple(pure(item) for item in generator.ifs)
    key = pure(source.key) if isinstance(source, ast.DictComp) else None
    value = pure(source.elt if isinstance(source, ast.ListComp) else source.value)
    try:
        for predicate in filters:
            infer_not_type(_operand_type(local, predicate))
        value_type = comprehension_result(
            _operand_type(local, value), None if key is None else _operand_type(local, key)
        )
    except GraphTypeCheckError as exception:
        _reject(state, node=source, reason=str(exception))
    return BoundComprehension(
        body=Comprehension(source=iterable, slots=slots, filters=filters, key=key, value=value),
        value_type=value_type,
    )


def _bind_display(state: _LoweringState, source: ast.List | ast.Dict, *, allow_call: bool) -> BoundApplication:
    if isinstance(source, ast.List):
        name = 'list_display'
        nodes = source.elts
    else:
        name = 'dict_display'
        nodes = []
        for key, value in zip(source.keys, source.values, strict=True):
            if key is None:
                _reject(state, node=source, reason='inline dict displays do not support unpacking')
            nodes.extend((key, value))
    operands = tuple(_bind_expression(state, item, allow_call=allow_call) for item in nodes)
    return _bind_application(state, source, name, operands)


def _bind_subscript(state: _LoweringState, source: ast.Subscript, *, allow_call: bool) -> Expression:
    receiver = _bind_expression(state, source.value, allow_call=allow_call)
    selector = source.slice
    if isinstance(selector, ast.Constant) and isinstance(selector.value, str):
        kind = _expression_type(receiver)
        if isinstance(kind, NamespaceType) or (not kind.element and not (kind.types and dict in kind.types)):
            return _select_bound_field(state, receiver, selector.value, source)
    if isinstance(selector, ast.Slice):
        bounds = tuple(
            Literal(value=None) if bound is None else _bind_expression(state, bound, allow_call=allow_call)
            for bound in (selector.lower, selector.upper, selector.step)
        )
        return _bind_application(state, source, 'slice', (receiver, *bounds))
    index = _bind_expression(state, selector, allow_call=allow_call)
    return _bind_application(state, source, 'index', (receiver, index))


def _select_bound_field(state: _LoweringState, expression: Expression, attr: str, node: ast.AST) -> Expression:
    if isinstance(expression, BindingReference):
        port = state.names[expression.name].port
    elif isinstance(expression, FieldSelection):
        port = expression.port
    elif isinstance(expression, ProcessCallExpression):
        port = expression.target.result_port
    else:
        port = 'result'
    value_type = _expression_type(expression)
    if not isinstance(value_type, NamespaceType):
        graph_input = isinstance(expression, BindingReference) and state.names[expression.name].task is None
        if port == attr and not graph_input and not isinstance(expression, Literal):
            return expression
        if isinstance(node, ast.Attribute) and isinstance(value_type, LeafType):
            if (operation := projection_operation(value_type, attr)) is not None:
                return _bind_application(state, node, operation, (expression,))
        if isinstance(node, ast.Attribute) and attr in INT_PROPERTIES:
            try:
                receiver_type = member_receiver_type(_operand_type(state, expression))
            except GraphTypeCheckError as exception:
                _reject(state, node=node, reason=str(exception))
            if receiver_type is not InlineType.INT:
                msg = 'inline member calls require a receiver with a supported builtin type (currently int).'
                _reject(state, node=node, reason=msg)
            return MemberAccess(member=attr, receiver=expression)
        if isinstance(expression, Literal):
            msg = (
                'field selection starts from a wire with declared fields; '
                + 'pick a task output or an input group instead'
            )
            _reject(state, node=node, reason=msg)
        msg = 'a single stored value has no fields to select; use the value directly instead'
        _reject(state, node=node, reason=msg)
    path = f'{port}.{attr}' if port else attr
    try:
        field_type = value_type.select(attr)
    except KeyError:
        msg = (
            'selection follows the declared inputs and outputs; '
            + f'{path!r} is not a declared field; check the spelling instead'
        )
        _reject(state, node=node, reason=msg)
    return FieldSelection(parent=expression, field=attr, port=path, value_type=field_type)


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
