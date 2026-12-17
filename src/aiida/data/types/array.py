###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Named numpy arrays."""

from __future__ import annotations

import typing as t
from collections.abc import Mapping

import numpy as np

from aiida.data.data import Data
from aiida.data.fields import FileMap, file_map, stored_property

__all__ = ('ArrayData',)


class ArrayData(Data, schema_version=1):
    """Numpy arrays stored by name, each in its own file.

    Assigning an array converts sequences to arrays at once::

        data = ArrayData({'energies': [1.0, 2.0]})
        data.set_array('forces', [[0.0, 0.0, 0.1]])
    """

    arrays: FileMap[np.ndarray] = file_map(doc='The arrays, by name.')

    def __init__(self, arrays: Mapping[str, t.Any] | None = None) -> None:
        super().__init__(arrays=arrays if arrays is not None else {})

    @stored_property
    def array_names(self) -> list[str]:
        """The names of the arrays, sorted."""
        return sorted(self.arrays)

    def get_array(self, name: str) -> np.ndarray:
        """Return the array ``name``.

        :raises KeyError: if there is no array ``name``.
        """
        return self.arrays[name]

    def set_array(self, name: str, value: t.Any) -> None:
        """Set the array ``name`` on a draft, converting a sequence to an array."""
        self.arrays = {**self.arrays, name: value}
