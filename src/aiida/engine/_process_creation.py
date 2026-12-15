###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Cooperative restriction on hidden process creation during atomic user code."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from aiida.common.exceptions import GraphRuntimeError

_BLOCK: ContextVar[str | None] = ContextVar('python_graph_block', default=None)


@contextmanager
def python_block_scope(name: str) -> Generator[None, None, None]:
    """Reject hidden engine launches only while synchronous block code executes."""
    token = _BLOCK.set(name)
    try:
        yield
    finally:
        _BLOCK.reset(token)


def check_process_creation() -> None:
    """Fail before a hidden launch can create a process or provenance node."""
    if (name := _BLOCK.get()) is not None:
        msg = (
            f'Unsupported hidden engine launch in Python block `{name}`; '
            'move the task or graph call to an explicit top-level graph boundary.'
        )
        raise GraphRuntimeError(msg)
