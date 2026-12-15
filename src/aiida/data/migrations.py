###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Migrations of stored data between schema versions of a ``Data`` class.

A plugin declares one step per version on its class::

    class StructureData(Data, schema_version=1):
        @migration(from_version=0)
        @staticmethod
        def _from_v0(content: RawContent) -> None:
            content.rename_attribute('cell_vectors', 'cell')

Each step converts raw content (attributes and file contents) of version ``k`` to version ``k + 1`` in place. Core
chains the steps and refuses the result if any attribute or file was dropped without saying so: removing content goes
through :meth:`RawContent.drop_attribute` or :meth:`RawContent.drop_file`.

Migrations are applied only on request, and return a new draft: stored nodes are never rewritten.
"""

from __future__ import annotations

import copy
import typing as t
from collections.abc import Callable

from aiida.common.exceptions import DataMigrationError

__all__ = ('MigrationStep', 'RawContent', 'migration', 'run_migrations')


class RawContent:
    """The raw content of a stored node, as a migration step reads and rewrites it.

    ``attributes`` and ``files`` may be changed freely, but removing an entry must go through :meth:`drop_attribute`,
    :meth:`drop_file` or the ``rename_*`` methods, so that core can tell intended removals from lost content.
    """

    def __init__(self, attributes: dict[str, t.Any], files: dict[str, bytes]) -> None:
        self.attributes = copy.deepcopy(attributes)
        self.files = dict(files)
        self._dropped_attributes: set[str] = set()
        self._dropped_files: set[str] = set()

    def drop_attribute(self, key: str) -> t.Any:
        """Remove an attribute on purpose and return its value."""
        self._dropped_attributes.add(key)
        return self.attributes.pop(key)

    def drop_file(self, path: str) -> bytes:
        """Remove a file on purpose and return its content."""
        self._dropped_files.add(path)
        return self.files.pop(path)

    def rename_attribute(self, old: str, new: str) -> None:
        """Move an attribute to a new key."""
        self.attributes[new] = self.drop_attribute(old)

    def rename_file(self, old: str, new: str) -> None:
        """Move a file to a new path."""
        self.files[new] = self.drop_file(old)


MigrationStep = Callable[[RawContent], None]


class _Migration:
    """A migration step collected from a class body by :func:`migration`."""

    def __init__(self, from_version: int, step: MigrationStep) -> None:
        self.from_version = from_version
        self.step = step


def migration(*, from_version: int) -> Callable[[MigrationStep], t.Any]:
    """Declare the step that migrates raw content from ``from_version`` to ``from_version + 1``.

    Use it on a static method in the body of the ``Data`` class it migrates. The method takes the :class:`RawContent`
    and changes it in place.
    """
    if from_version < 0:
        msg = f'from_version must not be negative, got {from_version}'
        raise ValueError(msg)

    def decorator(step: staticmethod[[RawContent], None] | MigrationStep) -> t.Any:
        return _Migration(from_version, step.__func__ if isinstance(step, staticmethod) else step)

    return decorator


def collect_migrations(cls: type) -> dict[int, MigrationStep]:
    """Remove the steps declared in the body of ``cls`` and return them by the version they migrate from."""
    steps: dict[int, MigrationStep] = {}
    for name, value in list(vars(cls).items()):
        if isinstance(value, _Migration):
            if value.from_version in steps:
                msg = f'`{cls.__qualname__}` declares two migrations from version {value.from_version}'
                raise TypeError(msg)
            steps[value.from_version] = value.step
            delattr(cls, name)
    return steps


def run_migrations(
    content: RawContent, *, steps: dict[int, MigrationStep], from_version: int, to_version: int, data_type: str
) -> RawContent:
    """Apply the steps from ``from_version`` up to ``to_version`` and return the migrated content.

    :raises aiida.common.exceptions.DataMigrationError: if a step is missing, fails, or drops content without saying so.
    """
    for version in range(from_version, to_version):
        step = steps.get(version)
        if step is None:
            msg = (
                f'Cannot migrate `{data_type}` data from version {version} to {version + 1}: the installed plugin '
                'declares no migration from that version.'
            )
            raise DataMigrationError(msg)
        attributes_before, files_before = set(content.attributes), set(content.files)
        try:
            step(content)
        except DataMigrationError:
            raise
        except (KeyError, TypeError, ValueError) as exception:
            msg = f'Migrating `{data_type}` data from version {version} to {version + 1} failed: {exception}'
            raise DataMigrationError(msg) from exception
        lost_attributes = attributes_before - set(content.attributes) - content._dropped_attributes
        lost_files = files_before - set(content.files) - content._dropped_files
        if lost_attributes or lost_files:
            lost = ', '.join(sorted(lost_attributes | lost_files))
            msg = (
                f'The migration of `{data_type}` data from version {version} to {version + 1} would drop {lost}. '
                'A migration must keep all content, or remove it explicitly with `drop_attribute` or `drop_file`.'
            )
            raise DataMigrationError(msg)
    return content
