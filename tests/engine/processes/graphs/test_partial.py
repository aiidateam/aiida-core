###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Partial input bindings over tasks and graphs."""

import json

import pytest

from aiida.common.exceptions import GraphLanguageError
from aiida.engine.launch import run_get_node
from aiida.engine.processes.graphs.ir import Dependency, GraphIR
from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs import partials

pytestmark = pytest.mark.presto


def _roundtrip(declaration) -> GraphIR:
    """Rebuild one graph template through JSON, as stored declarations return it."""
    return GraphIR.from_dict(json.loads(json.dumps(declaration.build().to_dict())))


def test_named_binding_places_two_tasks() -> None:
    """Each use of a binding places one ordinary task under the target name."""
    spec = partials.bound_add.build()
    assert spec.task_names == ('add', 'add_2', 'add_3')
    assert spec.dependencies == (
        Dependency('add', 'add_3', 'result', 'x'),
        Dependency('add_2', 'add_3', 'result', 'y'),
    )
    assert spec.inputs['y'] == (('add', 'y'), ('add_2', 'y'))
    assert _roundtrip(partials.bound_add) == spec


def test_positional_binds_open_inputs() -> None:
    """Positional use arguments bind through the inputs the binding leaves open."""
    spec = partials.positional_open.build()
    assert spec.task_names == ('add',)
    assert spec.inputs['x'] == (('add', 'x'),)
    assert spec.inputs['y'] == (('add', 'y'),)


def test_inline_and_composed_bindings_place_once() -> None:
    """Inline and composed bindings each place one task with every input wired."""
    assert partials.inline_binding.build().task_names == ('add',)
    assert partials.composed_binding.build().task_names == ('add',)


def test_dotted_and_nested_graph_bindings() -> None:
    """Bindings resolve module-qualified tasks and nested graphs by declaration name."""
    assert partials.dotted_binding.build().task_names == ('add',)
    assert partials.nested_graph_binding.build().task_names == ('inner_chain', 'add')


def test_branch_binding_routes_fixed_inputs() -> None:
    """A binding used in both arms routes its fixed inputs into the branch."""
    spec = partials.branch_binding.build()
    assert spec.task_names == ('branch_1',)
    branch = spec.task('branch_1')
    assert 'partial_configured_y' in branch.body.inputs


def test_loop_binding_uses_outer_inputs() -> None:
    """A binding used in a loop body keeps its declaration-time inputs."""
    spec = partials.loop_binding.build()
    assert spec.task_names == ('is_positive', 'loop_2')


def test_fixed_snapshot_keeps_declaration_time_reference() -> None:
    """Fixed values capture the binding site, so an arm rebinding cannot change them."""
    spec = partials.fixed_snapshot.build()
    assert spec.dependencies == (Dependency('branch_1', 'add', 'result', 'x'),)
    assert ('add', 'y') in spec.inputs['y']
    assert ('branch_1', 'partial_configured_y') in spec.inputs['y']


def test_namespace_merge_combines_fields() -> None:
    """Fixed and use-site namespace fields merge leaf by leaf."""
    spec = partials.namespace_merge.build()
    (placement,) = [step for step in spec.tasks if step.name == 'read_nested_count']
    assert placement.inputs == {'config': {'settings': {'count': 3, 'nullable': None}, 'label': 'merged'}}


def test_ordered_use_adds_ordering_edge() -> None:
    """`after` at the use orders the placement without passing values."""
    spec = partials.ordered_use.build()
    assert Dependency('prepare', 'add', None, None) in spec.dependencies


@pytest.mark.parametrize(
    ('declaration', 'match'),
    [
        pytest.param(partials.unpack_binding, 'takes one name', id='unpack'),
        pytest.param(partials.duplicate_binding, 'cannot be rebound', id='rebind'),
        pytest.param(partials.inline_fixed, 'wires or literals', id='inline-fixed'),
        pytest.param(partials.call_fixed, 'cannot call', id='call-fixed'),
        pytest.param(partials.positional_fixed_target, 'positionally', id='positional-fixed'),
        pytest.param(partials.spread_fixed, 'no unpacking', id='spread'),
        pytest.param(partials.after_fixed, 'fixes nothing', id='after'),
        pytest.param(partials.unknown_fixed_input, "'z' is not an input of 'add'", id='unknown-fixed'),
        pytest.param(partials.duplicate_use_input, 'fixed by the `partial`', id='duplicate'),
        pytest.param(partials.duplicate_nested_leaf, 'config.settings.count', id='duplicate-leaf'),
        pytest.param(partials.missing_use_input, "missing required inputs: \\['y'\\]", id='missing'),
        pytest.param(partials.unknown_target, "unknown name 'frobnicate'", id='unknown-target'),
        pytest.param(partials.unregistered_target, "unregistered call 'plain_add'", id='unregistered-target'),
        pytest.param(partials.wire_target, 'both a wire and a declaration', id='wire-target'),
        pytest.param(partials.binding_as_value, 'not a task output', id='as-value'),
        pytest.param(partials.dangling_partial, 'cannot run on its own', id='dangling'),
        pytest.param(partials.input_named_partial, 'no graph input may take that name', id='input-name'),
        pytest.param(partials.assign_named_partial, 'cannot name a placement', id='assign-name'),
        pytest.param(partials.branch_local_binding, 'not an arm', id='arm-local'),
    ],
)
def test_partial_rejected(declaration, match: str) -> None:
    """Misbuilt bindings fail with a precise diagnostic."""
    with pytest.raises(GraphLanguageError, match=match):
        declaration.build()


def test_task_named_partial_rejected() -> None:
    """A task cannot take the reserved binding name."""

    def partial(x: int) -> int:
        return x

    with pytest.raises(GraphLanguageError, match='rename the task'):
        task(partial)


def test_graph_named_partial_rejected() -> None:
    """A graph cannot take the reserved binding name."""

    def partial(x: int) -> int:
        return x

    with pytest.raises(GraphLanguageError, match='rename the graph'):
        graph(partial)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_bound_add_runs() -> None:
    """A reused binding wires its fixed input into every placement."""
    outputs, node = run_get_node(partials.bound_add, x=1, y=2, z=3)
    assert node.is_finished_ok
    assert outputs['result'].value == 8


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize(('flag', 'expected'), [(True, 3), (False, 5)])
def test_branch_binding_runs(flag: bool, expected: int) -> None:
    """A binding used in branch arms runs with its fixed inputs."""
    outputs, node = run_get_node(partials.branch_binding, x=1, y=2, z=3, flag=flag)
    assert node.is_finished_ok
    assert outputs['result'].value == expected


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_binding_runs() -> None:
    """A binding used in a loop body decrements toward the exit."""
    outputs, node = run_get_node(partials.loop_binding, x=2, y=-1)
    assert node.is_finished_ok
    assert outputs['result'].value == 0


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_merge_runs() -> None:
    """Merged namespace fields reach the task together."""
    from tests.engine.processes.graphs.programs.port_models import Configuration

    outputs, node = run_get_node(
        partials.namespace_merge, config=Configuration(settings={'count': 9, 'nullable': None}, label='input')
    )
    assert node.is_finished_ok
    assert outputs['result'].value == 3
