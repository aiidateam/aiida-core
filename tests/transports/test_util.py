###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Test :mod:`aiida.transports.util`."""

from aiida.transports.plugins.local import LocalTransport
from aiida.transports.util import copy_from_remote_to_remote


def test_copy_from_remote_to_remote(tmp_path):
    """Test copying a file from one remote computer to another.

    The local transport is used for both computers, which shows that the first two arguments are simply the
    transport instances of the source and destination computer.
    """
    source = tmp_path / 'source'
    source.mkdir()
    source_file = source / 'file.txt'
    source_file.write_text('content')

    destination = tmp_path / 'destination'
    destination.mkdir()

    with LocalTransport() as transportsource, LocalTransport() as transportdestination:
        copy_from_remote_to_remote(
            transportsource,
            transportdestination,
            str(source_file),
            str(destination),
        )

    assert (destination / 'file.txt').read_text() == 'content'
