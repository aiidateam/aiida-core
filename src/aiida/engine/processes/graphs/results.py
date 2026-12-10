###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Explicit success and declared failure contracts for graph tasks."""

from __future__ import annotations

import typing as t
from dataclasses import dataclass
from types import UnionType

from aiida.common.exceptions import GraphTypeCheckError
from aiida.common.process_failure import Failure

__all__ = ('Err', 'Failure', 'Ok', 'Result')

T = t.TypeVar('T')
E = t.TypeVar('E', bound=Failure)


class Result(t.Generic[T, E]):
    """A task result annotated with its success type and its declared Failure types."""


@dataclass(frozen=True)
class Ok(Result[T, E]):
    """Successful task outputs, converted to provenance data nodes as usual."""

    value: T


@dataclass(frozen=True)
class Err(Result[T, E]):
    """A declared failure value."""

    error: E


def _result_contract(annotation: object) -> tuple[object, tuple[type[Failure], ...]]:
    """Separate successful outputs from the failure types in a `Result` annotation."""
    if t.get_origin(annotation) is not Result:
        if annotation is Result:
            msg = 'Result requires a success type and a failure type.'
            raise GraphTypeCheckError(msg)
        return annotation, ()
    success, errors = t.get_args(annotation)
    if t.get_origin(success) is Result or success is Result:
        msg = 'nested Result task outputs are not supported.'
        raise GraphTypeCheckError(msg)
    kinds = t.get_args(errors) if t.get_origin(errors) in (t.Union, UnionType) else (errors,)
    if any(not isinstance(kind, type) or not issubclass(kind, Failure) for kind in kinds):
        msg = 'Result errors must be a Failure subclass or a union of Failure subclasses.'
        raise GraphTypeCheckError(msg)
    return success, kinds
