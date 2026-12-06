###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Exercise writable task copies and their propagation through graphs."""

import pytest

from aiida import orm
from aiida.common.exceptions import GraphRuntimeError, GraphTypeCheckError, ModificationNotAllowed
from aiida.common.links import LinkType
from aiida.engine import run_get_node
from tests.engine.processes.graphs.programs import mutability as programs


@pytest.mark.usefixtures('aiida_profile_clean')
def test_writable_ports_copy_independently() -> None:
    """Two ports link the same original, but only the returned copy is stored."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    copy, node = run_get_node(programs.independent, first=original, second=original)
    assert original.is_stored
    assert node.inputs.first.uuid == node.inputs.second.uuid == original.uuid
    assert copy.uuid != original.uuid
    assert copy.creator.uuid == node.uuid
    assert copy.get_cell_volume() == original.get_cell_volume() == pytest.approx(1)
    assert orm.QueryBuilder().append(orm.StructureData).count() == 2


@pytest.mark.usefixtures('aiida_profile_clean')
def test_namespace_leaf_contract_with_scalar() -> None:
    """A namespace carries permissions per leaf, while Python scalar arguments stay plain."""
    source = orm.StructureData(cell=programs.UNIT_CELL)
    outputs, node = run_get_node(programs.forward_namespace, bundle={'structure': source, 'factor': orm.Int(3)})
    assert node.is_finished_ok
    assert node.called[0].inputs.bundle.structure.uuid == source.uuid
    assert outputs['result'].get_cell_volume() == pytest.approx(3)
    assert source.get_cell_volume() == pytest.approx(1)


@pytest.mark.usefixtures('aiida_profile_clean')
def test_readonly_task_enforces_stored_node_rules() -> None:
    """Read-only inputs stay immutable but can be returned without creating a node."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    with pytest.raises(ModificationNotAllowed):
        programs.readonly_setter.run_get_node(structure=original)
    returned, node = programs.readonly_return.run_get_node(structure=original)
    assert returned.uuid == original.uuid
    assert node.base.links.get_outgoing(link_type=LinkType.RETURN).one().node.uuid == original.uuid
    assert original.creator is None
    assert original.is_stored and original.get_cell_volume() == pytest.approx(1)
    assert orm.QueryBuilder().append(orm.StructureData).count() == 1


@pytest.mark.usefixtures('aiida_profile_clean')
def test_discarded_and_failed_copies_stay_unstored() -> None:
    """A private copy does not persist unless the task publishes it."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    result, node = run_get_node(programs.discard, structure=original)
    assert node.inputs.structure.uuid == original.uuid
    assert result.value == pytest.approx(125)
    with pytest.raises(RuntimeError, match='failed after editing copy'):
        programs.fail.run_get_node(structure=original)
    assert orm.QueryBuilder().append(orm.StructureData).count() == 1


@pytest.mark.parametrize(
    'invalid', [programs.missing_outer_opt_in, programs.missing_inner_opt_in, programs.cannot_upgrade_at_scope_exit]
)
def test_known_readonly_bindings_fail_at_build(invalid) -> None:
    """Each declared graph input can restrict a binding, including passthrough outputs."""
    with pytest.raises(GraphTypeCheckError, match='read-only binding to mutable input'):
        invalid.build()


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('take_readonly', [False, True])
def test_conditional_permission_checked_before_dispatch(take_readonly: bool) -> None:
    """Even bindings to the same node retain the permission of the chosen arm."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    inputs = {'readonly': original, 'writable': original, 'take_readonly': take_readonly}
    if take_readonly:
        with pytest.raises(GraphRuntimeError, match='read-only binding to mutable input'):
            run_get_node(programs.selected_permission, **inputs)
        assert orm.QueryBuilder().append(orm.TaskNode).count() == 0
    else:
        outputs, _ = run_get_node(programs.selected_permission, **inputs)
        assert outputs['result'].creator.inputs.structure.uuid == original.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
def test_nested_calculation_output_can_feed_writable_input() -> None:
    """Returning a fresh calculation output through a graph keeps it writable."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    outputs, node = run_get_node(programs.fresh_source, structure=original)
    calls = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
    prepared = calls['prepare'].outputs.result
    assert prepared.uuid != original.uuid
    assert outputs['result'].uuid != prepared.uuid
    assert outputs['result'].creator.inputs.structure.uuid == prepared.uuid
    assert original.get_cell_volume() == pytest.approx(1)


@pytest.mark.usefixtures('aiida_profile_clean')
@pytest.mark.parametrize('running', [False, True])
def test_loop_output_preserves_actual_binding(running: bool) -> None:
    """A zero-iteration loop cannot make a read-only binding writable."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    if not running:
        with pytest.raises(GraphRuntimeError, match='read-only binding to mutable input'):
            run_get_node(programs.loop_source, structure=original, running=running)
        assert orm.QueryBuilder().append(orm.TaskNode).count() == 0
    else:
        outputs, node = run_get_node(programs.loop_source, structure=original, running=running)
        calls = node.base.links.get_outgoing(link_type=LinkType.CALL).nested()
        prepared = calls['loop_1_iteration_0'].outputs.structure
        assert prepared.uuid != original.uuid
        assert outputs['result'].creator.inputs.structure.uuid == prepared.uuid


@pytest.mark.usefixtures('aiida_profile_clean')
def test_loop_carries_permission_to_next_iteration() -> None:
    """Each iteration receives a writable binding to the previous iteration's output."""
    original = orm.StructureData(cell=programs.UNIT_CELL)
    outputs, _ = run_get_node(programs.loop_copies, structure=original, count=2)
    final = outputs['result']
    intermediate = final.creator.inputs.structure
    assert intermediate.creator.inputs.structure.uuid == original.uuid
    assert len({final.uuid, intermediate.uuid, original.uuid}) == 3


@pytest.mark.requires_broker
def test_loop_carries_writable_bindings_on_daemon(submit_and_await) -> None:
    """Daemon workers can load the previous iteration's output and make a new copy."""
    from aiida.engine.processes.graphs.process import GraphProcess

    original = orm.StructureData(cell=programs.UNIT_CELL)
    inputs = programs.loop_copies.get_launch_inputs(structure=original, count=2)
    node = submit_and_await(GraphProcess, **inputs)
    assert node.is_finished_ok

    final = node.outputs.result
    assert isinstance(final.creator, orm.TaskNode)
    intermediate = final.creator.inputs.structure
    assert intermediate.creator.inputs.structure.uuid == original.uuid
    assert len({final.uuid, intermediate.uuid, original.uuid}) == 3
