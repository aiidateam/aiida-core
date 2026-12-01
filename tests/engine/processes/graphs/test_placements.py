###########################################################################
# Copyright (c), The AIIDA team. All rights reserved.                     #
# This file is part of the AIIDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Postfix call modifiers in source graphs."""

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import Dependency
from tests.engine.processes.graphs.programs import placements

pytestmark = pytest.mark.presto


def test_named_placements_skip_numbering() -> None:
    """Explicit names place under their own label instead of the declaration name."""
    spec = placements.named.build()
    assert spec.task_names == ('scf', 'nscf')
    assert spec.dependencies == (Dependency('scf', 'nscf', 'result', 'x'),)


def test_mixed_bare_and_named() -> None:
    """Bare calls keep numbering alongside one explicit name."""
    spec = placements.mixed.build()
    assert spec.task_names == ('add', 'scaled', 'add_2')
    assert spec.dependencies == (
        Dependency('add', 'scaled', 'result', 'x'),
        Dependency('add', 'add_2', 'result', 'x'),
        Dependency('scaled', 'add_2', 'result', 'y'),
    )


def test_dotted_named() -> None:
    """A module-qualified call takes its explicit name."""
    assert placements.dotted_named.build().task_names == ('through_module',)


def test_unpack_named() -> None:
    """An unpacked multi-output call places under its explicit name."""
    spec = placements.unpack_named.build()
    assert spec.task_names == ('arith', 'add')


def test_graph_named() -> None:
    """A nested graph places under its explicit name."""
    assert placements.graph_named.build().task_names == ('stage', 'add')


def test_return_named() -> None:
    """A bare return names the placement it calls."""
    assert placements.return_named.build().task_names == ('only',)


def test_partial_named() -> None:
    """Binding uses take explicit names per placement."""
    assert placements.partial_named.build().task_names == ('first_add', 'second_add', 'add')


def test_alias_in_branch_and_loop() -> None:
    """Arms scope explicit names independently; loops place their named step once."""
    assert placements.alias_in_branch.build().task_names == ('branch_1',)
    assert placements.alias_in_loop.build().task_names == ('is_positive', 'loop_2')
    loop = placements.alias_in_loop.build().task('loop_2')
    assert loop.body.task_names == ('step', 'is_positive')


def test_legacy_unpack_builds() -> None:
    """Unpacking both arms without `.catch()` keeps working."""
    assert placements.legacy_unpack.build().task_names == ('divide', 'branch_2')


@pytest.mark.parametrize(
    ('declaration', 'match'),
    [
        pytest.param(placements.duplicate_alias, 'cannot repeat', id='duplicate'),
        pytest.param(placements.bare_reuse, 'cannot reuse an explicit one', id='bare-reuse'),
        pytest.param(placements.double_alias, 'one name', id='double'),
        pytest.param(placements.prefix_alias, 'follows the call', id='prefix'),
        pytest.param(placements.prefix_catch, 'follows the call', id='prefix-catch'),
        pytest.param(placements.bare_decl_alias, 'not the declaration', id='decl-alias'),
        pytest.param(placements.empty_alias, 'non-empty string', id='empty'),
        pytest.param(placements.literal_alias, 'non-empty string', id='literal'),
        pytest.param(placements.catch_plain, 'only tasks declaring failures', id='catch-plain'),
        pytest.param(placements.catch_graph, 'handle failures inside the graph', id='catch-graph'),
        pytest.param(placements.catch_single, 'exactly two names', id='single'),
        pytest.param(placements.return_catch, 'exactly two names', id='return'),
        pytest.param(placements.double_catch, 'captured once', id='double-catch'),
        pytest.param(placements.wire_alias, 'both a wire and a declaration', id='wire'),
        pytest.param(placements.binding_attr_alias, 'not a task output', id='binding-attr'),
    ],
)
def test_modifier_rejected(declaration, match: str) -> None:
    """Misbuilt modifiers fail with a precise diagnostic."""
    with pytest.raises(GraphLanguageError, match=match):
        declaration.build()


@pytest.mark.usefixtures('aiida_profile_clean')
def test_named_runs() -> None:
    """Explicitly named placements wire and run like numbered ones."""
    outputs, node = run_get_node(placements.named, x=1, y=2, z=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 6


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('numerator', 'denominator', 'expected'), [(1.0, 2.0, 0.5), (1.0, 0.0, 0.0)])
def test_catch_runs(numerator: float, denominator: float, expected: float) -> None:
    """A captured failure branches to recovery; success returns the value."""
    outputs, node = run_get_node(placements.handled, numerator=numerator, denominator=denominator)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_named_catch_runs() -> None:
    """A named capture runs under its explicit label."""
    outputs, node = run_get_node(placements.named_catch, numerator=1.0, denominator=0.0)
    assert node.is_finished_ok
    assert outputs['result'].value == 0.0
