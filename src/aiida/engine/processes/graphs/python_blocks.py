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
import functools
import inspect
import os
import symtable
import textwrap
import typing as t
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from types import GenericAlias, UnionType

from aiida.common.exceptions import GraphLanguageError, GraphTypeCheckError
from aiida.common.lang import override
from aiida.common.links import validate_link_label
from aiida.common.loaders import get_object_loader
from aiida.engine.processes.exit_code import ExitCodeEnum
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
from aiida.engine.processes.graphs.lowering import GraphHandle, dataflow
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
from aiida.engine.processes.graphs.tasks import (
    CalcJobTaskHandle,
    FunctionTaskHandle,
    WorkChainTaskHandle,
    _catchable,
    _checked_bind_options,
    _ConfiguredBoundary,
)
from aiida.engine.processes.graphs.typecheck import collect_static_check
from aiida.engine.processes.graphs.unrecorded import UnrecordedGraphProcess, unrecorded_launch_inputs
from aiida.engine.processes.graphs.validate import validate_literal_inputs, validate_process_boundary
from aiida.orm import Data

P = t.ParamSpec('P')
R = t.TypeVar('R')
_SCALARS = (bool, int, float, str)
# Builtins that neither mutate their arguments nor reach state outside the block. A block
# referencing any other non-local name may observe or change module state, so it keeps
# source order among the effectful steps of a `dataflow()` stage.
_PURE_BUILTINS: t.Final = frozenset(
    'abs all any bool chr dict divmod enumerate filter float frozenset int isinstance len list map max min '
    'ord pow range reversed round set sorted str sum tuple zip'.split()
)
# Python 3.14 annotation scopes reference this compiler-synthesized module name.
_SYNTHESIZED_NAMES: t.Final = frozenset({'__conditional_annotations__'})


def _is_tracked(value: object) -> bool:
    """Return whether a call of `value` is a task or graph boundary; helpers run as block code."""
    if isinstance(value, FunctionTaskHandle):
        return not value.helper
    return isinstance(value, (CalcJobTaskHandle, WorkChainTaskHandle, GraphHandle))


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
            for body in _walk_templates(template):
                for step in body.steps:
                    if isinstance(step, ProcessCall):
                        validate_literal_inputs(step)
            if any(not isinstance(step, PythonBlock) for step in template.steps):
                validate_process_boundary(template)
            if strict:
                _check_strict_unknown(template)
            self._template = template
        finally:
            self._compiling = False
        return self

    def bind(self, alias: str | None = None, catch: bool | None = None) -> _ConfiguredBoundary[P, R]:
        """Apply call-site options without invoking; call the result in a `@graph` body.

        :param alias: an explicit call-site name, unique within the graph.
        :param catch: graphs declare no failures, so only `catch=False` applies.
        :return: a configured boundary awaiting invocation.
        """
        checked_alias, checked_catch = _checked_bind_options(alias, False if catch is None else catch)
        if checked_catch and not _catchable(self):
            msg = '`catch=True` requires a task with declared failures.'
            raise GraphTypeCheckError(msg)
        return _ConfiguredBoundary(self, alias=checked_alias, catch=checked_catch)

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

_ConditionTest: t.TypeAlias = t.Literal['is_none', 'is_not_none', 'is_member', 'is_not_member']
"""Branch tests the block compiler recognizes without evaluating Python."""


class _Callee(t.NamedTuple):
    """A boundary callee with merged call-site options, before it is wired into a step."""

    handle: _Boundary
    name: str
    alias: str | None
    catch: bool
    fixed: dict[str, ast.expr | Endpoint]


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
    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        return self._select(node)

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
    """Own the live bindings and the stage ordering for one source body.

    Outside `dataflow()`, every step forms its own stage, so steps run in source order.
    Inside `dataflow()`, the block forms one stage: its steps wait for the previous
    stage and are otherwise ordered by data dependencies, except effectful steps,
    which keep source order among themselves. A Python block is effectful when it
    imports, references a module-level name other than `_PURE_BUILTINS`, or reads or
    writes a live value of mutable type (`list`/`dict` state), because such a block can
    mutate or observe state shared with another block. A branch or loop is effectful
    when its body contains an effectful step. Task and graph calls are processes with
    explicit inputs; they order by their wired inputs alone, and side effects inside
    their bodies are outside this guarantee.
    """

    def __init__(self, function: Callable[..., t.Any]) -> None:
        self.function: Callable[..., t.Any] = function
        try:
            self.hints: dict[str, t.Any] = t.get_type_hints(function)
        except (NameError, SyntaxError, TypeError) as exception:
            msg = f'cannot resolve type hints for graph `{function.__qualname__}`: {exception}'
            raise GraphLanguageError(msg) from exception
        self.bindings: dict[str, Endpoint] = {}
        # The values Python code reads and writes, as blocks receive them.
        self.declarations: dict[str, PortDeclaration] = {}
        self.steps: list[GraphStep] = []
        self.edges: list[Dependency | OrderDependency] = []
        self.inputs = PortNamespaceDeclaration()
        self.locals: set[str] = set()
        self.condition_index: int = 0
        self.enclosing: _BlockCompiler | None = None
        self.configured: dict[str, _Callee] = {}
        self.aliases: set[str] = set()
        self.call_counts: dict[str, int] = {}
        self.dataflow: ast.With | None = None
        self.stages: list[list[StepId]] = []
        self.joining: bool = False
        self.ordered: StepId | None = None
        self.effectful: bool = False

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
        return _is_tracked(self.resolve(expression))

    def _callee_name(self, func: ast.expr) -> str:
        """Return the call-site base name of a callee: the assigned name or final dotted part."""
        node = func
        while isinstance(node, ast.Attribute):
            if node.attr in ('bind', 'partial'):
                break
            node = node.value
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        _reject('calls resolve by module-level name to importable declarations.')

    def _resolve_callee(self, func: ast.expr) -> _Callee | None:
        """Resolve a call callee to its handle with merged call-site options."""
        if isinstance(func, ast.Name):
            if func.id in self.configured:
                return self.configured[func.id]
            handle = self.resolve(func)
            if isinstance(handle, FunctionTaskHandle) and handle.helper:
                return None
            if isinstance(handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle)):
                return _Callee(handle, func.id, None, False, {})
            if isinstance(handle, PythonBlockGraphHandle):
                return _Callee(handle, func.id, None, False, {})
            if isinstance(handle, GraphHandle):
                _reject(
                    f'`{ast.unparse(func)}` holds a stored graph without a source declaration; '
                    'call a `@graph` declaration instead.'
                )
            if isinstance(handle, _ConfiguredBoundary):
                return self._from_configured(handle, func.id)
            if isinstance(handle, functools.partial):
                return self._from_partial_object(handle, func.id)
            return None
        if isinstance(func, ast.Attribute):
            handle = self.resolve(func)
            if isinstance(handle, FunctionTaskHandle) and handle.helper:
                return None
            if isinstance(handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle)):
                return _Callee(handle, func.attr, None, False, {})
            if isinstance(handle, PythonBlockGraphHandle):
                return _Callee(handle, func.attr, None, False, {})
            if isinstance(handle, GraphHandle):
                _reject(
                    f'`{ast.unparse(func)}` holds a stored graph without a source declaration; '
                    'call a `@graph` declaration instead.'
                )
            return None
        if isinstance(func, ast.Call):
            return self._inline_callee(func)
        return None

    def _from_configured(self, configured: _ConfiguredBoundary[t.Any, t.Any], name: str) -> _Callee:
        """Read a module-level configured boundary with the call-site name."""
        handle = configured.handle
        if isinstance(handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, PythonBlockGraphHandle)):
            return _Callee(handle, name, configured.alias, configured.catch, {})
        _reject('configured boundaries wrap tasks or graphs.')

    def _from_partial_object(self, partial: functools.partial[t.Any], name: str) -> _Callee | None:
        """Read a module-level `functools.partial` object as a configured callee."""
        target = self._resolve_callee_target(partial.func, name)
        if target is None:
            return None
        if partial.args:
            _reject('`partial()` requires one positional target and fixed inputs by keyword.')
        fixed = _fixed_constants(dict(partial.keywords))
        return _Callee(target.handle, name, target.alias, target.catch, {**target.fixed, **fixed})

    def _resolve_callee_target(self, target: object, name: str) -> _Callee | None:
        """Resolve a partial target object to its handle with no options."""
        if isinstance(target, FunctionTaskHandle) and target.helper:
            return None
        if isinstance(target, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, PythonBlockGraphHandle)):
            return _Callee(target, name, None, False, {})
        if isinstance(target, _ConfiguredBoundary):
            handle = target.handle
            if not isinstance(
                handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, PythonBlockGraphHandle)
            ):
                return None
            return _Callee(handle, name, target.alias, target.catch, {})
        return None

    def _inline_callee(self, call: ast.Call) -> _Callee | None:
        """Resolve an inline `bind(...)` or `partial(...)` call to its configured callee."""
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr == 'bind':
            if isinstance(func.value, ast.Call) and not self._is_options_call(func.value):
                _reject('apply `bind()` before invoking the target.')
            receiver = self._resolve_callee(func.value)
            if receiver is None:
                return None
            alias, catch = self._bind_options(call)
            return _Callee(
                receiver.handle,
                receiver.name,
                alias if alias is not None else receiver.alias,
                catch if catch is not None else receiver.catch,
                receiver.fixed,
            )
        if _is_partial_call(self, call):
            if len(call.args) != 1 or isinstance(call.args[0], ast.Starred):
                _reject('`partial()` requires one positional target and fixed inputs by keyword.')
            if not call.keywords or any(keyword.arg is None for keyword in call.keywords):
                _reject('`partial()` requires at least one explicit keyword input.')
            target = call.args[0]
            if isinstance(target, ast.Call) and not self._is_options_call(target):
                _reject('apply `partial()` before invoking the target.')
            receiver = self._resolve_callee(target)
            if receiver is None:
                return None
            fixed = {t.cast(str, keyword.arg): keyword.value for keyword in call.keywords}
            inputs = _boundary_inputs(receiver.handle)
            merged = _checked_fixed_merge(receiver.fixed, fixed, inputs, receiver.name)
            return _Callee(receiver.handle, receiver.name, receiver.alias, receiver.catch, merged)
        return None

    def _bind_options(self, call: ast.Call) -> tuple[str | None, bool | None]:
        """Read literal `bind()` options, mirroring the compiled-graph contract."""
        order = ('alias', 'catch')
        if len(call.args) > len(order):
            _reject('`bind()` accepts at most two positional arguments: alias, catch.')
        for argument in call.args:
            if isinstance(argument, ast.Starred):
                _reject('`bind()` does not support positional unpacking.')
        options: dict[str, ast.expr] = dict(zip(order, call.args))
        for keyword in call.keywords:
            if keyword.arg not in order:
                _reject('`bind()` accepts only explicit `alias` and `catch` keywords.')
            if keyword.arg in options:
                _reject(f'duplicate `bind()` option {keyword.arg!r}.')
            options[keyword.arg] = keyword.value
        alias: str | None = None
        catch: bool | None = None
        if 'alias' in options:
            value = options['alias']
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                _reject('`alias` requires a literal string name.')
            try:
                validate_link_label(value.value)
            except ValueError as exception:
                _reject(f'invalid call-site name {value.value!r}: {exception}')
            alias = value.value
        if 'catch' in options:
            value = options['catch']
            if not isinstance(value, ast.Constant) or not isinstance(value.value, bool):
                _reject('`catch` requires a literal boolean.')
            catch = value.value
        return alias, catch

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
                    self._reject_converted_leaf(expression, base.endpoint, '__getitem__')
                return None
        else:
            return None
        if base is None:
            return None
        if not isinstance(base.declaration, PortNamespaceDeclaration):
            member = expression.attr if isinstance(expression, ast.Attribute) else '__getitem__'
            self._reject_converted_leaf(expression, base.endpoint, member)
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

    def _reject_converted_leaf(self, node: ast.expr, endpoint: Endpoint, member: str) -> None:
        """Explain a lost ORM attribute without blocking ordinary native methods or fields."""
        stored = self._stored_selection(endpoint)
        if not isinstance(stored, LeafPortDeclaration) or stored.types is None:
            return
        native = runtime_declaration(stored)
        assert isinstance(native, LeafPortDeclaration) and native.types is not None
        if (
            stored.types != native.types
            and (
                member == '__getitem__'
                or any(inspect.getattr_static(kind, member, None) is not None for kind in stored.types)
            )
            and not any(inspect.getattr_static(kind, member, None) is not None for kind in native.types)
        ):
            label = ast.unparse(node)
            _reject(f'`{label}` reads a field of a value Python receives as a native; use the binding directly.')

    def fresh(self, prefix: str) -> str:
        """Reserve a compiler-generated local name that shadows no source or module name."""
        name = f'{prefix}_{len(self.locals)}'
        while name in self.locals or name in self.function.__globals__:
            name += '_value'
        self.locals.add(name)
        return name

    def append(self, step: GraphStep, *, effectful: bool = False) -> None:
        """Place a step after every step of the previous stage, joining an open `dataflow()` stage."""
        if not self.joining:
            self.stages.append([])
            self.ordered = None
        self.joining = self.dataflow is not None
        previous = self.stages[-2] if len(self.stages) > 1 else []
        self.edges.extend(OrderDependency(source=source, target=step.id) for source in previous)
        if self.dataflow is not None:
            if isinstance(step, TaskCall):
                # Submitted function tasks overlap; in-process ones would run to completion first.
                step = replace(step, parallel=True)
            if effectful:
                if self.ordered is not None:
                    self.edges.append(OrderDependency(source=self.ordered, target=step.id))
                self.ordered = step.id
        self.effectful |= effectful
        self.stages[-1].append(step.id)
        self.steps.append(step)

    def stage(self, statement: ast.With, future: Sequence[ast.stmt]) -> None:
        """Compile a `with dataflow():` body as one stage."""
        _check_dataflow_block(self, statement)
        self.dataflow, self.joining = statement, False
        _compile_body(self, statement.body, future)
        self.dataflow, self.joining = None, False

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
        effectful = (
            any(symbol.is_imported() for symbol in symbols)
            or any(
                name not in _PURE_BUILTINS or name in self.function.__globals__
                for name in required - self.locals - _SYNTHESIZED_NAMES
            )
            or any(
                not isinstance(declaration, LeafPortDeclaration)
                or declaration.types is None
                or not all(kind in _SCALARS for kind in declaration.types)
                for _, declaration in (*inputs.fields, *outputs.fields)
            )
        )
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
                name=self._claim_step_label(f'python_block_{step_id}', None),
                source=source,
                module=self.function.__module__,
                input_type=inputs,
                output_declaration=outputs,
                source_lines=_source_lines(self.function, body),
            ),
            effectful=effectful,
        )
        for name in sorted(writes):
            self.bindings[name] = Endpoint(name, step_id)

    def _is_options_call(self, node: ast.expr) -> bool:
        """Distinguish a caller configuration from a process invocation."""
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'bind':
            return True
        return _is_partial_call(self, node)

    def _claim_step_label(self, name: str, alias: str | None) -> str:
        """Reserve a step label in this graph, also used for provenance call links."""
        if alias is not None:
            if alias in self.aliases:
                _reject(f"call-site name '{alias}' is already in use.")
            self.aliases.add(alias)
            return alias
        index = self.call_counts.get(name, 0) + 1
        label = name if index == 1 else f'{name}_{index}'
        while label in self.aliases:
            index += 1
            label = f'{name}_{index}'
        self.call_counts[name] = index
        self.aliases.add(label)
        return label

    def boundary(self, statement: ast.Assign | ast.AnnAssign, call: ast.Call, callee: _Callee) -> None:
        target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
        if isinstance(statement, ast.Assign) and len(statement.targets) != 1:
            _reject('task results require a single target: one name, or a tuple of names.')
        names = _target_names(target)
        handle = callee.handle
        if not isinstance(handle, (FunctionTaskHandle, CalcJobTaskHandle, WorkChainTaskHandle, PythonBlockGraphHandle)):
            _reject(
                f'`{ast.unparse(call.func)}` holds a stored graph without a source declaration; '
                'call a `@graph` declaration instead.'
            )
        if isinstance(handle, (FunctionTaskHandle, PythonBlockGraphHandle)):
            _check_function_boundary(handle)
        # Reserve explicit names before nested calls generate theirs; nested graphs build on first read.
        label = self._claim_step_label(callee.name, callee.alias)
        if callee.catch and not _catchable(handle):
            _reject('`catch=True` requires a task with declared failures.')
        # Bind before reading the callee contract: a nested graph builds, and runs its checker, on first read.
        inputs = _boundary_inputs(handle)
        ordered = _bind_arguments(call, handle, callee.fixed, inputs, label)
        prewired = [(port, item) for port, item in ordered if isinstance(item, Endpoint)]
        to_eval = [(port, item) for port, item in ordered if not isinstance(item, Endpoint)]
        literals, wired = self.arguments(to_eval, inputs)
        step_id = StepId(len(self.steps))
        for port, endpoint in prewired:
            self.wire_endpoint(endpoint, step_id, port)
        for port, endpoint in wired:
            self.wire_endpoint(endpoint, step_id, port)
        step: TaskCall | GraphCall
        if isinstance(handle, PythonBlockGraphHandle):
            step = GraphCall(id=step_id, name=label, body=handle._require_template(), inputs=literals)
            result_port, result_declaration = step.body.result_port, step.body.result_declaration
        else:
            step = TaskCall(id=step_id, name=label, spec=handle._task_spec, catch=callee.catch, inputs=literals)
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
        self, ordered: Sequence[tuple[str, ast.expr | Endpoint]], inputs: PortNamespaceDeclaration
    ) -> tuple[dict[str, t.Any], list[tuple[str, Endpoint]]]:
        """Wire each argument to the endpoint supplying it, placing finite JSON literals directly.

        Live bindings and their declared fields wire directly, so task-created nodes keep
        their provenance. Other expressions evaluate in one preceding block, in source order.
        """
        literals: dict[str, t.Any] = {}
        wired: dict[str, Endpoint] = {}
        computed: dict[str, str] = {}
        statements: list[ast.stmt] = []
        for port, value in ordered:
            if isinstance(value, Endpoint):
                wired[port] = value
                continue
            if (selection := self.reference(value)) is not None:
                wired[port] = selection.endpoint
                continue
            if isinstance(value, ast.Constant):
                try:
                    literals[port] = json_default(value.value)
                except GraphTypeCheckError:
                    pass
                else:
                    continue
            name = self.fresh('python_block_argument')
            self.declarations[name] = runtime_declaration(inputs.select(port))
            computed[port] = name
            assignment = ast.Assign(targets=[ast.Name(id=name, ctx=ast.Store())], value=value)
            statements.append(ast.fix_missing_locations(ast.copy_location(assignment, value)))
        uses = [ast.Expr(value=ast.Name(id=name, ctx=ast.Load())) for name in computed.values()]
        self.block(statements, uses)
        wired.update((port, self.bindings[name]) for port, name in computed.items())
        return literals, [(port, wired[port]) for port, _ in ordered if port not in literals]

    def _evaluate_fixed(self, callee: _Callee) -> _Callee:
        """Evaluate a configured caller's fixed AST inputs once, keeping literals and endpoints as is.

        Namespace displays stay unevaluated so they merge with call-site displays at each call.
        """
        inputs = _boundary_inputs(callee.handle)
        to_eval = [
            (port, expression)
            for port, expression in callee.fixed.items()
            if not isinstance(expression, (Endpoint, ast.Dict))
        ]
        literals, wired = self.arguments(to_eval, inputs)
        by_port = dict(wired)
        fixed: dict[str, ast.expr | Endpoint] = {}
        for port, expression in callee.fixed.items():
            if port in literals:
                fixed[port] = expression
            elif port in by_port:
                fixed[port] = by_port[port]
            else:
                fixed[port] = expression
        return _Callee(callee.handle, callee.name, callee.alias, callee.catch, fixed)

    def declaration(self, name: str) -> PortDeclaration:
        endpoint = self.bindings[name]
        declaration = (
            declaration_at(self.inputs, endpoint.port)
            if endpoint.step is None
            else output_binding_at(self.steps[endpoint.step], endpoint.port)
        )
        if isinstance(declaration, (LeafType, NamespaceType)):
            declaration = required_declaration(declaration)
        assert isinstance(declaration, (PortNamespaceDeclaration, LeafPortDeclaration))
        return declaration

    def region(self, body: list[ast.stmt], outputs: set[str]) -> tuple[GraphIR, bool]:
        """Compile a branch arm or loop body; return it and whether it contains an effectful step."""
        child = _BlockCompiler(self.function)
        # `dataflow()` is lexical: arms and loop bodies inside a block belong to it.
        child.dataflow = self.dataflow
        child.declarations = self.declarations.copy()
        child.locals = self.locals.copy()
        child.enclosing = self
        child.configured = dict(self.configured)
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
            outputs={
                name: _output_tree(_Selection(child.bindings[name], child.declaration(name)))
                for name in sorted(outputs)
            },
        ), child.effectful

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
        _ = ast.fix_missing_locations(ast.copy_location(assignment, test))
        use = ast.Expr(value=ast.Name(id=name, ctx=ast.Load()))
        self.block([assignment], [*future, use])
        return name, assignment

    def _match_condition(self, test: ast.expr) -> tuple[Endpoint, _ConditionTest, tuple[str, str] | None] | None:
        """Recognize `is None` and enum identity tests on live bindings, without evaluating Python."""
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Is, ast.IsNot))):
            return None
        [comparator] = test.comparators
        negated = isinstance(test.ops[0], ast.IsNot)
        for operand, other in ((test.left, comparator), (comparator, test.left)):
            if isinstance(other, ast.Constant) and other.value is None:
                selection = self.reference(operand)
                if selection is None:
                    return None
                return selection.endpoint, ('is_not_none' if negated else 'is_none'), None
            member = self._enum_member(other)
            if member is not None:
                selection = self.reference(operand)
                if selection is None:
                    return None
                return selection.endpoint, ('is_not_member' if negated else 'is_member'), member
        return None

    def _enum_member(self, node: ast.expr) -> tuple[str, str] | None:
        """Resolve an enum member access to its loader identifier and member name."""
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
            return None
        enum = self.function.__globals__.get(node.value.id)
        if not (inspect.isclass(enum) and issubclass(enum, ExitCodeEnum)):
            return None
        if node.attr not in enum.__members__:
            _reject(f'`{node.attr}` is not a member of `{node.value.id}`; check the spelling instead.')
        return get_object_loader().identify_object(enum), node.attr

    def control(self, statement: ast.If | ast.While, future: Sequence[ast.stmt]) -> None:
        _validate_statement(ast.Expr(value=statement.test), None, self)
        recognized = self._match_condition(statement.test) if isinstance(statement, ast.If) else None
        if recognized is None:
            condition, update = self.condition(statement.test, [statement, *future])
            predicate: Endpoint = self.bindings[condition]
            condition_test: t.Literal['truthy', 'is_none', 'is_not_none', 'is_member', 'is_not_member'] = 'truthy'
            condition_member: tuple[str, str] | None = None
        else:
            predicate, condition_test, condition_member = recognized
            condition, update = '', None
        assigned = _names([statement], ast.Store)
        if isinstance(statement, ast.If):
            outputs = assigned & _names(future, ast.Load)
            body, effectful = self.region(statement.body, outputs)
            otherwise, otherwise_effectful = self.region(statement.orelse, outputs)
            effectful |= otherwise_effectful
            step_id = StepId(len(self.steps))
            step: BranchControl | LoopControl = BranchControl(
                id=step_id,
                name=self._claim_step_label(f'branch_{step_id}', None),
                body=body,
                otherwise=otherwise,
                predicate=predicate,
                condition_test=condition_test,
                condition_member=condition_member,
            )
        else:
            if statement.orelse:
                _reject('boundary-crossing while/else is not supported.')
            assert update is not None
            outputs = (self.bindings.keys() & (_names([statement], ast.Load) | _names(future, ast.Load))) | {condition}
            missing = (assigned & _names(future, ast.Load)) - self.bindings.keys()
            if missing:
                _reject(f'loop-carried local `{sorted(missing)[0]}` needs a binding before the loop (zero iterations).')
            initial = PortNamespaceDeclaration(fields=tuple((name, self.declaration(name)) for name in sorted(outputs)))
            body, effectful = self.region([*statement.body, update], outputs)
            step_id = StepId(len(self.steps))
            step = LoopControl(
                id=step_id,
                name=self._claim_step_label(f'loop_{step_id}', None),
                body=body,
                initial_state=initial,
                condition_port=condition,
            )
        for name, _ in body.input_declaration.fields:
            self.wire(name, step_id, name)
        self.append(step, effectful=effectful)
        for name in outputs:
            self.bindings[name] = Endpoint(name, step_id)


def _target_names(target: ast.expr) -> list[str]:
    """Return the names a call result binds: one name, or a tuple of names unpacking every output."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple) and target.elts and all(isinstance(elt, ast.Name) for elt in target.elts):
        return [t.cast(ast.Name, elt).id for elt in target.elts]
    _reject('task results require one name, or a tuple of names unpacking every declared output.')


def _is_partial_call(compiler: _BlockCompiler, call: ast.Call) -> bool:
    """Recognize `partial(...)` syntax resolving to `functools.partial`, unless shadowed."""
    func = call.func
    if isinstance(func, ast.Name) and func.id in compiler.configured:
        return False
    return compiler.resolve(func) is functools.partial


def _constant(value: object) -> ast.expr:
    """Build a constant expression for a finite JSON value."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return ast.Constant(value=value)
    if isinstance(value, list):
        return ast.List(elts=[_constant(item) for item in value], ctx=ast.Load())
    if isinstance(value, dict):
        return ast.Dict(keys=[_constant(key) for key in value], values=[_constant(item) for item in value.values()])
    msg = f'non-JSON value {value!r} cannot travel as a fixed input.'
    raise AssertionError(msg)


def _fixed_constants(values: Mapping[str, t.Any]) -> dict[str, ast.expr]:
    """Convert module-level fixed runtime values to constant expressions."""
    fixed: dict[str, ast.expr] = {}
    for port, value in values.items():
        try:
            literal = json_default(value)
        except GraphTypeCheckError:
            _reject(f'`partial()` fixed inputs must be finite JSON values; input `{port}` is not one.')
        fixed[port] = _constant(literal)
    return fixed


def _merge_dicts(first: ast.Dict, second: ast.Dict) -> ast.Dict:
    """Overlay one mapping display on another, merging shared nested mappings."""

    def key_of(node: ast.expr | None) -> str | None:
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    keys = [key_of(key) for key in first.keys]
    merged_keys = list(first.keys)
    merged_values = list(first.values)
    for key, item in zip(second.keys, second.values):
        name = key_of(key)
        if name is not None and name in keys:
            old = merged_values[keys.index(name)]
            if isinstance(old, ast.Dict) and isinstance(item, ast.Dict):
                merged_values[keys.index(name)] = _merge_dicts(old, item)
            else:
                merged_values[keys.index(name)] = item
        else:
            merged_keys.append(key)
            merged_values.append(item)
    return ast.Dict(keys=merged_keys, values=merged_values)


def _checked_fixed_merge(
    old: Mapping[str, ast.expr | Endpoint],
    new: Mapping[str, ast.expr | Endpoint],
    inputs: PortNamespaceDeclaration,
    label: str,
) -> dict[str, ast.expr | Endpoint]:
    """Combine fixed inputs, merging spelled namespaces and rejecting overlaps."""
    merged: dict[str, ast.expr | Endpoint] = dict(old)
    for port, expression in new.items():
        try:
            declared = inputs.select(port)
        except KeyError:
            _reject(f'{port!r} is not an input of {label!r}; check the spelling instead.')
        if port in merged:
            previous = merged[port]
            if (
                isinstance(previous, ast.Dict)
                and isinstance(expression, ast.Dict)
                and isinstance(declared, PortNamespaceDeclaration)
            ):
                merged[port] = _merge_dicts(previous, expression)
            else:
                _reject(f'input {port!r} is already fixed by `partial()`.')
        else:
            merged[port] = expression
    return merged


def _merge_fixed_inputs(
    fixed: Mapping[str, ast.expr | Endpoint],
    explicit: Mapping[str, ast.expr | Endpoint],
    inputs: PortNamespaceDeclaration,
    label: str,
) -> list[tuple[str, ast.expr | Endpoint]]:
    """Combine fixed and explicit arguments in wiring order, merging spelled namespaces."""
    merged = _checked_fixed_merge({}, fixed, inputs, label)
    merged = _checked_fixed_merge(merged, explicit, inputs, label)
    return list(merged.items())


def _source_lines(function: Callable[..., t.Any], body: Sequence[ast.stmt]) -> tuple[int, int]:
    """Return the first and last line of block statements in the file declaring the graph.

    Statements hold lines relative to the parsed declaration, which starts at the first
    decorator line; synthesized argument and condition assignments carry the location of
    the source expression they bind.
    """
    offset = function.__code__.co_firstlineno - 1
    first = min(statement.lineno for statement in body)
    last = max(statement.end_lineno or statement.lineno for statement in body)
    return first + offset, last + offset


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
    allowed: set[int] = set()
    if boundary is not None:
        allowed = {id(node) for node in ast.walk(boundary.func)}
    callees = {id(node.func) for node in ast.walk(statement) if isinstance(node, ast.Call)}
    for node in _tracked_references(statement, compiler):
        if id(node) in allowed:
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
        _reject('helpers run as plain Python; call the helper without graph call-site options.')


def _boundary_inputs(handle: _Boundary) -> PortNamespaceDeclaration:
    """Return the input contract a call site binds its arguments against."""
    if isinstance(handle, PythonBlockGraphHandle):
        return handle._require_template().input_declaration
    return handle._task_spec.input_declaration


def _bind_arguments(
    call: ast.Call,
    handle: _Boundary,
    fixed: Mapping[str, ast.expr | Endpoint],
    inputs: PortNamespaceDeclaration,
    label: str,
) -> list[tuple[str, ast.expr | Endpoint]]:
    """Map call-site arguments to input ports in source order, as compiled graphs bind them.

    Only explicitly passed arguments bind; omitted defaulted parameters stay absent
    so the callee fills them at launch. Values are always source expressions.
    """
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(kw.arg is None for kw in call.keywords):
        _reject('starred task/graph arguments are not supported.')
    if any(isinstance(node, ast.NamedExpr) for node in ast.walk(call)):
        _reject('assignment expressions in task/graph arguments are not supported.')
    if isinstance(handle, (CalcJobTaskHandle, WorkChainTaskHandle)):
        if call.args:
            _reject(f'`{label}` takes named inputs only; pass each input by name instead.')
        explicit = {t.cast(str, keyword.arg): keyword.value for keyword in call.keywords}
        runtime_paths = handle._task_spec.runtime_input_paths()
    else:
        explicit = _bind_function_arguments(call, label, inspect.signature(handle).parameters, fixed)
        runtime_paths = frozenset()
    for port in explicit:
        try:
            inputs.select(port)
        except KeyError:
            _reject(f'{port!r} is not an input of {label!r}; check the spelling instead.')
    merged = _merge_fixed_inputs(fixed, explicit, inputs, label)
    if missing := _missing_inputs(inputs, dict(merged), runtime_paths):
        _reject(
            'required inputs must be wired before the graph is stored; '
            f'task {label!r} is missing required inputs: {missing}; pass them as call arguments.'
        )
    return merged


def _bind_function_arguments(
    call: ast.Call,
    label: str,
    parameters: Mapping[str, inspect.Parameter],
    fixed: Mapping[str, ast.expr | Endpoint],
) -> dict[str, ast.expr]:
    """Bind arguments in signature order while leaving configured inputs fixed."""
    order = [
        name
        for name, parameter in parameters.items()
        if name not in fixed
        and parameter.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(call.args) > len(order):
        _reject(
            'positional arguments follow declared input order, so extras map to nothing; '
            f'too many positional arguments for `{label}`; drop the extras.'
        )
    bound = dict(zip(order, call.args))
    for keyword in call.keywords:
        port = t.cast(str, keyword.arg)
        if port in bound:
            _reject(f'one port takes one value; duplicate input {port!r}; pass it once.')
        parameter = parameters.get(port)
        if parameter is not None and parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            _reject(f'`{label}` takes `{port}` by position only.')
        bound[port] = keyword.value
    return bound


def _missing_inputs(
    inputs: PortNamespaceDeclaration, merged: Mapping[str, ast.expr | Endpoint], runtime_paths: frozenset[str]
) -> list[str]:
    """Return required input ports with no wired argument and no runtime configuration path."""
    missing: list[str] = []
    for name, declaration in inputs.fields:
        if name in merged:
            continue
        if any(name == prefix or name.startswith(f'{prefix}.') for prefix in runtime_paths):
            continue
        if isinstance(declaration, PortNamespaceDeclaration):
            if declaration.required:
                missing.append(name)
        elif declaration.required and declaration.default is UNSPECIFIED:
            missing.append(name)
    return missing


def _is_leaf_hint(hint: object) -> bool:
    """Return whether an annotation describes one stored leaf: a scalar, their union, or one node."""
    if isinstance(hint, type):
        return issubclass(hint, _SCALARS) or issubclass(hint, Data)
    return t.get_origin(hint) in (t.Union, UnionType) and all(
        isinstance(arg, type) and (arg is type(None) or issubclass(arg, _SCALARS)) for arg in t.get_args(hint)
    )


def _is_return_hint(hint: object) -> bool:
    """Return whether an annotation fits a recorded graph return: any port-compatible contract."""
    try:
        _ = declaration_for_annotation(hint, include_defaults=False)
    except (GraphTypeCheckError, GraphLanguageError, TypeError):
        return False
    return True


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


def _boundary_assignment(statement: ast.stmt, compiler: _BlockCompiler) -> tuple[ast.Call, _Callee] | None:
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return None
    call = statement.value
    if not isinstance(call, ast.Call):
        return None
    callee = compiler._resolve_callee(call.func)
    if callee is None:
        return None
    return call, callee


def _resolve_configured(statement: ast.stmt, compiler: _BlockCompiler) -> tuple[str, _Callee] | None:
    """Resolve a configured-caller assignment to its name and callee, without emitting blocks."""
    if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
        return None
    target = statement.targets[0] if isinstance(statement, ast.Assign) else statement.target
    if (
        not isinstance(target, ast.Name)
        or (isinstance(statement, ast.Assign) and len(statement.targets) != 1)
        or not isinstance(statement.value, ast.Call)
    ):
        return None
    call = statement.value
    name = target.id
    if isinstance(call.func, ast.Attribute) and call.func.attr == 'bind':
        if isinstance(call.func.value, ast.Call) and not compiler._is_options_call(call.func.value):
            _reject('apply `bind()` before invoking the target.')
        receiver = compiler._resolve_callee(call.func.value)
        if receiver is None:
            return None
        if name in compiler.bindings or name in compiler.configured:
            _reject(f'configured caller `{name}` cannot be reassigned.')
        if compiler.enclosing is not None:
            _reject('bind a configured caller to one name at the graph body level.')
        alias, catch = compiler._bind_options(call)
        return name, _Callee(
            receiver.handle,
            receiver.name,
            alias if alias is not None else receiver.alias,
            catch if catch is not None else receiver.catch,
            receiver.fixed,
        )
    if not _is_partial_call(compiler, call):
        return None
    if len(call.args) != 1 or isinstance(call.args[0], ast.Starred):
        _reject('`partial()` requires one positional target and fixed inputs by keyword.')
    if not call.keywords or any(keyword.arg is None for keyword in call.keywords):
        _reject('`partial()` requires at least one explicit keyword input.')
    receiver = compiler._resolve_callee(call.args[0])
    if receiver is None:
        return None
    if name in compiler.bindings or name in compiler.configured:
        _reject(f'configured caller `{name}` cannot be reassigned.')
    if compiler.enclosing is not None:
        _reject('bind a configured caller to one name at the graph body level.')
    inputs = _boundary_inputs(receiver.handle)
    fixed = {t.cast(str, keyword.arg): keyword.value for keyword in call.keywords}
    for expression in fixed.values():
        if compiler.reference(expression) is None:
            _validate_statement(ast.Expr(value=expression), None, compiler)
    merged = _checked_fixed_merge(receiver.fixed, fixed, inputs, receiver.name)
    return name, _Callee(receiver.handle, receiver.name, receiver.alias, receiver.catch, merged)


def _contains_tracked(statement: ast.stmt, compiler: _BlockCompiler) -> bool:
    if _tracked_references(statement, compiler):
        return True
    return any(
        isinstance(node, ast.Call) and compiler._resolve_callee(node.func) is not None for node in ast.walk(statement)
    )


def _rebind_target(statement: ast.stmt) -> ast.expr | None:
    """Return the referenced value of a bare `name = ...` rebinding statement, if it has that shape."""
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, (ast.Name, ast.Attribute, ast.Subscript))
    ):
        return statement.value
    return None


def _check_dataflow_block(compiler: _BlockCompiler, statement: ast.With) -> None:
    """Reject a `with` statement that is not a `dataflow()` block the body can open here."""
    item = statement.items[0]
    call = item.context_expr
    if (
        len(statement.items) != 1
        or item.optional_vars is not None
        or not isinstance(call, ast.Call)
        or call.args
        or call.keywords
        or compiler.resolve(call.func) is not dataflow
    ):
        _reject('only `with dataflow():` is supported here; for other context managers, move it into a task.')
    if any(isinstance(node, ast.Return) for node in ast.walk(statement)):
        _reject('a `dataflow` block cannot return; move the return outside it.')
    if compiler.dataflow is not None:
        line = inspect.getsourcelines(compiler.function)[1] + compiler.dataflow.lineno - 1
        _reject(
            f'already inside `dataflow()` (opened at line {line}); a nested block has no effect, '
            'because the enclosing block covers its call sites; remove the inner `with dataflow():`.'
        )


def _compile_body(compiler: _BlockCompiler, body: list[ast.stmt], future: Sequence[ast.stmt]) -> None:
    pending: list[ast.stmt] = []
    for index, statement in enumerate(body):
        remaining = [*body[index + 1 :], *future]
        if isinstance(statement, ast.With):
            compiler.block(pending, [statement, *remaining])
            pending = []
            compiler.stage(statement, remaining)
            continue
        if isinstance(statement, (ast.If, ast.While)) and _contains_tracked(statement, compiler):
            compiler.block(pending, [statement, *remaining])
            pending = []
            compiler.control(statement, remaining)
            continue
        configured = _resolve_configured(statement, compiler)
        if configured is not None:
            name, options = configured
            compiler.block(pending, [statement, *remaining])
            pending = []
            compiler.configured[name] = compiler._evaluate_fixed(options)
            continue
        if (rebound := _rebind_target(statement)) is not None:
            _validate_statement(statement, None, compiler)
            compiler.block(pending, [statement, *remaining])
            pending = []
            assert isinstance(statement, ast.Assign) and isinstance(statement.targets[0], ast.Name)
            selection = compiler.reference(rebound)
            if selection is not None and (
                selection.endpoint.step is None or not isinstance(compiler.steps[selection.endpoint.step], PythonBlock)
            ):
                # A pure rebinding aliases the endpoint without computing; the contract travels with it.
                compiler.bindings[statement.targets[0].id] = selection.endpoint
                compiler.declarations[statement.targets[0].id] = runtime_declaration(selection.declaration)
                continue
            pending.append(statement)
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


def _return_mapping(compiler: _BlockCompiler, returned: ast.Dict, prefix: str = '') -> dict[str, OutputTree]:
    """Lower a returned mapping to named endpoint trees, expanding nested namespaces."""
    outputs: dict[str, OutputTree] = {}
    for key, value in zip(returned.keys, returned.values, strict=True):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or not key.value.isidentifier():
            _reject('graph output names become port names; name each output with a quoted name.')
        path = f'{prefix}{key.value}'
        if key.value in outputs:
            _reject(f'duplicate graph output `{path}`; name each output once.')
        if isinstance(value, ast.Dict):
            outputs[key.value] = _return_mapping(compiler, value, f'{path}.')
            continue
        selection = compiler.reference(value) if isinstance(value, (ast.Name, ast.Attribute, ast.Subscript)) else None
        if selection is None:
            _reject(
                f'graph output `{path}` must return an existing task-created node, not a newly computed plain value.'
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
        body[-2:] = [ast.fix_missing_locations(ast.copy_location(statement, call)) for statement in body[-2:]]
    locals_ = _names(body, ast.Store) | compiler.bindings.keys()
    if any(_is_tracked(function.__globals__.get(name)) for name in locals_):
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
            if returned.id in compiler.configured:
                _reject('a configured caller is not a graph value.')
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
            typehints = {'result': t.get_args(hint) or (hint,)} if _is_leaf_hint(hint) else {}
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
