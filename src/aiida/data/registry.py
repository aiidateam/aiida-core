###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Resolve ``Data`` classes from and to their entry points, which give stored data its ``data_type``."""

from __future__ import annotations

import typing as t

from aiida.common.exceptions import MissingEntryPointError, StoringNotAllowed
from aiida.plugins import entry_point as _entry_point

if t.TYPE_CHECKING:
    from aiida.data.data import Data

__all__ = ('DATA_ENTRY_POINT_GROUP', 'data_type_of', 'load_data_class', 'subtypes_of')

#: The entry point group of v3 ``Data`` classes. Separate from ``aiida.data`` while both models exist side by side.
DATA_ENTRY_POINT_GROUP: t.Final = 'aiida.datatypes'


def data_type_of(cls: type[Data]) -> str:
    """Return the ``data_type`` of ``cls``: the name of its entry point.

    :raises aiida.common.exceptions.StoringNotAllowed: if the class has no entry point, naming the class and saying how
        to register it.
    """
    for entry_point in _entry_point.eps_select(group=DATA_ENTRY_POINT_GROUP):
        if entry_point.module == cls.__module__ and entry_point.attr == cls.__qualname__:
            return entry_point.name
    msg = (
        f'Cannot store `{cls.__module__}:{cls.__qualname__}`: it has no entry point, so stored data could not be '
        f'loaded again. Register it in the `{DATA_ENTRY_POINT_GROUP}` entry point group of your package, for example '
        f'in `pyproject.toml`:\n\n'
        f"    [project.entry-points.'{DATA_ENTRY_POINT_GROUP}']\n"
        f"    'my_plugin.my_data' = '{cls.__module__}:{cls.__qualname__}'\n\n"
        'and reinstall the package.'
    )
    raise StoringNotAllowed(msg)


def load_data_class(data_type: str) -> type[Data]:
    """Return the ``Data`` class registered under ``data_type``.

    :raises aiida.common.exceptions.MissingEntryPointError: naming the ``data_type``, if no plugin provides it.
    """
    from aiida.data.data import Data

    entry_points = _entry_point.eps_select(group=DATA_ENTRY_POINT_GROUP, name=data_type)
    if not entry_points:
        msg = (
            f'No installed plugin provides the data type `{data_type}`: no entry point `{data_type}` is registered '
            f'in the `{DATA_ENTRY_POINT_GROUP}` group. Install the plugin that defines it, or read the raw node.'
        )
        raise MissingEntryPointError(msg)
    cls = next(iter(entry_points)).load()
    if not (isinstance(cls, type) and issubclass(cls, Data)):
        msg = f'The entry point `{data_type}` in `{DATA_ENTRY_POINT_GROUP}` does not point to a `Data` class.'
        raise MissingEntryPointError(msg)
    return cls


def subtypes_of(data_type: str) -> dict[str, type[Data]]:
    """Return the installed classes registered under ``data_type``: their entry point names extend it after a dot."""
    prefix = f'{data_type}.'
    return {
        entry_point.name: load_data_class(entry_point.name)
        for entry_point in _entry_point.eps_select(group=DATA_ENTRY_POINT_GROUP)
        if entry_point.name.startswith(prefix)
    }
