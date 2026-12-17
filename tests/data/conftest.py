###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
"""Fixtures for the v3 data tests."""

import typing as t

import pytest

from aiida.data import DataNode
from aiida.data.registry import DATA_ENTRY_POINT_GROUP


@pytest.fixture
def register(entry_points):
    """Return a function registering a ``Data`` class under a test entry point and returning its ``data_type``."""

    def _register(cls: type, name: str) -> str:
        entry_points.add(cls, group=DATA_ENTRY_POINT_GROUP, name=name)
        return name

    return _register


@pytest.fixture
def legacy_node():
    """Return a function storing a node of schema version 0, as data stored before v3, through the internal path."""

    def _legacy_node(data_type: str, attributes: dict[str, t.Any], files: dict[str, bytes] | None = None) -> DataNode:
        return DataNode._create(
            data_type=data_type, version=0, schema=None, attributes=attributes, files=files or {}, content_hash=None
        )

    return _legacy_node
