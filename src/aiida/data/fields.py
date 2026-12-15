###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""Field declarations of ``Data`` classes.

A field is declared with an annotation that names its descriptor type and a default made by the matching function::

    class Int(Data, schema_version=1):
        value: Attribute[int] = attribute()

Three kinds of field decide where a value is stored:

* :class:`Attribute`: a JSON value in the node's attributes (the default);
* :class:`File`: a single value serialised into one repository file by a :class:`Codec`;
* :class:`FileMap`: a mapping of named values, each serialised into its own repository file.

Read on an instance, a field gives its value: from the draft, or through the node of frozen data. Read on the class, an
attribute field gives its typed query field, as in ``QueryBuilder().append(Int, filters=Int.value > 2)``.

Assigning a field on a draft coerces and validates that one value (see :meth:`Field.coerce`). Only the conversions a
field declares are applied; pydantic runs in strict mode, so lax conversions such as ``'1'`` to ``1`` are rejected.
"""

from __future__ import annotations

import io
import re
import typing as t
from collections.abc import Callable, Mapping

import numpy as np
import pydantic

from aiida.common.exceptions import ValidationError
from aiida.common.lang import type_check
from aiida.orm import qb_fields

if t.TYPE_CHECKING:
    from aiida.data.data import Data

__all__ = (
    'Attribute',
    'Codec',
    'Field',
    'File',
    'FileMap',
    'NpyCodec',
    'attribute',
    'file',
    'file_map',
    'stored_property',
)

_T = t.TypeVar('_T')
_V = t.TypeVar('_V')
_DataT = t.TypeVar('_DataT', bound='Data')


class _Missing:
    """Marks a field without a default."""

    def __repr__(self) -> str:
        return 'MISSING'


MISSING: t.Final = _Missing()

FieldKind = t.Literal['attribute', 'file', 'files']

_FILE_KEY = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*$')


@t.runtime_checkable
class Codec(t.Protocol[_V]):
    """Serialise a value to the bytes of a repository file and back.

    ``name`` is recorded in the schema, so that the stored bytes can be read without the plugin.
    """

    name: str

    def encode(self, value: _V) -> bytes:
        """Return the bytes stored for ``value``."""

    def decode(self, content: bytes) -> _V:
        """Return the value stored as ``content``."""


class NpyCodec:
    """Store a numpy array in the ``.npy`` format, without pickling."""

    name = 'npy'

    def encode(self, value: np.ndarray) -> bytes:
        buffer = io.BytesIO()
        np.save(buffer, value, allow_pickle=False)
        return buffer.getvalue()

    def decode(self, content: bytes) -> np.ndarray:
        return np.load(io.BytesIO(content), allow_pickle=False)


def _to_array(value: t.Any) -> np.ndarray:
    """Convert a sequence to an array, the conversion that array fields declare."""
    if isinstance(value, np.ndarray):
        return value.copy()
    return np.asarray(value)


class Field(t.Generic[_T]):
    """Base descriptor of a ``Data`` field.

    The value type is resolved from the class annotation when the owning class is defined, see :meth:`_bind`.
    """

    kind: t.ClassVar[FieldKind]

    def __init__(
        self,
        *,
        default: t.Any = MISSING,
        default_factory: Callable[[], t.Any] | None = None,
        coerce: Callable[[t.Any], t.Any] | None = None,
        hashed: bool = True,
        precision: int | None = None,
        default_for_old_nodes: bool = False,
        doc: str = '',
    ) -> None:
        if default is not MISSING and default_factory is not None:
            msg = 'pass either `default` or `default_factory`, not both'
            raise ValueError(msg)
        if isinstance(default, (list, dict, set, np.ndarray)):
            msg = f'mutable default {default!r} would be shared between drafts; use `default_factory` instead'
            raise ValueError(msg)
        if default_for_old_nodes and default is MISSING and default_factory is None:
            msg = '`default_for_old_nodes` needs a default to assume'
            raise ValueError(msg)
        if precision is not None and precision < 1:
            msg = f'precision must be a positive number of significant digits, got {precision}'
            raise ValueError(msg)
        self._default = default
        self._default_factory = default_factory
        self._coerce = coerce
        self.hashed = hashed
        self.precision = precision
        self.default_for_old_nodes = default_for_old_nodes
        self.doc = doc
        self.name = ''
        self.value_type: t.Any = t.Any
        self._adapter: pydantic.TypeAdapter[t.Any] | None = None

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def _bind(self, value_type: t.Any) -> None:
        """Set the value type resolved from the owning class's annotation."""
        self.value_type = value_type
        config = pydantic.ConfigDict(strict=True, arbitrary_types_allowed=True)
        self._adapter = pydantic.TypeAdapter(value_type, config=config)

    @property
    def has_default(self) -> bool:
        return self._default is not MISSING or self._default_factory is not None

    def new_default(self) -> t.Any:
        """Return a fresh default value, so that drafts never share a mutable default."""
        if self._default_factory is not None:
            return self._default_factory()
        if self._default is MISSING:
            msg = f'field `{self.name}` has no default'
            raise ValueError(msg)
        return self._default

    def coerce(self, value: t.Any) -> t.Any:
        """Return ``value`` converted by the field's declared conversion and validated against its type.

        :raises aiida.common.exceptions.ValidationError: naming the field, if the value does not fit.
        """
        if self._coerce is not None:
            try:
                value = self._coerce(value)
            except (TypeError, ValueError) as exception:
                msg = f'invalid value for field `{self.name}`: {exception}'
                raise ValidationError(msg) from exception
        return self.check(value)

    def check(self, value: t.Any) -> t.Any:
        """Return ``value`` validated against the field type, without the declared conversion."""
        assert self._adapter is not None, 'field used before its class was defined'
        try:
            return self._adapter.validate_python(value)
        except pydantic.ValidationError as exception:
            msg = f'invalid value for field `{self.name}`: {exception}'
            raise ValidationError(msg) from exception

    def json_schema(self) -> dict[str, t.Any]:
        """Return the JSON description of this field recorded in the stored schema."""
        return {'kind': self.kind, 'hashed': self.hashed, 'precision': self.precision}

    @t.overload
    def __get__(self, instance: None, owner: type[t.Any]) -> t.Any: ...

    @t.overload
    def __get__(self, instance: Data, owner: type[t.Any] | None = None) -> _T: ...

    def __get__(self, instance: Data | None, owner: type[t.Any] | None = None) -> t.Any:
        if instance is None:
            return self
        return instance._read_field(self)

    def __set__(self, instance: Data, value: _T) -> None:
        instance._write_field(self, value)


class Attribute(Field[_T]):
    """A field stored as a JSON value in the node's attributes.

    On the class it gives the typed query field, so that it can be used in query filters.
    """

    kind = 'attribute'

    def _bind(self, value_type: t.Any) -> None:
        super()._bind(value_type)
        self._qb_field = qb_fields.add_field(self.name, dtype=value_type, doc=self.doc, is_attribute=True)

    def json_schema(self) -> dict[str, t.Any]:
        assert self._adapter is not None
        return {**super().json_schema(), 'schema': self._adapter.json_schema()}

    def to_json(self, value: _T) -> t.Any:
        """Return the JSON value stored for ``value``."""
        assert self._adapter is not None
        return self._adapter.dump_python(value, mode='json')

    @t.overload
    def __get__(self, instance: None, owner: type[t.Any]) -> qb_fields.QbField: ...

    @t.overload
    def __get__(self, instance: Data, owner: type[t.Any] | None = None) -> _T: ...

    def __get__(self, instance: Data | None, owner: type[t.Any] | None = None) -> t.Any:
        if instance is None:
            return self._qb_field
        return instance._read_field(self)


class File(Field[_T]):
    """A field whose value is serialised into one repository file by its codec.

    The value stays in memory on a draft and is serialised once, when the data is stored.
    """

    kind = 'file'

    def __init__(self, *, codec: Codec[t.Any], **kwargs: t.Any) -> None:
        type_check(codec, Codec)
        super().__init__(**kwargs)
        self.codec = codec

    def json_schema(self) -> dict[str, t.Any]:
        return {**super().json_schema(), 'codec': self.codec.name}


class FileMap(Field[dict[str, _V]]):
    """A field holding named values, each serialised into its own repository file by the codec.

    Keys must be usable as file names: letters, digits, ``_``, ``.`` and ``-``, not starting with ``.`` or ``-``.
    """

    kind = 'files'

    def __init__(self, *, codec: Codec[_V], item_coerce: Callable[[t.Any], _V] | None = None, **kwargs: t.Any) -> None:
        type_check(codec, Codec)
        kwargs.setdefault('default_factory', dict)
        super().__init__(**kwargs)
        self.codec = codec
        self._item_coerce = item_coerce

    def coerce_item(self, key: str, value: t.Any) -> _V:
        """Return one item converted and validated, for assignment through the mapping of a draft."""
        # Keys come from user mappings, whose key type is not checked statically.
        if not isinstance(key, str) or not _FILE_KEY.match(key):  # type: ignore[redundant-expr]
            msg = f'invalid key {key!r} for field `{self.name}`: keys must be usable as file names'
            raise ValidationError(msg)
        if self._item_coerce is not None:
            try:
                value = self._item_coerce(value)
            except (TypeError, ValueError) as exception:
                msg = f'invalid value for `{self.name}[{key!r}]`: {exception}'
                raise ValidationError(msg) from exception
        return value

    def coerce(self, value: t.Any) -> dict[str, _V]:
        if not isinstance(value, Mapping):
            msg = f'invalid value for field `{self.name}`: expected a mapping, got {type(value).__name__}'
            raise ValidationError(msg)
        return self.check({key: self.coerce_item(key, item) for key, item in value.items()})

    def json_schema(self) -> dict[str, t.Any]:
        return {**super().json_schema(), 'codec': self.codec.name}


def attribute(
    *,
    default: t.Any = MISSING,
    default_factory: Callable[[], t.Any] | None = None,
    coerce: Callable[[t.Any], t.Any] | None = None,
    hashed: bool = True,
    precision: int | None = None,
    default_for_old_nodes: bool = False,
    doc: str = '',
) -> t.Any:
    """Declare a field stored in the node's attributes.

    :param default: the value of a draft that does not set the field.
    :param default_factory: a callable returning the default, for mutable defaults.
    :param coerce: the conversion applied on assignment before validation, for example ``tuple`` to accept any
        sequence. Without it, only values of the declared type are accepted.
    :param hashed: whether the value is part of the content hash.
    :param precision: the significant digits of floats in the content hash; the default is 14.
    :param default_for_old_nodes: whether nodes stored before the field existed may be read with the default. Without
        it, reading the field on such a node raises.
    :param doc: the field's documentation, shown on its query field.
    """
    return Attribute(
        default=default,
        default_factory=default_factory,
        coerce=coerce,
        hashed=hashed,
        precision=precision,
        default_for_old_nodes=default_for_old_nodes,
        doc=doc,
    )


def file(
    *,
    codec: Codec[t.Any] | None = None,
    default: t.Any = MISSING,
    default_factory: Callable[[], t.Any] | None = None,
    coerce: Callable[[t.Any], t.Any] | None = None,
    hashed: bool = True,
    precision: int | None = None,
    default_for_old_nodes: bool = False,
    doc: str = '',
) -> t.Any:
    """Declare a field stored as one repository file.

    :param codec: how the value is serialised; the default stores numpy arrays as ``.npy`` and converts sequences to
        arrays on assignment.

    The other parameters are those of :func:`attribute`.
    """
    if codec is None:
        codec = NpyCodec()
        coerce = coerce if coerce is not None else _to_array
    return File(
        codec=codec,
        default=default,
        default_factory=default_factory,
        coerce=coerce,
        hashed=hashed,
        precision=precision,
        default_for_old_nodes=default_for_old_nodes,
        doc=doc,
    )


def file_map(
    *,
    codec: Codec[t.Any] | None = None,
    item_coerce: Callable[[t.Any], t.Any] | None = None,
    hashed: bool = True,
    precision: int | None = None,
    doc: str = '',
) -> t.Any:
    """Declare a field of named values, each stored as its own repository file. It defaults to an empty mapping.

    :param codec: how each value is serialised; the default stores numpy arrays as ``.npy`` and converts sequences to
        arrays on assignment.
    :param item_coerce: the conversion applied to each value on assignment.

    The other parameters are those of :func:`attribute`.
    """
    if codec is None:
        codec = NpyCodec()
        item_coerce = item_coerce if item_coerce is not None else _to_array
    return FileMap(codec=codec, item_coerce=item_coerce, hashed=hashed, precision=precision, doc=doc)


class stored_property(t.Generic[_DataT, _T]):  # noqa: N801
    """A property computed from the fields, whose value is also stored as an attribute so that it can be queried.

    On a draft it is computed; on frozen data it is read from the node. On the class it gives the query field::

        class StructureData(Data, schema_version=1):
            @stored_property
            def natoms(self) -> int:
                return len(self.symbols)

        QueryBuilder().append(StructureData, filters=StructureData.natoms > 2)
    """

    def __init__(self, fget: Callable[[_DataT], _T]) -> None:
        self.fget = fget
        self.name = fget.__name__
        self.__doc__ = fget.__doc__
        self.value_type: t.Any = t.Any
        self._qb_field: qb_fields.QbField | None = None

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def _bind(self, value_type: t.Any) -> None:
        self.value_type = value_type
        self._qb_field = qb_fields.add_field(self.name, dtype=value_type, doc=self.__doc__ or '', is_attribute=True)

    @t.overload
    def __get__(self, instance: None, owner: type[t.Any]) -> qb_fields.QbField: ...

    @t.overload
    def __get__(self, instance: _DataT, owner: type[t.Any] | None = None) -> _T: ...

    def __get__(self, instance: _DataT | None, owner: type[t.Any] | None = None) -> t.Any:
        if instance is None:
            assert self._qb_field is not None
            return self._qb_field
        return instance._read_stored_property(self)

    def __set__(self, instance: _DataT, value: t.Any) -> t.NoReturn:
        msg = f'`{self.name}` is computed from the other fields and cannot be assigned'
        raise AttributeError(msg)
