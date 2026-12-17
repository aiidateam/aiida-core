###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Plain values."""

from __future__ import annotations

from aiida.data.data import Data
from aiida.data.fields import Attribute, attribute

__all__ = ('Int',)


class Int(Data, schema_version=1):
    """An integer."""

    value: Attribute[int] = attribute(doc='The integer.')

    def __init__(self, value: int) -> None:
        super().__init__(value=value)
