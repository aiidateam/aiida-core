###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Fixtures for block-compiled graph tests."""

from collections.abc import Iterator

import pytest

from aiida.engine.processes.graphs import python_blocks
from aiida.engine.processes.graphs.typecheck import StaticCheck


@pytest.fixture
def skip_source_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Exercise runtime behavior without tier 2 or leaking an unchecked template to another test."""
    unchecked = []
    original_build = python_blocks.PythonBlockGraphHandle._build

    def record(handle, *, strict, config_file):
        if handle._template is None:
            unchecked.append(handle)
        return original_build(handle, strict=strict, config_file=config_file)

    monkeypatch.setattr(python_blocks, 'collect_static_check', lambda *args, **kwargs: StaticCheck({}, None))
    monkeypatch.setattr(python_blocks.PythonBlockGraphHandle, '_build', record)
    yield
    for handle in unchecked:
        handle._template = None
