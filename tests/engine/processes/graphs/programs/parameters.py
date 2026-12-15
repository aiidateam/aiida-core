###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Parameters declarations shared by the graph behavior suites."""

from dataclasses import field

from aiida.engine import PortModel, graph, task
from tests.engine.processes.graphs.programs.tasks import add


@graph
def default_parameter(value: int = 2) -> int:
    """Declare a parameter default, filled when absent."""
    result = add(x=value, y=1)
    return result


@graph
def signed_literals() -> int:
    result = add(x=-3, y=+1)
    return result


@task
def sum_optional(values: list[int] | None) -> int:
    return sum(values) if values is not None else 0


@graph
def optional_collection(values: list[int] | None) -> int:
    result = sum_optional(values=values)
    return result


class FactorySettings(PortModel):
    values: list[int] = field(default_factory=list)


@task
def count_settings(settings: FactorySettings) -> int:
    # Subscript is required here: the `values` field shadows `Mapping.values` under attribute access.
    result = len(settings['values'])
    return result


@graph
def factory_defaults(settings: FactorySettings) -> int:
    result = count_settings(settings=settings)
    return result


@graph
def keyword_only_parameter(*, value: int) -> int:
    """Declare a keyword-only parameter, treated as ordinary."""
    result = add(x=value, y=1)
    return result


@graph
def keyword_only_after_default(count: int = 1, *, value: int) -> int:
    """Declare a default before a keyword-only parameter; launching binds by name."""
    result = add(x=count, y=value)
    return result


@graph
def positional_only_parameter(value: int, /) -> int:
    """Declare a positional-only parameter, treated as ordinary."""
    result = add(x=value, y=1)
    return result


# rejected at lowering: a varying number of inputs cannot wire to fixed ports.
@graph
def variadic_parameters(*values: int) -> int:
    """Declare variadic parameters; a varying number of inputs cannot wire to fixed ports."""
    result = add(*values)
    return result


# rejected at lowering: defaults must be finite JSON values.
@graph
def infinite_default(value: float = 1e999) -> int:
    """Declare a non-finite default; defaults must be finite JSON values."""
    result = add(x=1, y=1)
    return result
