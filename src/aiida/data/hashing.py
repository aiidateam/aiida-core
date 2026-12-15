###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The content hash of ``Data`` nodes and of stored schemas.

The content hash is computed from what is stored, the raw attributes and file contents, together with the node's
stored schema, which says which fields are hashed and at what precision. It can therefore be checked again without the
plugin that wrote the node.
"""

from __future__ import annotations

import hashlib
import io
import json
import typing as t
from collections.abc import Mapping

import numpy as np

__all__ = ('CORE_HASH_SCHEME', 'DEFAULT_PRECISION', 'compute_content_hash', 'sha256_json')

#: The scheme recorded on nodes whose hash was computed by core from the stored content and schema.
CORE_HASH_SCHEME: t.Final = 'core'

#: The significant digits of floats when the schema sets no precision, as in v2.
DEFAULT_PRECISION: t.Final = 14


def sha256_json(value: t.Any) -> str:
    """Return the SHA-256 hex digest of the canonical JSON of ``value``."""
    text = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _float_text(value: float, precision: int) -> str:
    if value == 0:
        value = 0.0  # Maps -0.0 to 0.0.
    return f'{value:.{precision}g}'


def _canonical(value: t.Any, precision: int) -> t.Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return {'float': _float_text(value, precision)}
    if isinstance(value, (list, tuple)):
        return [_canonical(item, precision) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _canonical(item, precision) for key, item in value.items()}
    msg = f'cannot hash a stored value of type {type(value).__name__}'
    raise TypeError(msg)


def _file_digest(content: bytes, codec: str | None, precision: int | None) -> str:
    """Return the digest of one file: of its bytes, or of its rounded values for ``.npy`` floats with a precision."""
    if codec == 'npy' and precision is not None:
        array = np.load(io.BytesIO(content), allow_pickle=False)
        if np.issubdtype(array.dtype, np.floating):
            digest = hashlib.sha256(f'{array.shape}|'.encode())
            digest.update(' '.join(_float_text(float(x), precision) for x in array.ravel()).encode())
            return digest.hexdigest()
    return hashlib.sha256(content).hexdigest()


def compute_content_hash(
    *,
    data_type: str,
    version: int,
    fields: Mapping[str, Mapping[str, t.Any]],
    attributes: Mapping[str, t.Any],
    files: Mapping[str, bytes],
) -> str:
    """Return the content hash of a data node.

    :param data_type: the entry point name of the node's ``Data`` class.
    :param version: the schema version the node was written with.
    :param fields: the ``fields`` of the stored schema: each field's kind, whether it is hashed and its precision.
    :param attributes: the stored attributes.
    :param files: the stored files, by repository path. The path of a file field is its name; that of an item of a
        file map is ``<field>/<key>``.
    """
    hashed_attributes = {}
    for key, value in attributes.items():
        field = fields.get(key)
        if field is None or not field['hashed']:
            # Attributes that are not fields are stored properties, which are derived from the fields.
            continue
        hashed_attributes[key] = _canonical(value, field['precision'] or DEFAULT_PRECISION)

    hashed_files = {}
    for path, content in files.items():
        field = fields[path.split('/', 1)[0]]
        if field['hashed']:
            hashed_files[path] = _file_digest(content, field.get('codec'), field['precision'])

    return sha256_json(
        {'data_type': data_type, 'version': version, 'attributes': hashed_attributes, 'files': hashed_files}
    )
