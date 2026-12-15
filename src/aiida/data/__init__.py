###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""v3 data: plugin ``Data`` objects and the raw ``DataNode`` they are stored as.

Built alongside the v2 ``aiida.orm.Data`` until the model is proven; see ``.dev/implementation_plan.md``.
"""

from aiida.data.data import Data, check, migrate, validate
from aiida.data.fields import Attribute, Codec, File, FileMap, NpyCodec, attribute, file, file_map, stored_property
from aiida.data.migrations import RawContent, migration
from aiida.data.node import DataNode
from aiida.data.types import ArrayData, Int, StructureData

__all__ = (
    'ArrayData',
    'Attribute',
    'Codec',
    'Data',
    'DataNode',
    'File',
    'FileMap',
    'Int',
    'NpyCodec',
    'RawContent',
    'StructureData',
    'attribute',
    'check',
    'file',
    'file_map',
    'migrate',
    'migration',
    'stored_property',
    'validate',
)
