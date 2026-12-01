###########################################################################
# Copyright (c), The AIIDA team. All rights reserved.                     #
# This file is part of the AIIDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Explicit parallel regions in source graphs."""

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.engine import dataflow
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import Dependency
from tests.engine.processes.graphs.programs import dataflow as programs
from tests.engine.processes.graphs.programs import dataflow_missing, dataflow_shadowed

pytestmark = pytest.mark.presto


def test_staged_region_keeps_dependency_edges_only() -> None:
    """A region adds no ordering edges; independent placements stay unordered."""
    spec = programs.staged.build()
    assert spec.task_names == ('prepare', 'add', 'add_2', 'add_3', 'add_4')
    assert spec.dependencies == (
        Dependency('add', 'add_3', 'result', 'x'),
        Dependency('add_2', 'add_3', 'result', 'y'),
        Dependency('add_3', 'add_4', 'result', 'x'),
        Dependency('prepare', 'add_4', None, None),
    )


def test_nested_region_subsumed() -> None:
    """A region inside a region lowers into the same template."""
    spec = programs.nested_region.build()
    assert spec.task_names == ('add', 'add_2', 'add_3')
    assert spec.dependencies == (
        Dependency('add', 'add_3', 'result', 'x'),
        Dependency('add_2', 'add_3', 'result', 'y'),
    )


def test_branch_in_region_builds() -> None:
    """A branch inside a region routes its inputs through the same template."""
    assert programs.branch_in_region.build().task_names == ('add', 'branch_2')


def test_block_in_loop_builds() -> None:
    """A region inside a loop body lowers on every pass."""
    assert programs.block_in_loop.build().task_names == ('is_positive', 'loop_2')


def test_jump_in_region_builds() -> None:
    """A loop exit inside a region rewrites through the block."""
    assert programs.jump_in_region.build().task_names[-1] == 'loop_5'


@pytest.mark.parametrize(
    ('declaration', 'match'),
    [
        pytest.param(programs.return_in_block, 'not results', id='return'),
        pytest.param(programs.nested_return_in_block, 'not results', id='nested-return'),
        pytest.param(programs.region_as_target, 'no `as` target', id='as-target'),
        pytest.param(programs.region_with_arguments, 'takes no arguments', id='arguments'),
        pytest.param(programs.shadowing_wire, 'cannot name a placement', id='shadow'),
        pytest.param(programs.input_named_dataflow, 'no graph input may take that name', id='input-name'),
        pytest.param(programs.block_as_arm, 'not an arm', id='arm'),
    ],
)
def test_region_rejected(declaration, match: str) -> None:
    """Misbuilt regions fail with a precise diagnostic."""
    with pytest.raises(GraphLanguageError, match=match):
        declaration.build()


def test_foreign_block_rejected() -> None:
    """Only the intrinsic region marker lowers."""
    with pytest.raises(GraphLanguageError, match=r'only `with dataflow\(\):`'):
        programs.foreign_block.build()


def test_region_needs_import() -> None:
    """A region without importing the intrinsic points at the import."""
    with pytest.raises(GraphLanguageError, match='import it with'):
        dataflow_missing.needs_import.build()


def test_region_rejects_shadowed_global() -> None:
    """A module global named `dataflow` cannot stand in for the intrinsic."""
    with pytest.raises(GraphLanguageError, match='cannot be rebound'):
        dataflow_shadowed.shadowed_global.build()


def test_dataflow_called_directly() -> None:
    """The intrinsic compiles graph source; calling it raises."""
    with pytest.raises(GraphLanguageError, match='inside a `@graph` body'):
        dataflow()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_staged_region_runs() -> None:
    """Placements around and inside a region run in dependency order."""
    outputs, node = run_get_node(programs.staged, x=1, y=10)
    assert node.is_finished_ok
    assert outputs['result'].value == 15


@pytest.mark.usefixtures('aiida_profile_clean')
def test_jump_in_region_runs() -> None:
    """A loop exit inside a region stops the run at the limit."""
    outputs, node = run_get_node(programs.jump_in_region, x=1, y=1, limit=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 3
