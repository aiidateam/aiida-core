###########################################################################
# Copyright (c), The AiiDA team. All rights reserved.                     #
# This file is part of the AiiDA code.                                    #
#                                                                         #
# The code is hosted on GitHub at https://github.com/aiidateam/aiida-core #
# For further information please visit http://www.aiida.net               #
###########################################################################
"""The ``Data`` base class of v3 plugin data.

A ``Data`` object is in one of two states:

* a **draft**: editable, in memory, usable without a profile. Each assigned field is coerced and validated at once;
  the whole object is validated when it is stored.
* **frozen**: read-only, and holding only its stored :class:`~aiida.data.node.DataNode`. Every field read goes through
  the node. Frozen data comes from ``store()``, ``node.as_data()``, queries and process results.

``store()`` turns a draft into frozen data in place; ``copy()`` gives a new draft.
"""

from __future__ import annotations

import typing as t
from collections.abc import Callable, Iterable

import numpy as np
from typing_extensions import Self, dataclass_transform

from aiida.common import exceptions
from aiida.common.escaping import escape_for_sql_like
from aiida.data.fields import Attribute, Field, File, FileMap, attribute, file, file_map, stored_property
from aiida.data.frozen import FROZEN_HINT, freeze, thaw
from aiida.data.hashing import compute_content_hash, sha256_json
from aiida.data.migrations import RawContent, collect_migrations, run_migrations
from aiida.data.node import DataNode
from aiida.data.registry import data_type_of, load_data_class, subtypes_of
from aiida.orm.querybuilder import QueryView

__all__ = ('Data', 'check', 'migrate', 'validate')

_RESERVED_NAMES: t.Final = frozenset({'copy', 'node', 'store'})

_CheckT = t.TypeVar('_CheckT', bound=Callable[..., None])


def check(method: _CheckT) -> _CheckT:
    """Mark a method of a ``Data`` class as a check of the whole object, run by :func:`validate` and ``store()``.

    A check raises :class:`~aiida.common.exceptions.ValidationError` if the fields do not fit together::

        @check
        def _positions_match_symbols(self) -> None:
            if len(self.positions) != len(self.symbols):
                raise ValidationError('there must be one position per symbol')
    """
    method.__aiida_data_check__ = True  # type: ignore[attr-defined]
    return method


def _values_equal(left: t.Any, right: t.Any) -> bool:
    """Compare field values, including numpy arrays nested in lists and dicts."""
    if isinstance(left, np.ndarray) or isinstance(right, np.ndarray):
        return (
            isinstance(left, np.ndarray)
            and isinstance(right, np.ndarray)
            and left.dtype == right.dtype
            and np.array_equal(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_values_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_values_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


@dataclass_transform(kw_only_default=True, field_specifiers=(attribute, file, file_map))
class Data:
    """Base class of plugin data.

    Subclasses declare their fields and their schema version::

        class Int(Data, schema_version=1):
            value: Attribute[int] = attribute()

    :param schema_version: the version of the class's stored layout. Bump it whenever the layout changes, and add a
        migration from the previous version (see :func:`~aiida.data.migrations.migration`).
    :param readable_versions: older versions whose nodes the class can still read as they are stored. Its methods must
        then handle those layouts.
    """

    _fields: t.ClassVar[dict[str, Field[t.Any]]] = {}
    _stored_properties: t.ClassVar[dict[str, stored_property[t.Any, t.Any]]] = {}
    _checks: t.ClassVar[tuple[Callable[[t.Any], None], ...]] = ()
    _schema_version: t.ClassVar[int]
    _readable_versions: t.ClassVar[frozenset[int]] = frozenset()
    _migrations: t.ClassVar[dict[int, Callable[[RawContent], None]]] = {}

    _values: dict[str, t.Any] | None
    _node: DataNode | None

    def __init_subclass__(
        cls, *, schema_version: int | None = None, readable_versions: Iterable[int] = (), **kwargs: t.Any
    ) -> None:
        super().__init_subclass__(**kwargs)
        if schema_version is None:
            msg = (
                f'`{cls.__qualname__}` must declare its schema version, as in `class {cls.__qualname__}(Data, '
                'schema_version=1)`. The version is stored with every node, so that a later release that changes '
                "the class's layout can tell old nodes apart and migrate them."
            )
            raise TypeError(msg)
        if isinstance(schema_version, bool) or schema_version < 1:
            msg = f'the schema version of `{cls.__qualname__}` must be a positive integer, got {schema_version!r}'
            raise TypeError(msg)
        readable = frozenset(readable_versions)
        if any(version >= schema_version or version < 0 for version in readable):
            msg = (
                f'the readable versions of `{cls.__qualname__}` must be older than {schema_version}: {sorted(readable)}'
            )
            raise TypeError(msg)
        cls._schema_version = schema_version
        cls._readable_versions = readable

        cls._migrations = collect_migrations(cls)

        cls._collect_members()

    @classmethod
    def _collect_members(cls) -> None:
        """Resolve the class's fields, stored properties and checks, including those it inherits."""
        hints = t.get_type_hints(cls)
        fields: dict[str, Field[t.Any]] = {}
        stored_properties: dict[str, stored_property[t.Any, t.Any]] = {}
        checks: dict[str, Callable[[t.Any], None]] = {}
        for klass in reversed(cls.__mro__):
            for name, value in vars(klass).items():
                if isinstance(value, Field):
                    fields[name] = value
                elif isinstance(value, stored_property):
                    stored_properties[name] = value
                elif callable(value) and getattr(value, '__aiida_data_check__', False):
                    checks[name] = value
        for name, field in fields.items():
            if name in _RESERVED_NAMES or name.startswith('_'):
                msg = (
                    f'`{cls.__qualname__}.{name}`: field names must be public and not one of {sorted(_RESERVED_NAMES)}'
                )
                raise TypeError(msg)
            if name in vars(cls):
                annotation = hints.get(name)
                args = t.get_args(annotation)
                origin = t.get_origin(annotation)
                if not (isinstance(origin, type) and issubclass(origin, type(field)) and args):
                    msg = (
                        f'`{cls.__qualname__}.{name}` must be annotated with its field type, as in '
                        f'`{name}: {type(field).__name__}[...]`'
                    )
                    raise TypeError(msg)
                value_type = args[0]
                field._bind(dict.__class_getitem__((str, value_type)) if isinstance(field, FileMap) else value_type)
        for name, prop in stored_properties.items():
            if name in vars(cls):
                prop._bind(t.get_type_hints(prop.fget).get('return', t.Any))
        cls._fields = fields
        cls._stored_properties = stored_properties
        cls._checks = tuple(checks.values())

    def __init__(self, **values: t.Any) -> None:
        object.__setattr__(self, '_values', {})
        object.__setattr__(self, '_node', None)
        unknown = set(values) - set(self._fields)
        if unknown:
            names = ', '.join(sorted(unknown))
            msg = f'`{type(self).__name__}` has no field {names}; its fields are {sorted(self._fields)}'
            raise TypeError(msg)
        for name, field in self._fields.items():
            if name in values:
                setattr(self, name, values[name])
            elif field.has_default:
                self._draft_values[name] = field.coerce(field.new_default())

    @classmethod
    def _from_node(cls, node: DataNode) -> Self:
        """Return frozen data of this class reading ``node``. Core-internal: ``node.as_data()`` is the way in.

        :raises aiida.common.exceptions.DataVersionError: if the class cannot read the node's schema version.
        """
        version = node.data_version
        if version != cls._schema_version and version not in cls._readable_versions:
            readable = sorted({cls._schema_version, *cls._readable_versions})
            msg = (
                f'Node {node.pk} holds `{node.data_type}` data at schema version {version}, but the installed '
                f'`{cls.__qualname__}` reads versions {readable}. '
            )
            if version < cls._schema_version:
                msg += 'Get an editable draft at the current version with `aiida.data.migrate(node)`.'
            else:
                msg += 'Install a newer release of the plugin that provides it.'
            raise exceptions.DataVersionError(msg)
        data = cls.__new__(cls)
        object.__setattr__(data, '_values', None)
        object.__setattr__(data, '_node', node)
        return data

    @classmethod
    def __aiida_query__(cls, *, include_subtypes: bool, include_unreadable: bool) -> QueryView:
        """Return how ``QueryBuilder`` queries this class: as ``DataNode`` objects of its data type, converted.

        Without ``include_unreadable``, only nodes at schema versions the installed classes can read are matched, so
        that every result converts. With it, nodes that cannot be read are returned as raw ``DataNode`` objects.
        """
        data_type = data_type_of(cls)
        classes: dict[str, type[Data]] = {data_type: cls}
        if include_subtypes:
            classes.update(subtypes_of(data_type))
        if include_unreadable:
            type_filter: dict[str, t.Any] = {'==': data_type}
            if include_subtypes:
                type_filter = {'or': [type_filter, {'like': f'{escape_for_sql_like(data_type)}.%'}]}
            return QueryView(DataNode, {'data_type': type_filter}, _as_data_or_raw)
        clauses = [
            {'data_type': name, 'data_version': {'in': sorted({klass._schema_version, *klass._readable_versions})}}
            for name, klass in classes.items()
        ]
        filters = clauses[0] if len(clauses) == 1 else {'or': clauses}
        return QueryView(DataNode, filters, DataNode.as_data)

    @property
    def _is_frozen(self) -> bool:
        return self._node is not None

    @property
    def _draft_values(self) -> dict[str, t.Any]:
        assert self._values is not None, 'frozen data has no draft values'
        return self._values

    @property
    def node(self) -> DataNode:
        """The node this frozen data was stored as.

        :raises aiida.common.exceptions.InvalidOperation: on a draft, which has no node until it is stored.
        """
        if self._node is None:
            msg = f'This `{type(self).__name__}` is a draft and has no node; call `.store()` first.'
            raise exceptions.InvalidOperation(msg)
        return self._node

    def store(self) -> Self:
        """Validate the draft, store it as a new node, and freeze it in place. Frozen data is returned as is.

        :return: this object, now frozen.
        :raises aiida.common.exceptions.ValidationError: if the draft is not valid.
        :raises aiida.common.exceptions.StoringNotAllowed: if the class has no entry point.
        """
        if self._node is not None:
            return self
        validate(self)
        cls = type(self)
        data_type = data_type_of(cls)
        schema = _schema_document(cls, data_type)
        attributes, files = self._encode()
        content_hash = compute_content_hash(
            data_type=data_type,
            version=cls._schema_version,
            fields=schema['fields'],
            attributes=attributes,
            files=files,
        )
        node = DataNode._create(
            data_type=data_type,
            version=cls._schema_version,
            schema=(sha256_json(schema), schema),
            attributes=attributes,
            files=files,
            content_hash=content_hash,
        )
        object.__setattr__(self, '_values', None)
        object.__setattr__(self, '_node', node)
        return self

    def _encode(self) -> tuple[dict[str, t.Any], dict[str, bytes]]:
        """Return the attributes and files that store the draft's values."""
        values = self._draft_values
        attributes: dict[str, t.Any] = {}
        files: dict[str, bytes] = {}
        for name, field in self._fields.items():
            value = values[name]
            if isinstance(field, Attribute):
                attributes[name] = field.to_json(value)
            elif isinstance(field, File):
                files[name] = field.codec.encode(value)
            elif isinstance(field, FileMap):
                for key, item in value.items():
                    files[f'{name}/{key}'] = field.codec.encode(item)
        for name, prop in self._stored_properties.items():
            attributes[name] = prop.fget(self)
        return attributes, files

    def copy(self, *, migrate: bool = False) -> Self:
        """Return a new, editable draft with the same values and no node.

        :param migrate: for frozen data read at an older schema version, migrate its content to the current version.
        """
        cls = type(self)
        if migrate and self._node is not None and self._node.data_version != cls._schema_version:
            return t.cast(Self, _migrated_draft(self._node))
        draft = cls.__new__(cls)
        object.__setattr__(draft, '_values', {})
        object.__setattr__(draft, '_node', None)
        for name in self._fields:
            try:
                value = getattr(self, name)
            except AttributeError:
                continue
            draft._draft_values[name] = thaw(value)
        return draft

    def _read_field(self, field: Field[t.Any]) -> t.Any:
        if self._node is None:
            try:
                return self._draft_values[field.name]
            except KeyError:
                msg = f'field `{field.name}` of this `{type(self).__name__}` draft is not set'
                raise AttributeError(msg) from None
        cache = self._node._field_cache
        if field.name not in cache:
            cache[field.name] = freeze(self._load_field(field, self._node))
        return cache[field.name]

    def _load_field(self, field: Field[t.Any], node: DataNode) -> t.Any:
        """Read one field's stored value from ``node``."""
        if isinstance(field, Attribute):
            if node.has_attribute(field.name):
                return node.backend_entity.get_attribute(field.name)
        elif isinstance(field, File):
            if field.name in node.list_files():
                return field.codec.decode(node.read_file(field.name))
        elif isinstance(field, FileMap):
            prefix = f'{field.name}/'
            paths = [path for path in node.list_files() if path.startswith(prefix)]
            if paths or node.data_version == type(self)._schema_version:
                return {path.removeprefix(prefix): field.codec.decode(node.read_file(path)) for path in paths}
        if field.default_for_old_nodes:
            return field.new_default()
        msg = (
            f'Node {node.pk} has no value for `{type(self).__qualname__}.{field.name}`: it was stored at schema '
            f'version {node.data_version}, before the field existed. Migrate it with `aiida.data.migrate(node)`, '
            "or mark the field's default as safe for old nodes with `default_for_old_nodes=True`."
        )
        raise exceptions.DataVersionError(msg)

    def _write_field(self, field: Field[t.Any], value: t.Any) -> None:
        if self._node is not None:
            raise exceptions.ModificationNotAllowed(FROZEN_HINT)
        self._draft_values[field.name] = field.coerce(value)

    def _read_stored_property(self, prop: stored_property[t.Any, t.Any]) -> t.Any:
        if self._node is not None and self._node.has_attribute(prop.name):
            return self._node.get_attribute(prop.name)
        return prop.fget(self)

    def __setattr__(self, name: str, value: t.Any) -> None:
        descriptor = getattr(type(self), name, None) if name not in self._fields else None
        if name in self._fields or isinstance(descriptor, property):
            object.__setattr__(self, name, value)
            return
        if self._node is not None:
            raise exceptions.ModificationNotAllowed(FROZEN_HINT)
        msg = f'`{type(self).__name__}` has no field `{name}`; its fields are {sorted(self._fields)}'
        raise AttributeError(msg)

    def __delattr__(self, name: str) -> None:
        msg = f'fields of `{type(self).__name__}` cannot be deleted'
        raise AttributeError(msg)

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        assert isinstance(other, Data)
        if self._node is not None and self._node == other._node:
            return True
        for name in self._fields:
            try:
                left = getattr(self, name)
            except AttributeError:
                left = _UNSET
            try:
                right = getattr(other, name)
            except AttributeError:
                right = _UNSET
            if (left is _UNSET) != (right is _UNSET) or (left is not _UNSET and not _values_equal(left, right)):
                return False
        return True

    def __hash__(self) -> int:
        if self._node is None:
            msg = f'unhashable draft of `{type(self).__name__}`: only frozen data is hashable'
            raise TypeError(msg)
        return hash((type(self), self._node.content_hash))

    def __repr__(self) -> str:
        values = []
        for name in self._fields:
            try:
                value = getattr(self, name)
            except (AttributeError, exceptions.DataVersionError):
                continue
            text = repr(value)
            values.append(f'{name}={text if len(text) <= 60 else text[:57] + "..."}')
        state = f'node {self._node.pk}' if self._node is not None else 'draft'
        return f'<{type(self).__name__} ({state}): {", ".join(values)}>'


_UNSET: t.Final = object()


def _as_data_or_raw(node: DataNode) -> Data | DataNode:
    """Return the frozen data of ``node``, or the raw node if the installed plugins cannot read it."""
    try:
        return node.as_data()
    except (exceptions.DataVersionError, exceptions.MissingEntryPointError):
        return node


def _schema_document(cls: type[Data], data_type: str) -> dict[str, t.Any]:
    """Return the canonical schema document of ``cls``, stored once per distinct content."""
    ancestry = []
    for parent in cls.__mro__[1:]:
        if issubclass(parent, Data) and parent is not Data:
            try:
                parent_type: str | None = data_type_of(parent)
            except exceptions.StoringNotAllowed:
                parent_type = None
            ancestry.append(
                {
                    'data_type': parent_type,
                    'class': f'{parent.__module__}:{parent.__qualname__}',
                    'version': parent._schema_version,
                }
            )
    return {
        'data_type': data_type,
        'version': cls._schema_version,
        'ancestry': ancestry,
        'fields': {name: field.json_schema() for name, field in cls._fields.items()},
        'stored_properties': sorted(cls._stored_properties),
    }


def validate(data: Data) -> None:
    """Validate a draft as a whole, as ``store()`` does, without storing it. Frozen data is valid already.

    Every field must be set and of its declared type, including values changed in place since they were assigned, and
    every check of the class must pass.

    :raises aiida.common.exceptions.ValidationError: naming the first problem found.
    """
    if data._is_frozen:
        return
    values = data._draft_values
    for name, field in type(data)._fields.items():
        if name not in values:
            msg = f'field `{name}` of `{type(data).__name__}` is not set'
            raise exceptions.ValidationError(msg)
        values[name] = field.check(values[name])
        if isinstance(field, FileMap):
            for key, item in values[name].items():
                field.coerce_item(key, item)
    for method in type(data)._checks:
        method(data)


def migrate(node: DataNode) -> Data:
    """Return a new draft holding the content of ``node``, migrated to the installed schema version of its class.

    The node itself is not changed. Store the draft to keep the migrated data.

    :raises aiida.common.exceptions.MissingEntryPointError: if the plugin that provides the data type is missing.
    :raises aiida.common.exceptions.DataMigrationError: if the content cannot be migrated.
    """
    return _migrated_draft(node)


def _migrated_draft(node: DataNode) -> Data:
    cls = load_data_class(node.data_type)
    version = node.data_version
    if version > cls._schema_version:
        msg = (
            f'Node {node.pk} holds `{node.data_type}` data at schema version {version}, newer than the installed '
            f'`{cls.__qualname__}` (version {cls._schema_version}). Install a newer release of its plugin.'
        )
        raise exceptions.DataMigrationError(msg)
    attributes = dict(node.backend_entity.attributes)
    derived = node._schema['stored_properties'] if node._schema is not None else []
    for name in derived:
        attributes.pop(name, None)
    content = RawContent(attributes, {path: node.read_file(path) for path in node.list_files()})
    run_migrations(
        content, steps=cls._migrations, from_version=version, to_version=cls._schema_version, data_type=node.data_type
    )
    return _draft_from_raw(cls, content)


def _draft_from_raw(cls: type[Data], content: RawContent) -> Data:
    """Return a draft of ``cls`` holding raw content at the class's current schema version."""
    attributes, files = dict(content.attributes), dict(content.files)
    values: dict[str, t.Any] = {}
    for name, field in cls._fields.items():
        if isinstance(field, Attribute) and name in attributes:
            values[name] = attributes.pop(name)
        elif isinstance(field, File) and name in files:
            values[name] = field.codec.decode(files.pop(name))
        elif isinstance(field, FileMap):
            prefix = f'{name}/'
            values[name] = {
                path.removeprefix(prefix): field.codec.decode(files.pop(path))
                for path in list(files)
                if path.startswith(prefix)
            }
    for name in cls._stored_properties:
        attributes.pop(name, None)
    if attributes or files:
        leftover = ', '.join(sorted([*attributes, *files]))
        msg = (
            f'The migrated content has {leftover}, which `{cls.__qualname__}` has no field for: the migration would '
            'drop it.'
        )
        raise exceptions.DataMigrationError(msg)
    return cls(**values)
