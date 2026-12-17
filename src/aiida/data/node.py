###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""``DataNode``, the one ORM class of stored v3 data.

A ``DataNode`` is raw: it can be loaded, read and queried without the plugin that wrote it, and its content never
changes. Its label, description and extras stay editable. The plugin's typed view of it is ``node.as_data()``.
"""

from __future__ import annotations

import typing as t
from functools import cached_property

from aiida.common import exceptions
from aiida.common.lang import override
from aiida.data.frozen import FrozenDict, freeze
from aiida.data.hashing import CORE_HASH_SCHEME
from aiida.data.registry import load_data_class
from aiida.orm.implementation.nodes import BackendDataRecord
from aiida.orm.nodes.node import Node

if t.TYPE_CHECKING:
    from collections.abc import Mapping

    from aiida.data.data import Data

__all__ = ('DataNode',)


class DataNode(Node):
    """A stored node of data, readable without the plugin that wrote it.

    ``DataNode`` objects are created only by storing ``Data``; there is no public way to write a raw node.
    """

    _storable = True
    _unstorable_message = 'a `DataNode` is created by storing `Data`: call `.store()` on a `Data` object'

    @classmethod
    def _create(
        cls,
        *,
        data_type: str,
        version: int,
        schema: tuple[str, dict[str, t.Any]] | None,
        attributes: Mapping[str, t.Any],
        files: Mapping[str, bytes],
        content_hash: str | None,
    ) -> DataNode:
        """Store a new node with the given raw content and return it. Core-internal: ``Data.store()`` is the way in.

        :param schema: the hash and content of the schema the node is written with, or ``None`` for version 0, the
            layout of data stored before v3. Tests use this to create such nodes.
        """
        node = cls()
        node.base.attributes.set_many(dict(attributes))
        for path, content in files.items():
            node.base.repository.put_object_from_bytes(content, path)
        schema_id = node.backend.store_data_schema(*schema) if schema is not None else None
        node.backend_entity.data_record = BackendDataRecord(
            data_type=data_type,
            data_version=version,
            data_schema_id=schema_id,
            content_hash=content_hash,
            hash_scheme=CORE_HASH_SCHEME if content_hash is not None else None,
        )
        return node.store()

    @override
    def _validate_storability(self) -> None:
        super()._validate_storability()
        if self.backend_entity.data_record is None:
            raise exceptions.StoringNotAllowed(self._unstorable_message)

    @property
    def _record(self) -> BackendDataRecord:
        record = self.backend_entity.data_record
        if record is None:
            msg = f'node {self.uuid} has no data type; it was not written from a `Data` class'
            raise exceptions.DbContentError(msg)
        return record

    @property
    def data_type(self) -> str:
        """The entry point name of the ``Data`` class the node was written with."""
        return self._record.data_type

    @property
    def data_version(self) -> int:
        """The schema version the node was written with; 0 for data stored before v3."""
        return self._record.data_version

    @property
    def content_hash(self) -> str | None:
        """The content hash computed by core when the node was stored, or ``None`` for data stored before v3."""
        return self._record.content_hash

    @cached_property
    def _schema(self) -> dict[str, t.Any] | None:
        """The schema the node was written with, or ``None`` for data stored before v3."""
        schema_id = self._record.data_schema_id
        return None if schema_id is None else self.backend.get_data_schema(schema_id)

    @property
    def _ancestry(self) -> list[dict[str, t.Any]]:
        """The data type and schema version of each parent class of the node's ``Data`` class, nearest first."""
        return [] if self._schema is None else self._schema['ancestry']

    @property
    def attributes(self) -> FrozenDict:
        """All attributes, read-only."""
        return freeze(dict(self.backend_entity.attributes))

    def get_attribute(self, key: str) -> t.Any:
        """Return the attribute ``key``, read-only.

        :raises AttributeError: if the node has no attribute ``key``.
        """
        return freeze(self.backend_entity.get_attribute(key))

    def has_attribute(self, key: str) -> bool:
        """Return whether the node has an attribute ``key``."""
        return key in self.backend_entity.attributes

    def list_files(self) -> list[str]:
        """Return the paths of all files in the node's repository, sorted."""
        paths: list[str] = []
        for root, _dirnames, filenames in self.base.repository.walk():
            paths.extend(str(root / filename) for filename in filenames)
        return sorted(paths)

    def read_file(self, path: str) -> bytes:
        """Return the content of the file at ``path``."""
        return self.base.repository.get_object_content(path, mode='rb')

    @cached_property
    def _field_cache(self) -> dict[str, t.Any]:
        """Frozen field values read through this node by its ``Data`` views; safe to share, as the node is immutable."""
        return {}

    def as_data(self) -> Data:
        """Return the node's frozen, typed ``Data``.

        :raises aiida.common.exceptions.MissingEntryPointError: if the plugin that provides the data type is missing.
        :raises aiida.common.exceptions.DataVersionError: if the installed plugin cannot read the node's schema version.
        """
        return load_data_class(self.data_type)._from_node(self)

    @override
    def __str__(self) -> str:
        record = self.backend_entity.data_record
        prefix = f'{record.data_type} v{record.data_version}, ' if record is not None else ''
        return prefix + super().__str__()
