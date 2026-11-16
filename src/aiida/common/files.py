###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information on the license, see the LICENSE.txt file        #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Utility functions to operate on filesystem files."""

import hashlib
import pathlib
import typing as t

from aiida.common.typing import FilePath


def check_relative_path(path: FilePath) -> pathlib.PurePath:
    """Return ``path`` as a ``PurePath`` after checking it is relative and contains no ``..`` components.

    This is a purely lexical check, for paths that cannot be resolved on the local file system, such as virtual
    repository paths or paths on a remote computer. Use :func:`ensure_within` for local paths, which also resolves
    symlinks.

    :raises ValueError: if ``path`` is absolute or contains a ``..`` component.
    """
    path_obj = pathlib.PurePath(path)
    if path_obj.is_absolute() or '..' in path_obj.parts:
        msg = f'path `{path}` must be relative and must not contain `..`.'
        raise ValueError(msg)
    return path_obj


def ensure_within(path: FilePath, resolved_root: pathlib.Path) -> pathlib.Path:
    """Return ``path`` fully resolved after checking it lies inside ``resolved_root`` on the local file system.

    :param resolved_root: the containing directory, already passed through ``Path.resolve()``. Resolve it once and
        reuse it across calls, since resolving costs file system lookups. An unresolved root fails closed: paths
        through a symlinked root are rejected rather than allowed.
    :raises ValueError: if the resolved ``path`` is not ``resolved_root`` or inside it.
    """
    resolved = pathlib.Path(path).resolve()
    if not resolved.is_relative_to(resolved_root):
        msg = f'path `{path}` resolves outside of `{resolved_root}`.'
        raise ValueError(msg)
    return resolved


def md5_from_filelike(filelike: t.BinaryIO, block_size_factor: int = 128) -> str:
    """Create the hexdigested md5 checksum of the contents from a filelike object.

    :param filelike: the filelike object for whose contents to generate the md5 checksum
    :param block_size_factor: the file is read at chunks of size ``block_size_factor * md5.block_size``, where
        ``md5.block_size`` is the block_size used internally by the hashlib module.
    :returns: a string with the hexdigest md5.
    :raises: no checks are done on the filelike object, so it may raise OSError if it cannot be read from.
    """
    md5 = hashlib.md5()

    # I read 128 bytes at a time until it returns the empty string b''
    for chunk in iter(lambda: filelike.read(block_size_factor * md5.block_size), b''):
        md5.update(chunk)

    return md5.hexdigest()


def md5_file(filepath: FilePath, block_size_factor: int = 128) -> str:
    """Create the hexdigested md5 checksum of the contents from

    :param filepath: the filepath of the file for which we want the md5sum
    :param block_size_factor: the file is read at chunks of size ``block_size_factor * md5.block_size``, where
        ``md5.block_size`` is the block_size used internally by the hashlib module.
    :returns: a string with the hexdigest md5.
    :raises: No checks are done on the file, so if it doesn't exists it may
        raise OSError.
    """
    with open(filepath, 'rb', encoding=None) as handle:
        return md5_from_filelike(handle, block_size_factor=block_size_factor)


def sha1_file(filename: FilePath, block_size_factor: int = 128) -> str:
    """Open a file and return its sha1sum (hexdigested).

    :param filename: the filename of the file for which we want the sha1sum
    :param block_size_factor: the file is read at chunks of size
        ``block_size_factor * sha1.block_size``,
        where ``sha1.block_size`` is the block_size used internally by the
        hashlib module.

    :returns: a string with the hexdigest sha1.

    :raises: No checks are done on the file, so if it doesn't exists it may
        raise OSError.
    """
    sha1 = hashlib.sha1()
    with open(filename, 'rb', encoding=None) as fhandle:
        # I read 128 bytes at a time until it returns the empty string b''
        for chunk in iter(lambda: fhandle.read(block_size_factor * sha1.block_size), b''):
            sha1.update(chunk)
    return sha1.hexdigest()
