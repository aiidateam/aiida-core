###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                   #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file       #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""`parallel_map` inside branch arms and loop bodies stays composable.

The mapped callable (positional, `func=` keyword, or attribute-qualified) is a
declaration reference, not a wire read, so region collection must exclude it
while still routing the mapped collection. Covers `@task` as well as `@graph`
callables in branch arms (taken, otherwise, and missing-`else` rebind) and in
loop bodies.
"""

import pytest

from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import BranchControl, LoopControl
from aiida.orm import DataList
from aiida.orm.nodes.data.int import Int
from tests.engine.processes.graphs.programs import map_regions

pytestmark = pytest.mark.presto


def _values() -> DataList:
    """Return the two-element list mapped throughout the suite."""
    return DataList([Int(1), Int(2)])


def _result_values(outputs: dict) -> list[int]:
    """Return the plain values of a mapped result container."""
    return [member.value for member in outputs['result']]


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, flag, expected',
    [
        pytest.param(map_regions.map_task_in_branch, True, [2, 3], id='task-taken'),
        pytest.param(map_regions.map_task_in_branch, False, [2, 4], id='task-otherwise'),
        pytest.param(map_regions.map_graph_in_branch, True, [2, 3], id='graph-taken'),
        pytest.param(map_regions.map_graph_in_branch, False, [2, 4], id='graph-otherwise'),
        pytest.param(map_regions.map_keyword_in_branch, True, [2, 3], id='keyword-taken'),
        pytest.param(map_regions.map_keyword_in_branch, False, [2, 4], id='keyword-otherwise'),
        pytest.param(map_regions.map_namespaced_in_branch, True, [2, 3], id='namespaced-taken'),
        pytest.param(map_regions.map_namespaced_in_branch, False, [2, 4], id='namespaced-otherwise'),
    ],
)
def test_branch_maps_execute(declaration, flag: bool, expected: list[int]) -> None:
    """Branch arms map the collection for either side."""
    outputs, node = run_get_node(declaration, values=_values(), flag=flag)
    assert node.is_finished_ok
    assert _result_values(outputs) == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'flag, expected', [pytest.param(True, [2, 4], id='taken'), pytest.param(False, [2, 3], id='skipped')]
)
def test_missing_else_map_executes(flag: bool, expected: list[int]) -> None:
    """A missing `else` arm keeps the prior mapped binding when skipped."""
    outputs, node = run_get_node(map_regions.map_task_in_missing_else, values=_values(), flag=flag)
    assert node.is_finished_ok
    assert _result_values(outputs) == expected


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(
    'declaration, flag, expected',
    [
        pytest.param(map_regions.map_task_in_loop, False, [2, 3], id='task-skipped'),
        pytest.param(map_regions.map_task_in_loop, True, [2, 4], id='task-iterated'),
        pytest.param(map_regions.map_graph_in_loop, False, [2, 3], id='graph-skipped'),
        pytest.param(map_regions.map_graph_in_loop, True, [2, 4], id='graph-iterated'),
        pytest.param(map_regions.map_keyword_namespaced_in_loop, False, [2, 3], id='keyword-namespaced-skipped'),
        pytest.param(map_regions.map_keyword_namespaced_in_loop, True, [2, 4], id='keyword-namespaced-iterated'),
    ],
)
def test_loop_maps_execute(declaration, flag: bool, expected: list[int]) -> None:
    """Loop bodies rebind mapped results over two iterations; a skipped loop keeps the entry binding."""
    outputs, node = run_get_node(declaration, values=_values(), flag=flag, value=2)
    assert node.is_finished_ok
    assert _result_values(outputs) == expected


@pytest.mark.parametrize(
    'declaration',
    [
        pytest.param(map_regions.map_task_in_branch, id='task'),
        pytest.param(map_regions.map_graph_in_branch, id='graph'),
        pytest.param(map_regions.map_keyword_in_branch, id='keyword'),
        pytest.param(map_regions.map_namespaced_in_branch, id='namespaced'),
    ],
)
def test_branch_regions_route_collection_not_callable(declaration) -> None:
    """Branch regions route the collection while the callable stays a declaration."""
    template = declaration.build()
    [branch] = list(template.steps)
    assert isinstance(branch, BranchControl)
    assert (template.input_names, branch.body.input_names, branch.otherwise.input_names) == (
        ('values', 'flag'),
        ('values',),
        ('values',),
    )


def test_loop_regions_route_collection_not_callable() -> None:
    """Loop regions route the collection while the callable stays a declaration."""
    template = map_regions.map_keyword_namespaced_in_loop.build()
    loop = next(step for step in template.steps if isinstance(step, LoopControl))
    assert (template.input_names, loop.body.input_names) == (
        ('values', 'flag', 'value'),
        ('flag', 'mapped', 'value', 'values'),
    )
