###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""`Data` sub class to be used as a base for data containers that represent base python data types."""

from __future__ import annotations

import abc
import typing as t
from functools import singledispatch

from typing_extensions import Self

from aiida.orm.nodes.data.data import Data

__all__ = ('BaseType', 'from_aiida_type', 'to_aiida_type')

_ValueT = t.TypeVar('_ValueT')


class BaseType(Data, abc.ABC, t.Generic[_ValueT]):
    """Base class for AiiDA data types wrapping Python primitives."""

    _type: type[_ValueT]

    def __init__(self, value: _ValueT | None = None, **kwargs: t.Any):
        super().__init__(**kwargs)
        self.value = value if value is not None else self._type()

    @property
    @abc.abstractmethod
    def value(self) -> _ValueT:
        """The wrapped Python value."""

    @value.setter
    def value(self, value: _ValueT) -> None:
        raise NotImplementedError()

    def __str__(self) -> str:
        return f'{super().__str__()} value: {self.value}'

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BaseType):
            return self.value == other.value
        return self.value == other

    def new(self, value: t.Any | None = None) -> Self:
        return type(self)(value=self.value if value is None else value)


@singledispatch
def to_aiida_type(value):
    """Turns basic Python types (str, int, float, bool) into the corresponding AiiDA types."""
    msg = f'Cannot convert value of type {type(value)} to AiiDA type.'
    raise TypeError(msg)


@singledispatch
def from_aiida_type(node: Data) -> object:
    """Return the Python value of a registered data type or the unregistered node.

    Plugins can register conversions through `from_aiida_type.register`.

    :param node: data node to convert.
    :return: converted Python value, or the original node when no conversion is registered.
    :raises ImportError: if a stored enum class cannot be imported anymore.
    :raises ValueError: if a stored enum value is not valid for its class anymore.
    """
    return node


@from_aiida_type.register(BaseType)
def _base_type_from_aiida_type(node: BaseType) -> object:
    return node.value
