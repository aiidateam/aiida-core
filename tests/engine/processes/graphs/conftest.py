###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fixtures for graph declaration suites."""

import ast
import inspect
import typing as t
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest

from aiida.engine.processes.graphs import python_blocks
from aiida.engine.processes.graphs.lowering import GraphHandle
from aiida.engine.processes.graphs.typecheck import StaticCheck


def _is_graph(node: ast.stmt) -> t.TypeGuard[ast.FunctionDef]:
    """Return whether a module-level statement declares a graph."""
    if not isinstance(node, ast.FunctionDef):
        return False
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name) and target.id == 'graph':
            return True
    return False


def _referenced_graphs(name: str, graphs: dict[str, ast.FunctionDef]) -> set[str]:
    """Return the graphs one graph declaration reaches through name references, itself included."""
    reached = {name}
    pending = [name]
    while pending:
        body = graphs[pending.pop()]
        for node in ast.walk(body):
            if isinstance(node, ast.Name) and node.id in graphs and node.id not in reached:
                reached.add(node.id)
                pending.append(node.id)
    return reached


@pytest.fixture
def isolated_graph(importable_module: Callable[..., ModuleType]) -> Callable[[GraphHandle], GraphHandle]:
    """Return a factory copying one graph into its own temporary module.

    The block compiler type-checks the whole defining file, so a deliberately ill-typed graph
    shares its module only with the declarations it uses: the imports and non-graph
    definitions of its source module, plus the graphs it references.
    """

    def isolate(handle: GraphHandle) -> GraphHandle:
        name = handle.function.__name__
        tree = ast.parse(Path(inspect.getsourcefile(handle.function)).read_text())
        graphs = {node.name: node for node in tree.body if _is_graph(node)}
        kept = _referenced_graphs(name, graphs)
        tree.body = [node for node in tree.body if not _is_graph(node) or node.name in kept]
        area = handle.function.__module__.rsplit('.', 1)[-1]
        module = importable_module(f'isolated_{area}_{name}', ast.unparse(tree))
        return getattr(module, name)

    return isolate


@pytest.fixture
def skip_source_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Exercise runtime behavior without tier 2 or leaking an unchecked template to another test."""
    unchecked = []
    original_build = python_blocks.PythonBlockGraphHandle._build

    def record(handle, *, strict, config_file):
        if handle._template is None:
            unchecked.append(handle)
        return original_build(handle, strict=strict, config_file=config_file)

    monkeypatch.setattr(python_blocks, 'collect_static_check', lambda *args, **kwargs: StaticCheck({}, None))
    monkeypatch.setattr(python_blocks.PythonBlockGraphHandle, '_build', record)
    yield
    for handle in unchecked:
        handle._template = None
