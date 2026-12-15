###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Two-tier graph validation: boundary checks always run; `mypy` optionally checks and infers.

Tier 1 (structural, port, and boundary checks in `python_blocks` and `validate`) always runs,
needs no extra dependency, and completes in milliseconds. Tier 2 runs `mypy` in-process through
its Python API when it is installed, and reports only the diagnostics inside the graph
function's own source range; import and analysis failures stay fatal. With tier 2 active,
the inferred live-local types seed compilation, so annotations are only required where
`mypy` cannot infer a supported type. Without tier 2, annotations are required at every
boundary crossing, and runtime value checks remain the last resort for genuinely dynamic
values.

The `mypy` configuration resolves in this order: an explicit `config_file` argument, the
`graphs.mypy_config` configuration option, `mypy` project discovery started from the
declaring module's directory (`mypy.ini`, `.mypy.ini`, `pyproject.toml`, `setup.cfg`, up to
the repository root, then the user configuration), and finally `mypy` defaults. Discovery
starts from the source, so the result is independent of the caller's working directory.
"""

from __future__ import annotations

import configparser
import contextlib
import functools
import gc
import inspect
import io
import json
import os
import pathlib
import sys
import tokenize
import typing as t
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import GenericAlias

from aiida.common.exceptions import GraphTypeCheckError
from aiida.common.log import AIIDA_LOGGER

if t.TYPE_CHECKING:
    from mypy import nodes as mypy_nodes

LOGGER = AIIDA_LOGGER.getChild('engine.graphs.typecheck')

Severity: t.TypeAlias = t.Literal['error', 'warning', 'note']

# Mirrors `mypy.defaults.CONFIG_NAMES` and `SHARED_CONFIG_NAMES`, in mypy's search order.
_CONFIG_NAMES: t.Final = ('mypy.ini', '.mypy.ini', 'pyproject.toml', 'setup.cfg')
_REPOSITORY_MARKERS: t.Final = ('.git', '.hg')


@dataclass(frozen=True)
class Diagnostic:
    """One `mypy` diagnostic located in a source file.

    :param path: resolved path of the file the diagnostic refers to.
    :param line: 1-based line number, or a negative value if unavailable.
    :param column: zero-based starting byte offset on the line.
    :param end_line: 1-based line number of the range end.
    :param end_column: exclusive ending byte offset on the end line.
    """

    path: pathlib.Path
    line: int
    severity: Severity
    message: str
    code: str | None = None
    column: int = -1
    end_line: int = -1
    end_column: int = -1

    def __str__(self) -> str:
        location = str(self.path)
        if self.line > 0:
            location += f':{self.line}'
            if self.column >= 0:
                location += f':{self.column + 1}'
        code = f'  [{self.code}]' if self.code else ''
        return f'{location}: {self.severity}: {self.message}{code}'

    def render(self, source: Sequence[str]) -> str:
        """Show the affected line and underline the available range on that line."""
        header = str(self)
        if not 1 <= self.line <= len(source) or self.column < 0:
            return header
        line = source[self.line - 1]
        encoded = line.encode('utf-8')
        if self.column > len(encoded):
            return header
        offset = len(encoded[: self.column].decode('utf-8', errors='ignore').expandtabs())
        line = line.expandtabs()
        if self.end_line == self.line and self.end_column > self.column:
            end = len(encoded[: self.end_column].decode('utf-8', errors='ignore').expandtabs())
        elif self.end_line > self.line:
            end = len(line)
        else:
            end = offset + 1
        return f'{header}\n{line}\n{" " * offset}^{"~" * max(0, end - offset - 1)}'

    @classmethod
    def from_line(cls, line: str) -> Diagnostic | None:
        """Decode a structured diagnostic; plain-text build failures are reported verbatim."""
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            return None
        return cls(
            path=pathlib.Path(item['file']).resolve(),
            line=item['line'],
            severity=item['severity'],
            message=item['message'],
            code=item['code'],
            column=item['column'],
            end_line=item['end_line'],
            end_column=item['end_column'],
        )


@functools.cache
def _report_tier1_only() -> None:
    LOGGER.report(
        'graph declarations are validated without static type checking because `mypy` is not installed; '
        'install `aiida-core[typecheck]` to enable it.'
    )


def _read_mypy_config_option() -> str | None:
    """Return the `graphs.mypy_config` option, rejecting blank paths."""
    from aiida.manage.configuration import get_config_option

    value = get_config_option('graphs.mypy_config')
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        msg = f'the `graphs.mypy_config` option must name a mypy configuration file, got {value!r}.'
        raise GraphTypeCheckError(msg)
    return value


def _declares_mypy(path: pathlib.Path) -> bool:
    """Return whether `path` is a configuration file mypy would read, mirroring mypy's discovery."""
    if not path.is_file():
        return False
    if path.name == 'pyproject.toml':
        if sys.version_info >= (3, 11):
            import tomllib
        else:
            import tomli as tomllib  # mypy depends on `tomli` before Python 3.11

        with path.open('rb') as handle:
            return 'mypy' in tomllib.load(handle).get('tool', {})
    if path.name == 'setup.cfg':
        parser = configparser.RawConfigParser()
        _ = parser.read(path)
        return parser.has_section('mypy')
    return True


def _discover_config_file(start: pathlib.Path) -> pathlib.Path | None:
    """Return the configuration mypy would discover when run from `start`."""
    from mypy.defaults import USER_CONFIG_FILES

    for directory in (start, *start.parents):
        for name in _CONFIG_NAMES:
            if _declares_mypy(directory / name):
                return directory / name
        if any((directory / marker).exists() for marker in _REPOSITORY_MARKERS):
            break
    for user_file in USER_CONFIG_FILES:
        if pathlib.Path(user_file).is_file():
            return pathlib.Path(user_file)
    return None


def _resolve_config_file(explicit: str | os.PathLike[str] | None, *, start: pathlib.Path) -> pathlib.Path | None:
    """Resolve the mypy configuration: argument, option, project discovery, then default."""
    if explicit is not None:
        candidate = pathlib.Path(explicit)
        if not candidate.is_file():
            msg = f'mypy configuration file `{candidate}` does not exist.'
            raise GraphTypeCheckError(msg)
        return candidate
    option = _read_mypy_config_option()
    if option is not None:
        candidate = pathlib.Path(option)
        if not candidate.is_file():
            msg = f'mypy configuration file `{candidate}` from the `graphs.mypy_config` option does not exist.'
            raise GraphTypeCheckError(msg)
        return candidate
    return _discover_config_file(start)


def _cache_dir() -> pathlib.Path:
    from aiida.manage.configuration.settings import AiiDAConfigDir

    return AiiDAConfigDir.get() / 'cache' / 'mypy'


@contextlib.contextmanager
def _preserved_interpreter_state(source_dir: pathlib.Path) -> Iterator[None]:
    """Restore process-wide settings that an in-process `mypy` run changes for its own speed."""
    recursion_limit = sys.getrecursionlimit()
    gc_threshold = gc.get_threshold()
    config_dir = os.environ.get('MYPY_CONFIG_FILE_DIR')
    mypypath = os.environ.get('MYPYPATH')
    # Resolve sibling imports from the declaring module's directory, as a run from that
    # directory would, regardless of the caller's working directory or the daemon's.
    os.environ['MYPYPATH'] = f'{source_dir}{os.pathsep}{mypypath}' if mypypath else str(source_dir)
    try:
        yield
    finally:
        sys.setrecursionlimit(recursion_limit)
        gc.set_threshold(*gc_threshold)
        if config_dir is None:
            _ = os.environ.pop('MYPY_CONFIG_FILE_DIR', None)
        else:
            os.environ['MYPY_CONFIG_FILE_DIR'] = config_dir
        if mypypath is None:
            _ = os.environ.pop('MYPYPATH', None)
        else:
            os.environ['MYPYPATH'] = mypypath


def _read_source(path: pathlib.Path, *, label: str) -> str:
    """Return the decoded source of the declaring module, detecting its declared encoding."""
    try:
        data = path.read_bytes()
    except OSError as exception:
        msg = f'graph source `{path}` cannot be read for type checking: {exception}.'
        raise GraphTypeCheckError(msg) from exception
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding)
    except (LookupError, SyntaxError, UnicodeDecodeError) as exception:
        msg = f'Python block validation failed: {label} could not decode `{path}`: {exception}.'
        raise GraphTypeCheckError(msg) from exception


def _mypy_to_annotation(mypy_type: object) -> object | None:
    """Map an inferred `mypy` type onto a supported live-local annotation.

    Returns `typing.Any` for genuinely dynamic types and `None` for assignments that
    carry no information (missing types, `None`), which the caller skips.
    """
    from mypy.types import AnyType, Instance, LiteralType, NoneType, TupleType, UninhabitedType, UnionType

    if mypy_type is None or isinstance(mypy_type, (NoneType, UninhabitedType)):
        return None
    if isinstance(mypy_type, AnyType):
        return t.Any
    if isinstance(mypy_type, LiteralType):
        return _mypy_to_annotation(mypy_type.fallback)
    if isinstance(mypy_type, UnionType):
        return t.Any
    if isinstance(mypy_type, TupleType):
        return t.Any
    if isinstance(mypy_type, Instance):
        fullname = mypy_type.type.fullname
        if fullname in ('builtins.bool', 'builtins.int', 'builtins.float', 'builtins.str'):
            return {'builtins.bool': bool, 'builtins.int': int, 'builtins.float': float, 'builtins.str': str}[fullname]
        if fullname == 'builtins.list' and len(mypy_type.args) == 1:
            member = _mypy_to_annotation(mypy_type.args[0])
            if member is not None and member is not t.Any:
                return GenericAlias(list, member)
            return t.Any
        if (
            fullname == 'builtins.dict'
            and len(mypy_type.args) == 2
            and isinstance(mypy_type.args[0], Instance)
            and mypy_type.args[0].type.fullname == 'builtins.str'
        ):
            member = _mypy_to_annotation(mypy_type.args[1])
            if member is not None and member is not t.Any:
                return GenericAlias(dict, (str, member))
            return t.Any
        return t.Any
    return t.Any


def _find_graph_function(
    tree: mypy_nodes.MypyFile, function: Callable[..., t.Any], *, start: int, end: int
) -> mypy_nodes.FuncDef | None:
    """Return the `mypy` node of the graph `function` among the module's top-level definitions."""
    from mypy.nodes import ClassDef, Decorator, FuncDef

    name = function.__name__
    candidates: list[mypy_nodes.FuncDef] = []
    definitions: list[mypy_nodes.Statement] = list(tree.defs)
    for definition in list(tree.defs):
        if isinstance(definition, ClassDef):
            definitions.extend(definition.defs.body)
    for definition in definitions:
        candidate: FuncDef | None = None
        if isinstance(definition, FuncDef) and definition.name == name:
            candidate = definition
        elif isinstance(definition, Decorator) and definition.func.name == name:
            candidate = definition.func
        if candidate is not None:
            candidates.append(candidate)
    if len(candidates) == 1:
        return candidates[0]
    for candidate in candidates:
        if start <= candidate.line <= end:
            return candidate
    return None


def _infer_annotations(function_node: mypy_nodes.FuncDef, type_map: Mapping[t.Any, t.Any]) -> dict[str, object]:
    """Infer live-local annotations from the checked `mypy` tree of one graph function."""
    from mypy.nodes import (
        AssignmentStmt,
        ForStmt,
        FuncDef,
        IfStmt,
        OperatorAssignmentStmt,
        WhileStmt,
        WithStmt,
    )

    collected: dict[str, list[object]] = {}

    def note(name: str, mypy_type: t.Any) -> None:
        annotation = _mypy_to_annotation(mypy_type)
        if annotation is not None:
            collected.setdefault(name, []).append(annotation)

    def visit_block(block: mypy_nodes.Block) -> None:
        for statement in block.body:
            visit(statement)

    def visit_names(target: mypy_nodes.Expression, mypy_type: t.Any) -> None:
        from mypy.nodes import NameExpr, TupleExpr

        if isinstance(target, NameExpr):
            note(target.name, mypy_type)
        elif isinstance(target, TupleExpr):
            for item in target.items:
                visit_names(item, t.Any)

    def visit(statement: mypy_nodes.Statement) -> None:
        from mypy.nodes import NameExpr

        if isinstance(statement, AssignmentStmt):
            # Explicitly annotated locals keep their declaration; only bare assignments infer.
            if statement.unanalyzed_type is None:
                rvalue_type = type_map.get(statement.rvalue)
                for lvalue in statement.lvalues:
                    visit_names(lvalue, rvalue_type)
        elif isinstance(statement, OperatorAssignmentStmt):
            if isinstance(statement.lvalue, NameExpr):
                note(statement.lvalue.name, type_map.get(statement.lvalue))
        elif isinstance(statement, IfStmt):
            # One block per `if`/`elif` condition, plus an optional `else` block.
            for block in statement.body:
                visit_block(block)
            if statement.else_body is not None:
                visit_block(statement.else_body)
        elif isinstance(statement, WhileStmt):
            visit_block(statement.body)
            if statement.else_body is not None:
                visit_block(statement.else_body)
        elif isinstance(statement, ForStmt):
            index = statement.index
            if isinstance(index, NameExpr):
                note(index.name, type_map.get(index))
            visit_block(statement.body)
            if statement.else_body is not None:
                visit_block(statement.else_body)
        elif isinstance(statement, WithStmt):
            for target in statement.target:
                if target is not None:
                    visit_names(target, type_map.get(target))
            visit_block(statement.body)
        elif isinstance(statement, FuncDef):
            return

    visit_block(function_node.body)
    seeds: dict[str, object] = {}
    for name, found in collected.items():
        keys = {_annotation_key(annotation) for annotation in found}
        seeds[name] = found[0] if len(keys) == 1 else t.Any
    return seeds


def _annotation_key(annotation: object) -> str:
    """Encode a supported live-local annotation as a comparable string."""
    if annotation is bool:
        return 'bool'
    if annotation is int:
        return 'int'
    if annotation is float:
        return 'float'
    if annotation is str:
        return 'str'
    if annotation is t.Any:
        return 'Any'
    origin = t.get_origin(annotation)
    arguments = t.get_args(annotation)
    if origin is list and len(arguments) == 1:
        return f'list[{_annotation_key(arguments[0])}]'
    if origin is dict and len(arguments) == 2 and arguments[0] is str:
        return f'dict[str,{_annotation_key(arguments[1])}]'
    msg = f'cannot compare unsupported inferred annotation `{annotation!r}`.'
    raise GraphTypeCheckError(msg)


def _is_import_failure(diagnostic: Diagnostic) -> bool:
    """Return whether the diagnostic reports a missing import, which stays fatal everywhere."""
    return diagnostic.code in ('import', 'import-not-found') or diagnostic.message.startswith(
        'Cannot find implementation or library stub'
    )


@dataclass(frozen=True)
class StaticCheck:
    """Outcome of tier-2 checking: inferred seeds plus any deferred scoped error."""

    seeds: dict[str, object]
    error: GraphTypeCheckError | None


def collect_static_check(
    function: Callable[..., t.Any], *, config_file: str | os.PathLike[str] | None = None
) -> StaticCheck:
    """Check the module declaring the graph `function` with in-process `mypy`.

    Returns the inferred live-local annotations keyed by name (`typing.Any` where the
    static type is unknown), which seed compilation so only genuinely uninferable locals
    still require explicit annotations. Annotations written in the source always win.

    Only diagnostics inside the graph function's own source range fail the build, so a
    bad graph in the same file does not fail a good one. Import, configuration, and
    analysis failures stay fatal, as do diagnostics that cannot be attributed.

    :param config_file: mypy configuration file, overriding the option and discovery.
    :raises GraphTypeCheckError: if `mypy` cannot analyse the module (import, configuration,
        and analysis failures stay fatal). Scoped diagnostics are returned, not raised, so
        tier-1 language errors keep their precedence.
    """
    try:
        from mypy import build as mypy_build
        from mypy.errors import CompileError
        from mypy.main import process_options
        from mypy.modulefinder import BuildSource
    except ImportError:
        _report_tier1_only()
        return StaticCheck(seeds={}, error=None)
    source_file = inspect.getsourcefile(function)
    if source_file is None:
        msg = f'graph `{function.__qualname__}` has no source file to type check.'
        raise GraphTypeCheckError(msg)
    path = pathlib.Path(source_file).resolve()
    label = f'`mypy` on graph `{function.__module__}.{function.__qualname__}`'
    text = _read_source(path, label=label)
    try:
        source_lines = inspect.getsourcelines(function)
    except OSError as exception:
        msg = f'graph `{function.__qualname__}` source cannot be located for type checking: {exception}.'
        raise GraphTypeCheckError(msg) from exception
    start = source_lines[1]
    end = start + len(source_lines[0]) - 1
    module_lines = text.splitlines()

    def render(diagnostic: Diagnostic) -> str:
        return diagnostic.render(module_lines) if diagnostic.path == path else str(diagnostic)

    resolved = _resolve_config_file(config_file, start=path.parent)
    arguments = [
        # An empty value selects mypy's defaults without searching the working directory.
        f'--config-file={resolved if resolved is not None else ""}',
        f'--cache-dir={_cache_dir()}',
        '--incremental',
        '--check-untyped-defs',
        # Internal block temporaries need no annotation; boundary annotations are enforced separately.
        '--disable-error-code=var-annotated',
        # Imported modules inform types only; their own diagnostics are not the graph's concern.
        '--follow-imports=silent',
        '--show-absolute-path',
        '--output=json',
        '--no-error-summary',
        str(path),
    ]
    stdout_buffer, stderr_buffer = io.StringIO(), io.StringIO()
    try:
        sources, options = process_options(arguments, stdout=stdout_buffer, stderr=stderr_buffer)
    except SystemExit as exception:
        detail = f'{stdout_buffer.getvalue()}{stderr_buffer.getvalue()}'
        msg = f'Python block validation failed: {label} misconfigured `mypy`:\n{detail}'
        raise GraphTypeCheckError(msg) from exception
    if not sources:
        msg = f'Python block validation failed: {label} found no sources to check.'
        raise GraphTypeCheckError(msg)
    # Export the inferred expression types and keep the parsed trees; pass the source text
    # so the declaring module is always rechecked and inference never depends on cache luck.
    options.export_types = True
    options.preserve_asts = True
    with _preserved_interpreter_state(path.parent):
        try:
            result = mypy_build.build(
                sources=[BuildSource(str(path), sources[0].module, text)],
                options=options,
                stdout=stdout_buffer,
                stderr=stderr_buffer,
            )
        except CompileError as exception:
            report = '\n'.join(
                render(diagnostic) if (diagnostic := Diagnostic.from_line(line)) is not None else line
                for line in exception.messages
            )
            msg = f'Python block validation failed: {label} could not check `{path}`:\n{report}'
            raise GraphTypeCheckError(msg) from exception
        except SystemExit as exception:
            detail = f'{stdout_buffer.getvalue()}{stderr_buffer.getvalue()}'
            msg = f'Python block validation failed: {label} could not check `{path}`:\n{detail}'
            raise GraphTypeCheckError(msg) from exception
    diagnostics = [
        diagnostic
        for line in result.errors
        if (diagnostic := Diagnostic.from_line(line)) is not None and diagnostic.severity == 'error'
    ]
    if any(item.line <= 0 or _is_import_failure(item) for item in diagnostics):
        report = '\n'.join(map(render, diagnostics))
        msg = f'Python block validation failed: {label} could not check `{path}`:\n{report}'
        raise GraphTypeCheckError(msg)
    scoped = [item for item in diagnostics if item.path == path and start <= item.line <= end]
    pending = None
    if scoped:
        report = '\n'.join(map(render, scoped))
        msg = f'Python block validation failed: {label} reported:\n{report}'
        pending = GraphTypeCheckError(msg)
    tree = result.files.get(sources[0].module)
    if tree is None or not result.manager.all_types:
        return StaticCheck(seeds={}, error=pending)
    function_node = _find_graph_function(tree, function, start=start, end=end)
    if function_node is None:
        return StaticCheck(seeds={}, error=pending)
    return StaticCheck(seeds=_infer_annotations(function_node, result.manager.all_types), error=pending)
