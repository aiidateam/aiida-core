###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Task and graph declarations exercising writable inputs."""

import typing as t

import pytest

from aiida import orm
from aiida.engine import PortField, PortModel, graph, task
from tests.engine.processes.graphs.programs.tasks import decrement, is_positive

Writable = t.Annotated[orm.StructureData, PortField(mutable=True)]
UNIT_CELL = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
EXPANDED_CELL = [[5, 0, 0], [0, 5, 0], [0, 0, 5]]


@task
def expand(structure: Writable) -> orm.StructureData:
    structure.set_cell(EXPANDED_CELL)
    return structure


@task
def independent(first: Writable, second: Writable) -> orm.StructureData:
    first.set_cell(EXPANDED_CELL)
    assert first.uuid != second.uuid
    assert not first.is_stored and not second.is_stored
    assert second.get_cell_volume() == pytest.approx(1)
    return second


class MutatingInputs(PortModel):
    structure: Writable
    factor: t.Annotated[int, PortField(mutable=True)]


@task
def mutate_namespace(bundle: MutatingInputs) -> orm.StructureData:
    assert type(bundle.factor) is int
    bundle.structure.set_cell([[bundle.factor, 0, 0], [0, 1, 0], [0, 0, 1]])
    return bundle.structure


@graph
def forward_namespace(bundle: MutatingInputs) -> orm.StructureData:
    return mutate_namespace(bundle=bundle)


@task
def readonly_setter(structure: orm.StructureData) -> orm.StructureData:
    structure.set_cell(EXPANDED_CELL)
    return structure


@task
def readonly_return(structure: orm.StructureData) -> orm.StructureData:
    return structure


@task
def discard(structure: Writable) -> float:
    structure.set_cell(EXPANDED_CELL)
    return structure.get_cell_volume()


@task
def fail(structure: Writable) -> orm.StructureData:
    structure.set_cell(EXPANDED_CELL)
    raise RuntimeError('failed after editing copy')


@graph
def prepare(structure: Writable) -> orm.StructureData:
    return expand(structure=structure)


@graph
def readonly_prepare(structure: orm.StructureData) -> orm.StructureData:
    return expand(structure=structure)


@graph
def missing_outer_opt_in(structure: orm.StructureData) -> orm.StructureData:
    return prepare(structure=structure)


@graph
def missing_inner_opt_in(structure: Writable) -> orm.StructureData:
    return readonly_prepare(structure=structure)


@graph
def readonly_passthrough(structure: orm.StructureData) -> orm.StructureData:
    return structure


@graph
def cannot_upgrade_at_scope_exit(structure: Writable) -> orm.StructureData:
    reference = readonly_passthrough(structure=structure)
    return expand(structure=reference)


@graph
def selected_permission(readonly: orm.StructureData, writable: Writable, take_readonly: bool) -> orm.StructureData:
    if take_readonly:
        selected = readonly
    else:
        selected = writable
    return expand(structure=selected)


@graph
def fresh_source(structure: Writable) -> orm.StructureData:
    expanded = prepare(structure=structure)
    return expand(structure=expanded)


@task
def fresh_copy(structure: orm.StructureData) -> orm.StructureData:
    return structure.clone()


@task
def stop() -> bool:
    return False


@graph
def loop_source(structure: orm.StructureData, running: bool) -> orm.StructureData:
    while running:
        structure = fresh_copy(structure=structure)
        running = stop()
    return expand(structure=structure)


@graph
def loop_copies(structure: Writable, count: int) -> orm.StructureData:
    while is_positive(value=count):
        structure = expand(structure=structure)
        count = decrement(value=count)
    return structure
