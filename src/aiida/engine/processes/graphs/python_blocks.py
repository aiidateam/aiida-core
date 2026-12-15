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
import copy
import inspect
import os
import symtable
import textwrap
import typing as t
from collections.abc import Callable, Mapping, Sequence
from types import GenericAlias

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.lang import override
from aiida.engine.processes.generic.ports import UNSPECIFIED
from aiida.engine.processes.graphs.ir import (
    BranchControl,
    Dependency,
    Endpoint,
    GraphCall,
    GraphIR,
    GraphStep,
    LoopControl,
    OrderDependency,
    OutputTree,
    ProcessCall,
    PythonBlock,
    Source,
    StepId,
    TaskCall,
    output_binding_at,
)
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.port_declarations import (
    LeafPortDeclaration,
    LeafType,
    NamespaceType,
    PortDeclaration,
    PortNamespaceDeclaration,
    declaration_at,
    declaration_for_annotation,
    json_default,
    namespace_declaration_for,
    required_declaration,
    runtime_declaration,
    stored_declaration,
)
from aiida.engine.processes.graphs.tasks import CalcJobTaskHandle, FunctionTaskHandle, WorkChainTaskHandle
from aiida.engine.processes.graphs.typecheck import collect_static_check
from aiida.engine.processes.graphs.unrecorded import UnrecordedGraphProcess, unrecorded_launch_inputs
from aiida.engine.processes.graphs.validate import validate_process_boundary
from aiida.orm import Data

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


_Boundary: t.TypeAlias = (
    'FunctionTaskHandle[..., t.Any] | CalcJobTaskHandle | WorkChainTaskHandle | PythonBlockGraphHandle[..., t.Any]'
)
_TRACKED: t.Final = (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle)


class _Selection(t.NamedTuple):
    """A live binding, or a declared field of one, with the declaration of the value it holds."""

    endpoint: Endpoint
    declaration: PortDeclaration


def _field_endpoint(endpoint: Endpoint, field: str) -> Endpoint:
    return Endpoint(f'{endpoint.port}.{field}' if endpoint.port else field, endpoint.step)


class _FieldSelector(ast.NodeTransformer):
    """Replace reads of declared leaf fields of namespace bindings by names wired to those fields."""

    def __init__(self, compiler: _BlockCompiler) -> None:
        self.compiler: _BlockCompiler = compiler
        self.selected: dict[str, _Selection] = {}
        self._names: dict[Endpoint, str] = {}

    @override
    @override
    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        return self._select(node)

    @override
    @override
    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        return self._select(node)

    def _select(self, node: ast.Attribute | ast.Subscript) -> ast.AST:
        selection = self.compiler.reference(node) if isinstance(node.ctx, ast.Load) else None
        if selection is None or isinstance(selection.declaration, PortNamespaceDeclaration):
            return self.generic_visit(node)
        name = self._names.get(selection.endpoint)
        if name is None:
            name = self.compiler.fresh('python_block_field')
            self._names[selection.endpoint] = name
            self.selected[name] = selection
        return ast.copy_location(ast.Name(id=name, ctx=ast.Load()), node)


@t.final
class _BlockCompiler:
    """Own the live bindings and sequential dependency chain for one source body."""

    def __init__(self, function: Callable[..., t.Any]) -> None:
        self.function: Callable[..., t.Any] = function
        self.hints: dict[str, t.Any] = t.get_type_hints(function)
        self.bindings: dict[str, Endpoint] = {}
        # The values Python code reads and writes, as blocks receive them.
        self.declarations: dict[str, PortDeclaration] = {}
        self.steps: list[GraphStep] = []
        self.edges: list[Dependency | OrderDependency] = []
        self.inputs = PortNamespaceDeclaration()
        self.locals: set[str] = set()
        self.condition_index: int = 0

    def resolve(self, expression: ast.expr) -> object | None:
        """Return the module-level object a name or module-qualified path refers to, if static.

        Local bindings and attributes of non-module objects resolve only at run time.
        """
        attributes: list[str] = []
        node = expression
        while isinstance(node, ast.Attribute):
            attributes.append(node.attr)
            node = node.value
        namespace = self.function.__globals__
        if not isinstance(node, ast.Name) or node.id in self.locals or node.id not in namespace:
            return None
        target: object = namespace[node.id]
        for attribute in reversed(attributes):
            if not inspect.ismodule(target):
                return None
            target = getattr(target, attribute, None)
        return target

    def is_tracked(self, expression: ast.expr) -> bool:
        """Return whether an expression statically refers to a task or graph handle."""
        return isinstance(self.resolve(expression), _TRACKED)

    def reference(self, expression: ast.expr) -> _Selection | None:
        """Return the live binding, or declared field path of one, that an expression reads.

        :raises GraphLanguageError: if the expression selects an undeclared field of a namespace binding,
            or a field of a binding Python receives converted to a native value.
        """
        if isinstance(expression, ast.Name):
            if expression.id not in self.bindings:
                return None
            return _Selection(self.bindings[expression.id], self.declaration(expression.id))
        if isinstance(expression, (ast.Attribute, ast.Subscript)):
            if not isinstance(expression.ctx, ast.Load):
                return None
            base = self.reference(expression.value)
            if isinstance(expression, ast.Attribute):
                field: str | None = expression.attr
            elif isinstance(expression.slice, ast.Constant) and isinstance(expression.slice.value, str):
                field = expression.slice.value
            else:
                field = None
            if field is None:
                if base is not None and not isinstance(base.declaration, PortNamespaceDeclaration):
                    self._reject_converted_leaf(expression, base)
                return None
        else:
            return None
        if base is None:
            return None
        if not isinstance(base.declaration, PortNamespaceDeclaration):
            self._reject_converted_leaf(expression, base)
            return None
        fields = dict(base.declaration.fields)
        if field not in fields:
            label = ast.unparse(expression.value)
            declared = ', '.join(f'`{name}`' for name in fields) or 'none'
            _reject(f'`{label}` has no declared field `{field}`; declared fields: {declared}.')
        return _Selection(_field_endpoint(base.endpoint, field), fields[field])

    def _stored_selection(self, endpoint: Endpoint) -> PortDeclaration | None:
        """Return the stored contract behind an endpoint, or `None` when it has no port declaration."""
        if endpoint.step is None:
            return declaration_at(self.inputs, endpoint.port)
        step = self.steps[endpoint.step]
        if isinstance(step, (PythonBlock, ProcessCall, BranchControl, LoopControl)):
            return declaration_at(step.output_declaration, endpoint.port)
        return None

    def _reject_converted_leaf(self, node: ast.Attribute | ast.Subscript, base: _Selection) -> None:
        """Reject field reads on bindings Python receives converted to native values.

        A block sees the native value of a convertible node binding, so attribute or item
        reads meant for the node cannot work; the binding itself carries the value.
        Bindings without a native counterpart genuinely hold their node and pass through.
        """
        stored = self._stored_selection(base.endpoint)
        if isinstance(stored, LeafPortDeclaration) and runtime_declaration(stored) != stored:
            label = ast.unparse(node)
            _reject(f'`{label}` reads a field of a value Python receives as a native; use the binding directly.')

    def fresh(self, prefix: str) -> str:
        """Reserve a compiler-generated local name that shadows no source or module name."""
        name = f'{prefix}_{len(self.locals)}'
        while name in self.locals or name in self.function.__globals__:
            name += '_value'
        self.locals.add(name)
        return name

    def append(self, step: GraphStep) -> None:
        if self.steps:
            self.edges.append(OrderDependency(source=self.steps[-1].id, target=step.id))
        self.steps.append(step)

    def wire(self, name: str, step: StepId, port: str) -> None:
        if name not in self.bindings:
            _reject(f'boundary input `{name}` is not a live binding; assign it in a preceding block.')
        self.wire_endpoint(self.bindings[name], step, port)

    def wire_endpoint(self, endpoint: Endpoint, step: StepId, port: str) -> None:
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
        # Statements stay shared with enclosing analyses, such as a loop condition update, so rewrite a copy.
        selector = _FieldSelector(self)
        body = [selector.visit(statement) for statement in copy.deepcopy(body)]
        selected = selector.selected
        source = ast.unparse(ast.Module(body=body, type_ignores=[]))
        table = symtable.symtable(source, '<python-block>', 'exec')
        symbols = table.get_symbols()
        assigned = {symbol.get_name() for symbol in symbols if symbol.is_assigned() or symbol.is_imported()}
        required = _global_reads(table) - assigned
        missing = (required & self.locals) - self.bindings.keys() - selected.keys()
        if missing:
            _reject(f'local `{sorted(missing)[0]}` is not bound on every preceding path.')
        reads = (_names(body, ast.Load) & self.bindings.keys()) | selected.keys()
        writes = {symbol.get_name() for symbol in symbols if symbol.is_assigned()} & _names(future, ast.Load)
        self.declarations.update(_state_declarations(body))
        for name in sorted(writes):
            if name not in self.declarations:
                _reject(
                    f'live local `{name}` needs an explicit supported state annotation '
                    '(bool/int/float/str, list[T], dict[str, T]).'
                )
        for name, selection in selected.items():
            self.declarations[name] = runtime_declaration(selection.declaration)
        for name in sorted(reads):
            if isinstance(declaration := self.declarations[name], PortNamespaceDeclaration):
                fields = ', '.join(f'`{name}.{field}`' for field, _ in declaration.fields)
                _reject(f'Python code reads the whole output namespace `{name}`; select a declared field: {fields}.')
        inputs = PortNamespaceDeclaration(fields=tuple((name, self.declarations[name]) for name in sorted(reads)))
        outputs = PortNamespaceDeclaration(fields=tuple((name, self.declarations[name]) for name in sorted(writes)))
        name = f'python_block_impl_{step_id}'
        while name in self.locals or name in self.function.__globals__:
            name += '_scope'
        source = _function_block_source(source, name=name, reads=reads, writes=writes)
        _ = compile(source, '<python-block>', 'exec')
        for name in sorted(reads):
            if name in selected:
                self.wire_endpoint(selected[name].endpoint, step_id, name)
            else:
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

    def boundary(self, statement: ast.Assign | ast.AnnAssign, call: ast.Call, handle: object) -> None:
        target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
        if isinstance(statement, ast.Assign) and len(statement.targets) != 1:
            _reject('task results require a single target: one name, or a tuple of names.')
        names = _target_names(target)
        if not isinstance(handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, PythonBlockGraphHandle)):
            _reject(
                f'`{ast.unparse(call.func)}` holds a stored graph without a source declaration; '
                'call a `@graph` declaration instead.'
            )
        if isinstance(handle, (FunctionTaskHandle, PythonBlockGraphHandle)):
            _check_function_boundary(handle)
        # Bind before reading the callee contract: a nested graph builds, and runs its checker, on first read.
        values = _bind_arguments(call, handle)
        keywords = self.arguments(call, values, _boundary_inputs(handle))
        step_id = StepId(len(self.steps))
        for port, endpoint in keywords:
            self.wire_endpoint(endpoint, step_id, port)
        step: TaskCall | GraphCall
        if isinstance(handle, PythonBlockGraphHandle):
            step = GraphCall(id=step_id, name=f'{handle.function.__name__}_{step_id}', body=handle._require_template())
            result_port, result_declaration = step.body.result_port, step.body.result_declaration
        else:
            step = TaskCall(id=step_id, name=f'{handle.process_class.__name__}_{step_id}', spec=handle._task_spec)
            result_port, result_declaration = step.result_port, step.result_declaration
        self.append(step)
        self.bind_result(names, _Selection(Endpoint(result_port, step_id), result_declaration))

    def bind_result(self, names: list[str], result: _Selection) -> None:
        """Bind a call result to one name, or unpack its declared fields in order, `_` discarding one."""
        if len(names) == 1:
            selections = [result]
        elif isinstance(result.declaration, PortNamespaceDeclaration):
            fields = result.declaration.fields
            if len(names) != len(fields):
                declared = ', '.join(f'`{name}`' for name, _ in fields)
                _reject(f'unpack all {len(fields)} declared outputs ({declared}), one name each.')
            selections = [_Selection(_field_endpoint(result.endpoint, name), child) for name, child in fields]
        else:
            _reject('the call has one output; assign it to one name instead of unpacking it.')
        for name, selection in zip(names, selections):
            if name == '_' and len(names) > 1:
                continue
            self.bindings[name] = selection.endpoint
            self.declarations[name] = runtime_declaration(selection.declaration)

    def arguments(
        self, call: ast.Call, values: Mapping[str, ast.expr], inputs: PortNamespaceDeclaration
    ) -> list[tuple[str, Endpoint]]:
        """Wire each argument to the endpoint supplying it.

        Live bindings and their declared fields wire directly, so task-created nodes keep their provenance.
        Other expressions evaluate in one preceding block, in source order.
        """
        ports = {id(value): port for port, value in values.items()}
        wired: dict[str, Endpoint] = {}
        computed: dict[str, str] = {}
        statements: list[ast.stmt] = []
        for value in [*call.args, *(keyword.value for keyword in call.keywords)]:
            port = ports[id(value)]
            if (selection := self.reference(value)) is not None:
                wired[port] = selection.endpoint
                continue
            name = self.fresh('python_block_argument')
            self.declarations[name] = runtime_declaration(inputs.select(port))
            computed[port] = name
            statements.append(
                ast.fix_missing_locations(ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=value))
            )
        uses = [ast.Expr(value=ast.Name(id=name, ctx=ast.Load())) for name in computed.values()]
        self.block(statements, uses)
        wired.update((port, self.bindings[name]) for port, name in computed.items())
        return [(port, wired[port]) for port in values]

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
        child.declarations = self.declarations.copy()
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
            self.declarations[name] = child.declarations[name]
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
        _validate_statement(ast.Expr(value=statement.test), None, self)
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


def _target_names(target: ast.expr) -> list[str]:
    """Return the names a call result binds: one name, or a tuple of names unpacking every output."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple) and target.elts and all(isinstance(elt, ast.Name) for elt in target.elts):
        return [t.cast(ast.Name, elt).id for elt in target.elts]
    _reject('task results require one name, or a tuple of names unpacking every declared output.')


def _block_local_jumps(statement: ast.stmt) -> set[ast.Break | ast.Continue]:
    return {
        jump
        for loop in ast.walk(statement)
        if isinstance(loop, (ast.For, ast.While))
        for jump in ast.walk(loop)
        if isinstance(jump, (ast.Break, ast.Continue))
    }


def _validate_statement(statement: ast.stmt, boundary: ast.Call | None, compiler: _BlockCompiler) -> None:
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
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ('locals', 'globals', 'eval', 'exec'):
                _reject('dynamic scope inspection/evaluation is not supported inside blocks.')
    _check_tracked_references(statement, boundary, compiler)


def _check_tracked_references(statement: ast.stmt, boundary: ast.Call | None, compiler: _BlockCompiler) -> None:
    """Reject every static task or graph reference except the callee of this statement's boundary."""
    callees = {id(node.func) for node in ast.walk(statement) if isinstance(node, ast.Call)}
    for node in _tracked_references(statement, compiler):
        if boundary is not None and node is boundary.func:
            continue
        if id(node) in callees:
            _reject('tracked calls must be top-level assignments, not nested expressions or control flow.')
        label = ast.unparse(node)
        _reject(
            f'`{label}` refers to a task or graph outside a call; '
            f'call it in a top-level assignment, `result = {label}(...)`, instead.'
        )


def _tracked_references(statement: ast.stmt, compiler: _BlockCompiler) -> list[ast.expr]:
    return [
        node
        for node in ast.walk(statement)
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) and compiler.is_tracked(node)
    ]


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


def _state_declarations(body: Sequence[ast.stmt]) -> dict[str, PortDeclaration]:
    declarations: dict[str, PortDeclaration] = {}
    for node in ast.walk(ast.Module(body=list(body), type_ignores=[])):
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        annotation = _state_annotation(node.annotation)
        if annotation is not None:
            declarations[node.target.id] = declaration_for_annotation(annotation)
    return declarations


def _check_function_boundary(handle: FunctionTaskHandle[..., t.Any] | PythonBlockGraphHandle[..., t.Any]) -> None:
    hints = t.get_type_hints(inspect.unwrap(handle))
    if any(
        parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in inspect.signature(handle).parameters.values()
    ):
        _reject('variadic task/graph boundaries are not supported.')
    if any(name not in hints for name in (*inspect.signature(handle).parameters, 'return')):
        _reject('task boundaries require all parameter and return annotations.')
    if isinstance(handle, FunctionTaskHandle) and handle.helper:
        _reject('helper tasks run inline without a node; call the plain function instead.')


def _boundary_inputs(handle: _Boundary) -> PortNamespaceDeclaration:
    """Return the input contract a call site binds its arguments against."""
    if isinstance(handle, PythonBlockGraphHandle):
        return handle._require_template().input_declaration
    return handle._task_spec.input_declaration


def _bind_arguments(call: ast.Call, handle: _Boundary) -> dict[str, ast.expr]:
    """Map each call-site argument expression to the input port it supplies.

    Only explicitly passed arguments bind; omitted defaulted parameters stay absent
    so the callee fills them at launch. Values are always source expressions.
    """
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        _reject('starred task/graph arguments are not supported.')
    if any(isinstance(node, ast.NamedExpr) for node in ast.walk(call)):
        _reject('assignment expressions in task/graph arguments are not supported.')
    label = ast.unparse(call.func)
    if isinstance(handle, (CalcJobTaskHandle, WorkChainTaskHandle)):
        spec = handle._task_spec
        return _bind_process_arguments(call, label, spec.input_declaration, spec.runtime_input_paths())
    signature = inspect.signature(handle)
    try:
        bound = signature.bind_partial(*call.args, **{t.cast(str, kw.arg): kw.value for kw in call.keywords})
    except TypeError as exception:
        _reject(f'invalid arguments to `{label}`: {exception}')
    missing = [
        name
        for name, parameter in signature.parameters.items()
        if not _has_default(parameter)
        and parameter.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        and name not in bound.arguments
    ]
    if missing:
        _reject(f'invalid arguments to `{label}`: missing a required argument: `{missing[0]}`.')
    return t.cast(dict[str, ast.expr], bound.arguments)


def _bind_process_arguments(
    call: ast.Call, label: str, inputs: PortNamespaceDeclaration, runtime_paths: frozenset[str]
) -> dict[str, ast.expr]:
    """Bind keyword arguments to the ports of a process-class task, as its handle accepts them."""
    if call.args:
        _reject(f'`{label}` takes named inputs only; pass each input by name instead.')
    arguments = {t.cast(str, keyword.arg): keyword.value for keyword in call.keywords}
    declared = dict(inputs.fields)
    if unknown := sorted(arguments.keys() - declared.keys()):
        _reject(f'`{unknown[0]}` is not an input of `{label}`; declared inputs: {", ".join(sorted(declared))}.')
    missing = [
        name
        for name, declaration in inputs.fields
        if declaration.required
        and declaration.default is UNSPECIFIED
        and name not in arguments
        and name not in runtime_paths
    ]
    if missing:
        _reject(f'`{label}` is missing required inputs: {", ".join(missing)}; pass them as call arguments.')
    return arguments


def _is_leaf_hint(hint: object) -> bool:
    """Return whether an annotation describes one stored leaf: a scalar, their union, or one node."""
    if isinstance(hint, type):
        return issubclass(hint, _SCALARS) or issubclass(hint, Data)
    args: tuple[object, ...] = t.get_args(hint)
    return bool(args) and all(isinstance(arg, type) and issubclass(arg, _SCALARS) for arg in args)


def _is_return_hint(hint: object) -> bool:
    """Return whether an annotation fits a recorded graph return: any port-compatible contract."""
    try:
        _ = declaration_for_annotation(hint, include_defaults=False)
    except (GraphTypeCheckError, GraphLanguageError, TypeError):
        return False
    return True


def _has_default(parameter: inspect.Parameter) -> bool:
    """Return whether a signature parameter declares a default value."""
    default: object = parameter.default
    return default is not inspect.Parameter.empty


def _graph_parameter_defaults(function: Callable[..., t.Any]) -> dict[str, t.Any]:
    """Read evaluated parameter defaults; only finite JSON values travel, as with model defaults."""
    defaults: dict[str, t.Any] = {}
    for name, parameter in inspect.signature(function).parameters.items():
        default: object = parameter.default
        if default is inspect.Parameter.empty:
            continue
        try:
            defaults[name] = json_default(default)
        except GraphTypeCheckError:
            _reject(
                f'graph parameter default for `{name}` must be a finite JSON value; '
                'pick a finite default, or use a task or an input instead.'
            )
    return defaults


def _graph_inputs(compiler: _BlockCompiler) -> PortNamespaceDeclaration:
    fields: list[tuple[str, PortDeclaration]] = []
    parameters = inspect.signature(compiler.function).parameters
    if any(
        parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        for parameter in parameters.values()
    ):
        _reject('variadic graph parameters are not supported; declare each input by name.')
    if any(name not in compiler.hints for name in parameters):
        _reject('graph parameters require annotations.')
    declarations = namespace_declaration_for(
        compiler.hints, tuple(parameters), defaults=_graph_parameter_defaults(compiler.function)
    )
    for name in parameters:
        declaration = declarations.select(name)
        fields.append((name, declaration))
        compiler.bindings[name] = Endpoint(name)
        compiler.declarations[name] = declaration
    if 'return' not in compiler.hints:
        _reject('graph returns require an annotation.')
    if not _is_return_hint(compiler.hints.get('return')):
        _reject('the graph return boundary requires a supported port annotation.')
    compiler.inputs = PortNamespaceDeclaration(fields=tuple(fields))
    return compiler.inputs


def _boundary_assignment(statement: ast.stmt, compiler: _BlockCompiler) -> tuple[ast.Call, object] | None:
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return None
    call = statement.value
    if not isinstance(call, ast.Call):
        return None
    handle = compiler.resolve(call.func)
    if not isinstance(handle, _TRACKED):
        return None
    return call, handle


def _contains_tracked(statement: ast.stmt, compiler: _BlockCompiler) -> bool:
    return bool(_tracked_references(statement, compiler))


def _compile_body(compiler: _BlockCompiler, body: list[ast.stmt], future: Sequence[ast.stmt]) -> None:
    pending: list[ast.stmt] = []
    for index, statement in enumerate(body):
        remaining = [*body[index + 1 :], *future]
        if isinstance(statement, (ast.If, ast.While)) and _contains_tracked(statement, compiler):
            compiler.block(pending, [statement, *remaining])
            pending = []
            compiler.control(statement, remaining)
            continue
        boundary = _boundary_assignment(statement, compiler)
        _validate_statement(statement, boundary[0] if boundary is not None else None, compiler)
        if boundary is None:
            pending.append(statement)
            continue
        compiler.block(pending, [statement, *remaining])
        pending = []
        assert isinstance(statement, (ast.Assign, ast.AnnAssign))
        compiler.boundary(statement, boundary[0], boundary[1])
    compiler.block(pending, future)


def _output_tree(selection: _Selection) -> OutputTree:
    """Expand a namespace selection into an endpoint tree regrouping its declared leaves.

    Namespaces regroup their existing leaves instead of creating data; every leaf
    keeps its stored node, so recorded graphs return but never create data.
    """
    if isinstance(selection.declaration, PortNamespaceDeclaration):
        return {
            name: _output_tree(_Selection(_field_endpoint(selection.endpoint, name), child))
            for name, child in selection.declaration.fields
        }
    return selection.endpoint


def _check_recorded_output(compiler: _BlockCompiler, path: str, endpoint: Endpoint) -> None:
    """Reject output leaves that are not task-created nodes in graphs that record provenance."""
    if endpoint.step is None or isinstance(compiler.steps[endpoint.step], PythonBlock):
        if any(not isinstance(step, PythonBlock) for step in compiler.steps):
            _reject(
                f'graph output `{path}` must return an existing task-created node, not a newly computed plain value.'
            )


def _check_recorded_tree(compiler: _BlockCompiler, tree: OutputTree, path: str) -> None:
    """Reject every output leaf that is not a task-created node in a recording graph."""
    if isinstance(tree, dict):
        for name, child in tree.items():
            _check_recorded_tree(compiler, child, f'{path}.{name}')
        return
    _check_recorded_output(compiler, path, tree)


def _return_mapping(compiler: _BlockCompiler, returned: ast.Dict) -> dict[str, OutputTree]:
    """Lower a returned mapping to named endpoint trees, expanding nested namespaces."""
    outputs: dict[str, OutputTree] = {}
    for key, value in zip(returned.keys, returned.values, strict=True):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or not key.value.isidentifier():
            _reject('graph output names become port names; name each output with a quoted name.')
        if key.value in outputs:
            _reject(f'duplicate graph output `{key.value}`; name each output once.')
        selection = compiler.reference(value) if isinstance(value, (ast.Name, ast.Attribute, ast.Subscript)) else None
        if selection is None:
            _reject(
                f'graph output `{key.value}` must return an existing task-created node, '
                'not a newly computed plain value.'
            )
        outputs[key.value] = _output_tree(selection)
    return outputs


def _compile_blocks(function: Callable[..., t.Any], *, inferred: Mapping[str, object] | None = None) -> GraphIR:
    """Compile a graph declaration into an immutable template.

    :param inferred: live-local annotations inferred by tier-2 static checking; explicit
        source annotations always win because block compilation applies them afterwards.
    """
    if function.__module__ == '__main__' or '<locals>' in function.__qualname__ or function.__closure__:
        _reject('graph declarations must be module-level and importable, without closures.')
    compiler = _BlockCompiler(function)
    if inferred:
        compiler.declarations.update(
            (name, declaration_for_annotation(annotation)) for name, annotation in inferred.items()
        )
    inputs = _graph_inputs(compiler)
    definition = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    if not isinstance(definition, ast.FunctionDef):
        _reject('only synchronous graph functions are supported.')
    body = definition.body
    if len(body) > 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        # A docstring documents the declaration; executing it as a block would add a step and a checkpoint.
        if isinstance(body[0].value.value, str):
            body = body[1:]
    if isinstance(body[-1], ast.Return) and isinstance(body[-1].value, ast.Call):
        # A returned call is a boundary like any other: bind it first, then return its name.
        taken = _names(body, ast.Store) | _names(body, ast.Load)
        name = '_graph_return'
        while name in taken:
            name += '_'
        call = body[-1].value
        body = [
            *body[:-1],
            ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=call),
            ast.Return(value=ast.Name(id=name, ctx=ast.Load())),
        ]
        body[-2:] = [ast.fix_missing_locations(statement) for statement in body[-2:]]
    locals_ = _names(body, ast.Store) | compiler.bindings.keys()
    if any(isinstance(function.__globals__.get(name), _TRACKED) for name in locals_):
        _reject('local bindings cannot shadow module-level task or graph handles.')
    if not isinstance(body[-1], ast.Return) or body[-1].value is None:
        _reject('end with `return name` naming an existing task output, or one of its declared fields.')
    compiler.locals = set(locals_)
    # Region captures describe the actual serialized inputs, not their source annotations.
    compiler.inputs = t.cast(PortNamespaceDeclaration, stored_declaration(inputs))
    _compile_body(compiler, body[:-1], body[-1:])
    returned = body[-1].value
    assert returned is not None
    outputs: dict[str, OutputTree]
    typehints: dict[str, tuple[type, ...]]
    if isinstance(returned, ast.Dict):
        outputs = _return_mapping(compiler, returned)
        typehints = {}
    else:
        selection: _Selection | None
        if isinstance(returned, ast.Name):
            endpoint = compiler.bindings.get(returned.id)
            if endpoint is None:
                _reject('return a bound name.')
            selection = _Selection(endpoint, compiler.declaration(returned.id))
        else:
            selection = compiler.reference(returned)
            if selection is None:
                _reject('end with `return name` naming an existing task output, or one of its declared fields.')
        assert selection is not None
        tree = _output_tree(selection)
        if isinstance(tree, dict):
            outputs, typehints = {'result': tree}, {}
        else:
            outputs = {'result': tree}
            hint = compiler.hints['return']
            typehints = {'result': (hint,)} if _is_leaf_hint(hint) else {}
    for path, tree in outputs.items():
        _check_recorded_tree(compiler, tree, path)
    return GraphIR(
        steps=tuple(compiler.steps),
        input_declaration=inputs,
        dependencies=tuple(compiler.edges),
        outputs=outputs,
        identifier=f'{function.__module__}.{function.__name__}',
        output_typehints=typehints,
    )
