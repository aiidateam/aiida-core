###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The ``Data`` types of aiida-core."""

from aiida.data.types.array import ArrayData
from aiida.data.types.base import Int
from aiida.data.types.structure import StructureData

__all__ = ('ArrayData', 'Int', 'StructureData')
