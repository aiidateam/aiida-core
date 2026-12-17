###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Read-only values handed out by frozen ``Data``.

Frozen data must not change in place, not even through ``structure.symbols.append('H')``. Values read from a node are
therefore returned as:

* :class:`FrozenList` and :class:`FrozenDict`: real ``list`` and ``dict`` subclasses, so annotations stay true and
  ``isinstance`` works, whose mutating methods raise;
* tuples of frozen items;
* numpy arrays with ``writeable=False``, as views where possible.

:func:`thaw` is the inverse, used only by ``Data.copy()``, the one place where the user asks for an editable copy.
"""

from __future__ import annotations

import typing as t

import numpy as np

from aiida.common.exceptions import ModificationNotAllowed

__all__ = ('FrozenDict', 'FrozenList', 'freeze', 'thaw')

FROZEN_HINT = 'This value belongs to frozen data and is read-only; call `.copy()` on the data to get an editable draft.'


def _refuse(*_args: t.Any, **_kwargs: t.Any) -> t.NoReturn:
    raise ModificationNotAllowed(FROZEN_HINT)


class FrozenList(list):
    """A ``list`` whose mutating methods raise."""

    __slots__ = ()
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse
    append = extend = insert = pop = remove = clear = sort = reverse = _refuse


class FrozenDict(dict):
    """A ``dict`` whose mutating methods raise."""

    __slots__ = ()
    __setitem__ = __delitem__ = __ior__ = _refuse
    update = pop = popitem = clear = setdefault = _refuse


def freeze(value: t.Any) -> t.Any:
    """Return a read-only version of ``value``; arrays become read-only views rather than copies."""
    if isinstance(value, np.ndarray):
        view = value.view()
        view.flags.writeable = False
        return view
    if isinstance(value, (FrozenList, FrozenDict)):
        return value
    if isinstance(value, tuple):
        return tuple(freeze(item) for item in value)
    if isinstance(value, list):
        return FrozenList(freeze(item) for item in value)
    if isinstance(value, dict):
        return FrozenDict((key, freeze(item)) for key, item in value.items())
    return value


def thaw(value: t.Any) -> t.Any:
    """Return an independent, editable deep copy of ``value``."""
    if isinstance(value, np.ndarray):
        return value.copy()
    if isinstance(value, tuple):
        return tuple(thaw(item) for item in value)
    if isinstance(value, list):
        return [thaw(item) for item in value]
    if isinstance(value, dict):
        return {key: thaw(item) for key, item in value.items()}
    return value
