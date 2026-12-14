###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Opt-in, straight-line Python-block experiment; not the default graph compiler."""

from __future__ import annotations

import ast
import builtins
import inspect
import symtable
import textwrap
import typing as t
from collections.abc import Callable, Sequence

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.lang import override
from aiida.engine.processes.graphs.ir import (
    Dependency,
    Endpoint,
    GraphIR,
    GraphStep,
    OrderDependency,
    PythonBlock,
    Source,
    StepId,
    TaskCall,
    TaskIR,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import (
    PortDeclaration,
    PortNamespaceDeclaration,
    declaration_for_annotation,
)
from aiida.engine.processes.graphs.tasks import FunctionTaskHandle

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


@t.final
class PythonBlockGraphHandle(GraphHandle[P, R]):
    """Provisional graph handle compiling ordinary Python between explicit calls.

    Live scalar locals need annotations. Module globals/helpers must remain
    importable and unchanged for restoration. No Python frame is persisted.
    """

    @override
    def build(self) -> GraphIR:
        """Parse and compile source without evaluating the graph body."""
        if self._template is None:
            self._template = _compile_blocks(self.function)
        return self._template

    def validate(self) -> None:
        """Check the source module with installed mypy, then build its graph.

        :raises GraphTypeCheckError: if mypy reports diagnostics.
        """
        from mypy import api

        filename = inspect.getsourcefile(self.function)
        assert filename is not None
        stdout, stderr, status = api.run(
            [
                '--config-file=/dev/null',
                '--follow-imports=silent',
                '--check-untyped-defs',
                '--disallow-untyped-calls',
                '--disallow-any-expr',
                '--no-incremental',
                filename,
            ]
        )
        if status:
            msg = f'Python block validation failed:\n{stdout}{stderr}'
            raise GraphTypeCheckError(msg)
        _ = self.build()


def python_block_graph(function: Callable[P, R]) -> PythonBlockGraphHandle[P, R]:
    """Opt into the provisional straight-line block compiler.

    :param function: module-level, fully annotated graph declaration.
    :return: a launchable handle; decoration never runs the body.
    """
    return PythonBlockGraphHandle(function)


@t.final
class _BlockCompiler:
    """Own the live bindings and sequential dependency chain for one source body."""

    def __init__(self, function: Callable[..., t.Any]) -> None:
        self.function: Callable[..., t.Any] = function
        self.hints: dict[str, t.Any] = t.get_type_hints(function)
        self.bindings: dict[str, Endpoint] = {}
        self.types: dict[str, type] = {}
        self.steps: list[GraphStep] = []
        self.edges: list[Dependency | OrderDependency] = []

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
        symbols = symtable.symtable(source, '<python-block>', 'exec').get_symbols()
        reads = _names(body, ast.Load) & self.bindings.keys()
        writes = {symbol.get_name() for symbol in symbols if symbol.is_assigned()} & _names(future, ast.Load)
        self.types.update(_scalar_annotations(body))
        for name in sorted(writes):
            if name not in self.types:
                _reject(f'live local `{name}` needs an explicit bool/int/float/str annotation.')
        inputs = PortNamespaceDeclaration(
            fields=tuple((name, declaration_for_annotation(self.types[name])) for name in sorted(reads))
        )
        outputs = PortNamespaceDeclaration(
            fields=tuple((name, declaration_for_annotation(self.types[name])) for name in sorted(writes))
        )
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

    def task(
        self, statement: ast.Assign | ast.AnnAssign, call: ast.Call, handle: FunctionTaskHandle[..., t.Any]
    ) -> None:
        target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
        if not isinstance(target, ast.Name) or (isinstance(statement, ast.Assign) and len(statement.targets) != 1):
            _reject('task results require a single name assignment.')
        keywords = _task_keywords(call)
        result_type = _task_result_type(handle)
        step_id = StepId(len(self.steps))
        for port, name in keywords:
            self.wire(name, step_id, port)
        step = TaskCall(id=step_id, name=f'{handle.process_class.__name__}_{step_id}', spec=TaskIR.from_process(handle))
        self.append(step)
        self.bindings[target.id] = Endpoint(step.result_port, step_id)
        self.types[target.id] = result_type


def _validate_statement(statement: ast.stmt, boundary: ast.expr | None, namespace: dict[str, t.Any]) -> None:
    for node in ast.walk(statement):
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
                'only atomic plain blocks and straight-line tasks are supported.'
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            _validate_call(node, boundary, namespace)


def _scalar_annotations(body: Sequence[ast.stmt]) -> dict[str, type]:
    annotations: dict[str, type] = {}
    for node in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        annotation = getattr(builtins, node.annotation.id, None) if isinstance(node.annotation, ast.Name) else None
        if annotation in _SCALARS:
            annotations[node.target.id] = annotation
    return annotations


def _task_keywords(call: ast.Call) -> list[tuple[str, str]]:
    if call.args:
        _reject('task arguments must be explicit keyword live names; compute expressions in a preceding block.')
    keywords: list[tuple[str, str]] = []
    for keyword in call.keywords:
        if keyword.arg is None or not isinstance(keyword.value, ast.Name):
            _reject('task arguments must be explicit keyword live names; compute expressions in a preceding block.')
        keywords.append((keyword.arg, keyword.value.id))
    return keywords


def _task_result_type(handle: FunctionTaskHandle[..., t.Any]) -> type:
    hints = t.get_type_hints(inspect.unwrap(handle))
    if any(name not in hints for name in (*inspect.signature(handle).parameters, 'return')):
        _reject('task boundaries require all parameter and return annotations.')
    if any(hint not in _SCALARS for hint in hints.values()) or handle.helper:
        _reject('this first slice supports only scalar, non-helper function tasks.')
    return hints['return']


def _validate_call(node: ast.Call, boundary: ast.expr | None, namespace: dict[str, t.Any]) -> None:
    assert isinstance(node.func, ast.Name)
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
    return PortNamespaceDeclaration(fields=tuple(fields))


def _task_boundary(
    statement: ast.stmt, namespace: dict[str, t.Any]
) -> tuple[ast.Call, FunctionTaskHandle[..., t.Any]] | None:
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return None
    call = statement.value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    handle = namespace.get(call.func.id)
    if not isinstance(handle, FunctionTaskHandle):
        return None
    return call, handle


def _compile_body(compiler: _BlockCompiler, body: list[ast.stmt]) -> None:
    pending: list[ast.stmt] = []
    for index, statement in enumerate(body[:-1]):
        boundary = _task_boundary(statement, compiler.function.__globals__)
        _validate_statement(statement, boundary[0] if boundary is not None else None, compiler.function.__globals__)
        if boundary is None:
            pending.append(statement)
            continue
        compiler.block(pending, body[index:])
        pending = []
        assert isinstance(statement, (ast.Assign, ast.AnnAssign))
        compiler.task(statement, boundary[0], boundary[1])
    compiler.block(pending, body[-1:])


def _compile_blocks(function: Callable[..., t.Any]) -> GraphIR:
    if function.__module__ == '__main__' or '<locals>' in function.__qualname__ or function.__closure__:
        _reject('graph declarations must be module-level and importable, without closures.')
    compiler = _BlockCompiler(function)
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
    _compile_body(compiler, body)
    endpoint = compiler.bindings.get(body[-1].value.id)
    if endpoint is None or endpoint.step is None or not isinstance(compiler.steps[endpoint.step], TaskCall):
        _reject('return an existing task-created node, not a newly computed plain value.')
    return GraphIR(
        steps=tuple(compiler.steps),
        input_declaration=inputs,
        dependencies=tuple(compiler.edges),
        outputs={'result': endpoint},
        identifier=f'{function.__module__}.{function.__name__}',
        output_typehints={'result': (compiler.hints['return'],)},
    )
