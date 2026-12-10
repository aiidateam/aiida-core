###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################

"""Typed failures reported by processes."""

from dataclasses import dataclass, replace

from typing_extensions import Self


@dataclass(frozen=True)
class Failure:
    """A declared Python failure, identified by its type rather than a status."""

    message: str | None = None
    invalidates_cache: bool = False

    def format(self, **kwargs: str) -> Self:
        """Return the same failure type with its message template filled."""
        if self.message is None:
            msg = 'cannot format a failure without a message.'
            raise ValueError(msg)
        return replace(self, message=self.message.format(**kwargs))
