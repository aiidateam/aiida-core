###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Parameters declarations shared by the graph behavior suites."""

import typing as t
from dataclasses import field

from aiida.engine import PortField, PortModel
from aiida.engine.processes.generic.ports import Port
from aiida.engine.processes.graphs.lowering import graph, task
from tests.engine.processes.graphs.programs.tasks import add


@graph
def default_parameter(value: int = 2) -> int:
    """Declare a parameter default, filled when absent."""
    return add(x=value, y=1)


@graph
def signed_literals() -> int:
    return add(x=-3, y=+1)


@task
def sum_optional(values: list[int] | None) -> int:
    return sum(values) if values is not None else 0


@graph
def optional_collection(values: list[int] | None) -> int:
    return sum_optional(values=values)


def nonnegative_sum(value: object, port: Port) -> str | None:
    """Reject a collection whose sum is negative."""
    if isinstance(value, list) and sum(value) < 0:
        return f'{port.name}: sum must be nonnegative'
    return None


NonnegativeValues = t.Annotated[list[int], PortField(validator=nonnegative_sum)]


@task
def sum_nonnegative(values: NonnegativeValues) -> int:
    return sum(values)


@graph
def validated_graph_input(values: NonnegativeValues, other: list[int], flag: bool) -> int:
    if flag:
        selected = values
    else:
        selected = other
    return sum_optional(values=selected)


class FactorySettings(PortModel):
    values: list[int] = field(default_factory=list)


@task
def count_settings(settings: FactorySettings) -> int:
    # Subscript is required here: the `values` field shadows `Mapping.values` under attribute access.
    return len(settings['values'])


@graph
def factory_defaults(settings: FactorySettings) -> int:
    return count_settings(settings=settings)


@graph
def keyword_only_parameter(*, value: int) -> int:
    """Declare a keyword-only parameter, treated as ordinary."""
    return add(x=value, y=1)


@graph
def keyword_only_after_default(count: int = 1, *, value: int) -> int:
    """Declare a default before a keyword-only parameter; launching binds by name."""
    return add(x=count, y=value)


@graph
def positional_only_parameter(value: int, /) -> int:
    """Declare a positional-only parameter, treated as ordinary."""
    return add(x=value, y=1)


# rejected at lowering: a varying number of inputs cannot wire to fixed ports.
@graph
def variadic_parameters(*values: int) -> int:
    """Declare variadic parameters; a varying number of inputs cannot wire to fixed ports."""
    return add(*values)


# rejected at lowering: defaults must be finite JSON values.
@graph
def infinite_default(value: float = 1e999) -> int:
    """Declare a non-finite default; defaults must be finite JSON values."""
    return add(x=1, y=1)
