###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Opt-in Python-block experiment; not the default graph compiler."""

from __future__ import annotations

import ast
import builtins
import inspect
import os
import symtable
import textwrap
import typing as t
from collections.abc import Callable, Mapping, Sequence
from types import GenericAlias

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.lang import override
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Dependency,
    Endpoint,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OrderDependency,
    PythonBlock,
    Source,
    StepId,
    TaskCall,
    TaskIR,
    output_binding_at,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    declaration_for_annotation,
    required_declaration,
    stored_declaration,
)
from aiida.engine.processes.graphs.tasks import FunctionTaskHandle
from aiida.engine.processes.graphs.typecheck import collect_static_check
from aiida.engine.processes.graphs.unrecorded import UnrecordedGraphProcess, unrecorded_launch_inputs
from aiida.engine.processes.graphs.validate import validate_process_boundary

P = t.ParamSpec('P')
R = t.TypeVar('R')
_SCALARS = (bool, int, float, str)


def _reject(detail: str) -> t.NoReturn:
    msg = f'Experimental Python blocks: {detail}'
    raise GraphLanguageError(msg)


def _names(nodes: Sequence[ast.stmt], context: type[ast.expr_context]) -> set[str]:
    names = {
        item.id
        for node in nodes
        for item in ast.walk(node)
        if isinstance(item, ast.Name) and isinstance(item.ctx, context)
    }
    if context is ast.Load:
        names.update(
            item.target.id
            for node in nodes
            for item in ast.walk(node)
            if isinstance(item, ast.AugAssign) and isinstance(item.target, ast.Name)
        )
    return names


def _global_reads(table: symtable.SymbolTable) -> set[str]:
    names = {symbol.get_name() for symbol in table.get_symbols() if symbol.is_global() and symbol.is_referenced()}
    for child in table.get_children():
        names.update(_global_reads(child))
    return names


def _function_block_source(body: str, *, name: str, reads: set[str], writes: set[str]) -> str:
    # A function scope preserves unbound-local errors and block-local closures;
    # module-level exec would silently read shadowed values from module globals.
    parameters = ', '.join(sorted(reads))
    results = ', '.join(sorted(writes))
    returned = f'({results},)' if writes else '()'
    invocation = f'{name}({parameters})'
    assignment = f'{returned} = {invocation}' if writes else invocation
    return f'def {name}({parameters}):\n{textwrap.indent(body, "    ")}\n    return {returned}\n{assignment}'


@t.final
class PythonBlockGraphHandle(GraphHandle[P, R]):
    """Provisional graph handle compiling ordinary Python between explicit calls.

    Live scalar or builtin list/dict locals need annotations. Module globals/helpers must remain
    importable and unchanged for restoration. No Python frame is persisted.
    """

    def __init__(self, function: Callable[P, R]) -> None:
        super().__init__(function)
        self._compiling: bool = False

    @override
    def build(
        self, *, strict: bool = False, config_file: str | os.PathLike[str] | None = None
    ) -> PythonBlockGraphHandle[P, R]:
        """Validate and compile an immutable declaration once, without running its body.

        The compiled template stays private; chain the handle instead of reading `GraphIR`.
        Boundary and structural checks always run. Static type checking runs `mypy`
        in-process when it is installed, inferring live-local types so only genuinely
        uninferable locals still require explicit annotations.

        :param strict: reject unknown static types feeding a port as a build error.
        :param config_file: `mypy` configuration file, overriding the option and discovery.
        :raises GraphLanguageError: if the declaration violates a boundary or language rule.
        :raises GraphTypeCheckError: if static checking fails or reports an error, including
            an unknown static type feeding a port in `strict` mode.

        Only a completely successful checker/build result is cached. Source,
        dependencies, annotations, and checker configuration must remain unchanged
        for this handle's lifetime; make a new declaration handle after edits.
        """
        return self._build(strict=strict, config_file=config_file)

    def validate(self, *, strict: bool = False, config_file: str | os.PathLike[str] | None = None) -> None:
        """Validate the declaration used by build and every launch.

        Boundary and structural checks always run. Static type checking of the declaring
        module runs `mypy` in-process when it is installed.

        :param strict: reject unknown static types feeding a port as a build error.
        :param config_file: `mypy` configuration file, overriding the option and discovery.
        :raises GraphLanguageError: if the declaration violates a boundary or language rule.
        :raises GraphTypeCheckError: if static checking fails or reports an error.
        """
        _ = self._build(strict=strict, config_file=config_file)

    def _build(self, *, strict: bool, config_file: str | os.PathLike[str] | None) -> PythonBlockGraphHandle[P, R]:
        if not isinstance(strict, bool):
            msg = f'`strict` must be a boolean, got {strict!r}.'  # type: ignore[unreachable]
            raise GraphTypeCheckError(msg)
        if config_file is not None and not isinstance(config_file, (str, os.PathLike)):
            msg = f'`config_file` must be a path, got {config_file!r}.'  # type: ignore[unreachable]
            raise GraphTypeCheckError(msg)
        if self._compiling:
            _reject('recursive graph calls are not supported.')
        if self._template is not None:
            if strict:
                _check_strict_unknown(self._template)
            return self
        self._compiling = True
        try:
            # Collect `mypy` diagnostics and inferred types without reporting them yet, so
            # tier-1 language errors keep their precedence over static ones.
            static = collect_static_check(self.function, config_file=config_file)
            # Boundary checks need no external tool and run in milliseconds.
            template = _compile_blocks(self.function, inferred=static.seeds)
            if static.error is not None:
                raise static.error
            if any(not isinstance(step, PythonBlock) for step in template.steps):
                validate_process_boundary(template)
            if strict:
                _check_strict_unknown(template)
            self._template = template
        finally:
            self._compiling = False
        return self

    @property
    def execution_process_class(self) -> type[UnrecordedGraphProcess]:
        """Return the unrecorded process class for explicit capability selection."""
        return UnrecordedGraphProcess

    def get_execution_inputs(self, **inputs: t.Any) -> dict[str, object]:
        """Validate a pure native graph invocation without creating scientific nodes."""
        metadata = inputs.pop('metadata', {})
        if metadata != {'store_provenance': False}:
            _reject('native graph metadata currently accepts only `store_provenance=False`.')
        runtime_config = inputs.pop('runtime_config', {})
        if not isinstance(runtime_config, Mapping):
            _reject('`runtime_config` must be a mapping.')
        if runtime_config:
            _reject('pure native graphs have no child placements to configure in `runtime_config`.')
        graph = self._require_template()
        bound = inspect.signature(self.function).bind(**inputs)
        return unrecorded_launch_inputs(graph, bound.arguments)

    @override
    def get_launch_inputs(self, **inputs: t.Any) -> dict[str, t.Any]:
        """Keep recorded output invariants; native launches use the execution adapter."""
        graph = self._require_template()
        if all(isinstance(step, PythonBlock) for step in graph.steps):
            _reject(
                'return an existing task-created node in a recorded graph; '
                'select `metadata={"store_provenance": False}` for a pure native graph.'
            )
        return super().get_launch_inputs(**inputs)


def _walk_templates(template: GraphIR) -> t.Iterator[GraphIR]:
    """Yield a template and every nested region or subgraph body it contains."""
    yield template
    for step in template.steps:
        if isinstance(step, BranchControl):
            yield from _walk_templates(step.body)
            yield from _walk_templates(step.otherwise)
        elif isinstance(step, LoopControl):
            yield from _walk_templates(step.body)
        elif isinstance(step, GraphCall):
            yield from _walk_templates(step.body)


def _check_strict_output(graph: GraphIR, tree: t.Any, context: str) -> None:
    """Reject graph outputs whose static type is unknown in `strict` mode."""
    if isinstance(tree, dict):
        for name, child in tree.items():
            _check_strict_output(graph, child, f'{context}.{name}')
        return
    if tree.step is None:
        return
    origin = output_binding_at(graph.step(tree.step), tree.port)
    if isinstance(origin, (LeafPortDeclaration, LeafType)) and origin.types is None:
        msg = (
            f'{context} has incompatible types: an undeclared type cannot feed a declared port; '
            'annotate the live local or drop `strict=True`.'
        )
        raise GraphTypeCheckError(msg)


def _check_strict_unknown(template: GraphIR) -> None:
    """Reject unknown static types feeding a port, mirroring compiled-graph strictness."""
    for graph in _walk_templates(template):
        for edge in graph.dependencies:
            if not isinstance(edge, Dependency) or edge.source is Source.GRAPH_INPUT:
                continue
            origin = output_binding_at(graph.step(edge.source), edge.source_port)
            if isinstance(origin, (LeafPortDeclaration, LeafType)) and origin.types is None:
                source = graph.step(edge.source)
                target = graph.step(edge.target)
                context = f'dependency `{source.name}.{edge.source_port}` to `{target.name}.{edge.target_port}`'
                msg = (
                    f'{context} has incompatible types: an undeclared type cannot feed a declared port; '
                    'annotate the live local or drop `strict=True`.'
                )
                raise GraphTypeCheckError(msg)
        for name, tree in graph.outputs.items():
            _check_strict_output(graph, tree, f'graph output `{name}`')


def python_block_graph(function: Callable[P, R]) -> PythonBlockGraphHandle[P, R]:
    """Opt into the provisional block compiler.

    :param function: module-level, fully annotated graph declaration.
    :return: a launchable handle; decoration never runs the body.
    """
    return PythonBlockGraphHandle(function)


@t.overload
def graph(function: Callable[P, R]) -> PythonBlockGraphHandle[P, R]: ...


@t.overload
def graph(function: None = None) -> Callable[[Callable[P, R]], PythonBlockGraphHandle[P, R]]: ...


def graph(function: Callable[..., t.Any] | None = None, *, helper: bool = False) -> t.Any:
    """Declare a graph compiled as ordinary Python blocks between explicit task boundaries.

    The body is never executed at decoration time: tracked calls and control
    flow containing them lower to orchestration, and the intervening code runs
    as atomic Python blocks. A graph is launched like any other process, by
    passing it to ``run`` or ``submit``.

    :param function: the function to decorate.
    :param helper: rejected; graphs always run as processes. Use
        ``@task(helper=True)`` on a task function for a plain helper computation.
    :return: a launchable handle; decoration never runs the body.
    """
    if helper:
        msg: str = (
            'graphs always run as processes; use `@task(helper=True)` on a task function '
            'for a plain helper computation, or drop `helper=True` from `@graph`.'
        )
        raise GraphTypeCheckError(msg)

    def decorate(target: Callable[P, R]) -> PythonBlockGraphHandle[P, R]:
        """Wrap the graph function without executing its body."""
        return PythonBlockGraphHandle(target)

    if function is not None:
        return decorate(function)

    return decorate


@t.final
class _BlockCompiler:
    """Own the live bindings and sequential dependency chain for one source body."""

    def __init__(self, function: Callable[..., t.Any]) -> None:
        self.function: Callable[..., t.Any] = function
        self.hints: dict[str, t.Any] = t.get_type_hints(function)
        self.bindings: dict[str, Endpoint] = {}
        self.types: dict[str, object] = {}
        self.steps: list[GraphStep] = []
        self.edges: list[Dependency | OrderDependency] = []
        self.inputs = PortNamespaceDeclaration()
        self.locals: set[str] = set()
        self.condition_index: int = 0

    def append(self, step: GraphStep) -> None:
        if self.steps:
            self.edges.append(OrderDependency(source=self.steps[-1].id, target=step.id))
        self.steps.append(step)

    def wire(self, name: str, step: StepId, port: str) -> None:
        if name not in self.bindings:
            _reject(f'boundary input `{name}` is not a live binding; assign it in a preceding block.')
        endpoint = self.bindings[name]
        self.edges.append(
            Dependency(
                Source.GRAPH_INPUT if endpoint.step is None else endpoint.step,
                step,
                endpoint.port,
                port,
            )
        )

    def block(self, body: list[ast.stmt], future: Sequence[ast.stmt]) -> None:
        if not body:
            return
        step_id = StepId(len(self.steps))
        source = ast.unparse(ast.Module(body=body, type_ignores=[]))
        table = symtable.symtable(source, '<python-block>', 'exec')
        symbols = table.get_symbols()
        assigned = {symbol.get_name() for symbol in symbols if symbol.is_assigned() or symbol.is_imported()}
        required = _global_reads(table) - assigned
        missing = (required & self.locals) - self.bindings.keys()
        if missing:
            _reject(f'local `{sorted(missing)[0]}` is not bound on every preceding path.')
        reads = _names(body, ast.Load) & self.bindings.keys()
        writes = {symbol.get_name() for symbol in symbols if symbol.is_assigned()} & _names(future, ast.Load)
        self.types.update(_state_annotations(body))
        for name in sorted(writes):
            if name not in self.types:
                _reject(
                    f'live local `{name}` needs an explicit supported state annotation '
                    '(bool/int/float/str, list[T], dict[str, T]).'
                )
        inputs = PortNamespaceDeclaration(
            fields=tuple((name, declaration_for_annotation(self.types[name])) for name in sorted(reads))
        )
        outputs = PortNamespaceDeclaration(
            fields=tuple((name, declaration_for_annotation(self.types[name])) for name in sorted(writes))
        )
        name = f'python_block_impl_{step_id}'
        while name in self.locals or name in self.function.__globals__:
            name += '_scope'
        source = _function_block_source(source, name=name, reads=reads, writes=writes)
        _ = compile(source, '<python-block>', 'exec')
        for name in sorted(reads):
            self.wire(name, step_id, name)
        self.append(
            PythonBlock(
                id=step_id,
                name=f'python_block_{step_id}',
                source=source,
                module=self.function.__module__,
                input_type=inputs,
                output_declaration=outputs,
            )
        )
        for name in sorted(writes):
            self.bindings[name] = Endpoint(name, step_id)

    def boundary(
        self,
        statement: ast.Assign | ast.AnnAssign,
        call: ast.Call,
        handle: FunctionTaskHandle[..., t.Any] | PythonBlockGraphHandle[..., t.Any],
    ) -> None:
        target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
        if not isinstance(target, ast.Name) or (isinstance(statement, ast.Assign) and len(statement.targets) != 1):
            _reject('task results require a single name assignment.')
        result_type = _boundary_result_type(handle)
        keywords = self.arguments(call, handle)
        step_id = StepId(len(self.steps))
        for port, name in keywords:
            self.wire(name, step_id, port)
        step: TaskCall | GraphCall
        if isinstance(handle, PythonBlockGraphHandle):
            step = GraphCall(id=step_id, name=f'{handle.function.__name__}_{step_id}', body=handle._require_template())
        else:
            step = TaskCall(
                id=step_id, name=f'{handle.process_class.__name__}_{step_id}', spec=TaskIR.from_process(handle)
            )
        self.append(step)
        self.bindings[target.id] = Endpoint(
            step.body.result_port if isinstance(step, GraphCall) else step.result_port, step_id
        )
        self.types[target.id] = result_type

    def arguments(
        self, call: ast.Call, handle: FunctionTaskHandle[..., t.Any] | PythonBlockGraphHandle[..., t.Any]
    ) -> list[tuple[str, str]]:
        if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
            _reject('starred task/graph arguments are not supported.')
        if any(isinstance(node, ast.NamedExpr) for node in ast.walk(call)):
            _reject('assignment expressions in task/graph arguments are not supported.')
        try:
            bound = inspect.signature(handle).bind(
                *call.args, **{t.cast(str, kw.arg): kw.value for kw in call.keywords}
            )
        except TypeError as exception:
            _reject(f'invalid arguments to `{ast.unparse(call.func)}`: {exception}')
        hints = t.get_type_hints(inspect.unwrap(handle))
        values = t.cast(dict[str, ast.expr], bound.arguments)
        parameters = {id(value): name for name, value in values.items()}
        names: dict[int, str] = {}
        statements: list[ast.stmt] = []
        for value in [*call.args, *(kw.value for kw in call.keywords)]:
            assert isinstance(value, ast.expr)
            if isinstance(value, ast.Name):
                names[id(value)] = value.id
                continue
            name = f'python_block_argument_{len(self.locals)}'
            while name in self.locals:
                name += '_value'
            self.locals.add(name)
            names[id(value)] = name
            statements.append(
                ast.fix_missing_locations(
                    ast.AnnAssign(
                        target=ast.Name(id=name, ctx=ast.Store()),
                        annotation=ast.Name(id=hints[parameters[id(value)]].__name__, ctx=ast.Load()),
                        value=value,
                        simple=1,
                    )
                )
            )
        uses = [ast.Expr(value=ast.Name(id=name, ctx=ast.Load())) for name in names.values()]
        self.block(statements, uses)
        return [(port, names[id(value)]) for port, value in values.items()]

    def declaration(self, name: str) -> PortDeclaration:
        endpoint = self.bindings[name]
        if endpoint.step is None:
            return self.inputs.select(endpoint.port)
        declaration = output_binding_at(self.steps[endpoint.step], endpoint.port)
        if isinstance(declaration, (LeafType, NamespaceType)):
            declaration = required_declaration(declaration)
        assert isinstance(declaration, (PortNamespaceDeclaration, LeafPortDeclaration))
        return declaration

    def region(self, body: list[ast.stmt], outputs: set[str]) -> GraphIR:
        child = _BlockCompiler(self.function)
        child.types = self.types.copy()
        child.locals = self.locals.copy()
        child.inputs = PortNamespaceDeclaration(
            fields=tuple((name, self.declaration(name)) for name in sorted(self.bindings))
        )
        child.bindings = {name: Endpoint(name) for name in self.bindings}
        future = [ast.Expr(value=ast.Name(id=name, ctx=ast.Load())) for name in sorted(outputs)]
        _compile_body(child, body, future)
        missing = outputs - child.bindings.keys()
        if missing:
            _reject(f'local `{sorted(missing)[0]}` is not bound on every preceding path.')
        for name in outputs:
            self.types[name] = child.types[name]
        return GraphIR(
            steps=tuple(child.steps),
            input_declaration=child.inputs,
            dependencies=tuple(child.edges),
            outputs={name: child.bindings[name] for name in sorted(outputs)},
        )

    def condition(self, test: ast.expr, future: Sequence[ast.stmt]) -> tuple[str, ast.AnnAssign]:
        name = f'python_block_condition_{self.condition_index}'
        while name in self.locals:
            self.condition_index += 1
            name = f'python_block_condition_{self.condition_index}'
        self.condition_index += 1
        self.locals.add(name)
        assignment = ast.AnnAssign(
            target=ast.Name(id=name, ctx=ast.Store()),
            annotation=ast.Name(id='bool', ctx=ast.Load()),
            value=ast.UnaryOp(op=ast.Not(), operand=ast.UnaryOp(op=ast.Not(), operand=test)),
            simple=1,
        )
        _ = ast.fix_missing_locations(assignment)
        use = ast.Expr(value=ast.Name(id=name, ctx=ast.Load()))
        self.block([assignment], [*future, use])
        return name, assignment

    def control(self, statement: ast.If | ast.While, future: Sequence[ast.stmt]) -> None:
        _validate_statement(ast.Expr(value=statement.test), None, self.function.__globals__)
        condition, update = self.condition(statement.test, [statement, *future])
        assigned = _names([statement], ast.Store)
        if isinstance(statement, ast.If):
            outputs = assigned & _names(future, ast.Load)
            body = self.region(statement.body, outputs)
            otherwise = self.region(statement.orelse, outputs)
            step_id = StepId(len(self.steps))
            step: BranchControl | LoopControl = BranchControl(
                id=step_id,
                name=f'branch_{step_id}',
                body=body,
                otherwise=otherwise,
                predicate=self.bindings[condition],
            )
        else:
            if statement.orelse:
                _reject('boundary-crossing while/else is not supported.')
            outputs = (self.bindings.keys() & (_names([statement], ast.Load) | _names(future, ast.Load))) | {condition}
            missing = (assigned & _names(future, ast.Load)) - self.bindings.keys()
            if missing:
                _reject(f'loop-carried local `{sorted(missing)[0]}` needs a binding before the loop (zero iterations).')
            initial = PortNamespaceDeclaration(fields=tuple((name, self.declaration(name)) for name in sorted(outputs)))
            body = self.region([*statement.body, update], outputs)
            step_id = StepId(len(self.steps))
            step = LoopControl(
                id=step_id,
                name=f'loop_{step_id}',
                body=body,
                initial_state=initial,
                condition_port=condition,
            )
        for name, _ in body.input_declaration.fields:
            self.wire(name, step_id, name)
        self.append(step)
        for name in outputs:
            self.bindings[name] = Endpoint(name, step_id)


def _block_local_jumps(statement: ast.stmt) -> set[ast.Break | ast.Continue]:
    return {
        jump
        for loop in ast.walk(statement)
        if isinstance(loop, (ast.For, ast.While))
        for jump in ast.walk(loop)
        if isinstance(jump, (ast.Break, ast.Continue))
    }


def _validate_statement(statement: ast.stmt, boundary: ast.expr | None, namespace: dict[str, t.Any]) -> None:
    local_jumps = _block_local_jumps(statement)
    for node in ast.walk(statement):
        if isinstance(node, (ast.Break, ast.Continue)) and node not in local_jumps:
            _reject(f'unsupported statement `{type(node).__name__}` across a boundary.')
        if type(node).__name__ == 'TryStar':
            _reject('exception groups and try/finally are not supported in this slice.')
        if isinstance(
            node,
            (
                ast.Try,
                ast.With,
                ast.AsyncWith,
                ast.AsyncFor,
                ast.Global,
                ast.Nonlocal,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.Return,
                ast.Yield,
                ast.YieldFrom,
                ast.Await,
                ast.Delete,
            ),
        ):
            _reject(
                f'unsupported statement `{type(node).__name__}`; '
                'abrupt control and exception handling across boundaries are not supported.'
            )
        if isinstance(node, ast.Call):
            _validate_call(node, boundary, namespace)


def _state_annotation(node: ast.expr) -> object | None:
    match node:
        case ast.Name(id=name):
            annotation = getattr(builtins, name, None)
            return annotation if annotation in _SCALARS else None
        case ast.Subscript(value=ast.Name(id='list'), slice=member_node):
            member = _state_annotation(member_node)
            return GenericAlias(list, member) if member is not None else None
        case ast.Subscript(value=ast.Name(id='dict'), slice=ast.Tuple(elts=[ast.Name(id='str'), member_node])):
            member = _state_annotation(member_node)
            return GenericAlias(dict, (str, member)) if member is not None else None
        case _:
            return None


def _state_annotations(body: Sequence[ast.stmt]) -> dict[str, object]:
    annotations: dict[str, object] = {}
    for node in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        annotation = _state_annotation(node.annotation)
        if annotation is not None:
            annotations[node.target.id] = annotation
    return annotations


def _boundary_result_type(handle: FunctionTaskHandle[..., t.Any] | PythonBlockGraphHandle[..., t.Any]) -> type:
    hints = t.get_type_hints(inspect.unwrap(handle))
    if any(
        parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in inspect.signature(handle).parameters.values()
    ):
        _reject('variadic task/graph boundaries are not supported.')
    if any(name not in hints for name in (*inspect.signature(handle).parameters, 'return')):
        _reject('task boundaries require all parameter and return annotations.')
    if any(hint not in _SCALARS for hint in hints.values()) or (
        isinstance(handle, FunctionTaskHandle) and handle.helper
    ):
        _reject('this first slice supports only scalar, non-helper function tasks.')
    return hints['return']


def _validate_call(node: ast.Call, boundary: ast.expr | None, namespace: dict[str, t.Any]) -> None:
    if not isinstance(node.func, ast.Name):
        return
    if node.func.id in ('locals', 'globals', 'eval', 'exec'):
        _reject('dynamic scope inspection/evaluation is not supported inside blocks.')
    callee = namespace.get(node.func.id)
    if isinstance(callee, (FunctionTaskHandle, GraphHandle)) and node is not boundary:
        _reject('tracked calls must be top-level assignments, not nested expressions or control flow.')


def _graph_inputs(compiler: _BlockCompiler) -> PortNamespaceDeclaration:
    fields: list[tuple[str, PortDeclaration]] = []
    for name, parameter in inspect.signature(compiler.function).parameters.items():
        if (
            compiler.hints.get(name) not in _SCALARS
            or parameter.default is not inspect.Parameter.empty
            or parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ):
            _reject('graph parameters require scalar annotations and no defaults in this slice.')
        fields.append((name, declaration_for_annotation(compiler.hints[name])))
        compiler.bindings[name] = Endpoint(name)
        compiler.types[name] = compiler.hints[name]
    if compiler.hints.get('return') not in _SCALARS:
        _reject('the graph return boundary requires a scalar annotation.')
    compiler.inputs = PortNamespaceDeclaration(fields=tuple(fields))
    return compiler.inputs


def _boundary_assignment(
    statement: ast.stmt, namespace: dict[str, t.Any]
) -> tuple[ast.Call, FunctionTaskHandle[..., t.Any] | PythonBlockGraphHandle[..., t.Any]] | None:
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return None
    call = statement.value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    handle = namespace.get(call.func.id)
    if not isinstance(handle, (FunctionTaskHandle, PythonBlockGraphHandle)):
        return None
    return call, handle


def _contains_tracked(statement: ast.stmt, namespace: dict[str, t.Any]) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and isinstance(namespace.get(node.func.id), (FunctionTaskHandle, GraphHandle))
        for node in ast.walk(statement)
    )


def _compile_body(compiler: _BlockCompiler, body: list[ast.stmt], future: Sequence[ast.stmt]) -> None:
    pending: list[ast.stmt] = []
    for index, statement in enumerate(body):
        remaining = [*body[index + 1 :], *future]
        if isinstance(statement, (ast.If, ast.While)) and _contains_tracked(statement, compiler.function.__globals__):
            compiler.block(pending, [statement, *remaining])
            pending = []
            compiler.control(statement, remaining)
            continue
        boundary = _boundary_assignment(statement, compiler.function.__globals__)
        _validate_statement(statement, boundary[0] if boundary is not None else None, compiler.function.__globals__)
        if boundary is None:
            pending.append(statement)
            continue
        compiler.block(pending, [statement, *remaining])
        pending = []
        assert isinstance(statement, (ast.Assign, ast.AnnAssign))
        compiler.boundary(statement, boundary[0], boundary[1])
    compiler.block(pending, future)


def _compile_blocks(function: Callable[..., t.Any], *, inferred: Mapping[str, object] | None = None) -> GraphIR:
    """Compile a graph declaration into an immutable template.

    :param inferred: live-local annotations inferred by tier-2 static checking; explicit
        source annotations always win because block compilation applies them afterwards.
    """
    if function.__module__ == '__main__' or '<locals>' in function.__qualname__ or function.__closure__:
        _reject('graph declarations must be module-level and importable, without closures.')
    compiler = _BlockCompiler(function)
    if inferred:
        compiler.types.update(inferred)
    inputs = _graph_inputs(compiler)
    definition = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    if not isinstance(definition, ast.FunctionDef):
        _reject('only synchronous graph functions are supported.')
    body = definition.body
    locals_ = _names(body, ast.Store) | compiler.bindings.keys()
    if any(isinstance(function.__globals__.get(name), (FunctionTaskHandle, GraphHandle)) for name in locals_):
        _reject('local bindings cannot shadow module-level task or graph handles.')
    if not isinstance(body[-1], ast.Return) or not isinstance(body[-1].value, ast.Name):
        _reject('end with `return name` naming an existing task output.')
    compiler.locals = set(locals_)
    # Region captures describe the actual serialized inputs, not their source annotations.
    compiler.inputs = t.cast(PortNamespaceDeclaration, stored_declaration(inputs))
    _compile_body(compiler, body[:-1], body[-1:])
    endpoint = compiler.bindings.get(body[-1].value.id)
    if endpoint is None:
        _reject('return a bound name.')
    if (endpoint.step is None or isinstance(compiler.steps[endpoint.step], PythonBlock)) and any(
        not isinstance(step, PythonBlock) for step in compiler.steps
    ):
        _reject('return an existing task-created node, not a newly computed plain value in a mixed graph.')
    return GraphIR(
        steps=tuple(compiler.steps),
        input_declaration=inputs,
        dependencies=tuple(compiler.edges),
        outputs={'result': endpoint},
        identifier=f'{function.__module__}.{function.__name__}',
        output_typehints={'result': (compiler.hints['return'],)},
    )
